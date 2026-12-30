"""Guard local store offer ownership before queueing and before Ozon submission."""
from sqlalchemy import delete, select

from ...shared.platform_sku import valid_offer

from ..online_products.models import OnlineProduct
from ..store.models import Store
from .models import OfferReservation, OfferReservationClaim, PublishTask


def snapshot_offers(snapshot):
    if not snapshot:
        return set()
    codes = {row.get('offerId') or row.get('skuCode') for row in snapshot.get('variants', [])
             if isinstance(row, dict)}
    codes.add(snapshot.get('singleOfferId'))
    return codes - {None, ''}


def item_offers(items):
    return {row['offer_id'] for item in items for row in [item, *(item.get('sources') or [])]
            if row.get('offer_id')}


def historical_offers(progress):
    progress = progress or {}
    diagnostics = progress.get('diagnostics') or {}
    summary = diagnostics.get('summary') or {}
    codes = set()
    for source in (progress, diagnostics, summary):
        ids = source.get('offerIds')
        if isinstance(ids, list):
            codes.update(value for value in ids if isinstance(value, str) and value)
        mapping = source.get('variantOffers')
        if isinstance(mapping, list):
            codes.update(row['offerId'] for row in mapping if isinstance(row, dict)
                         and isinstance(row.get('offerId'), str))
        payload = source.get('payload') or {}
        items = payload.get('items') if isinstance(payload, dict) else payload
        if isinstance(items, list):
            codes.update(item_offers(row for row in items if isinstance(row, dict)))
    return codes


def recover_variants(task, product, history):
    """Only a complete historical mapping can identify multiple variants after edits."""
    progress = task.progress or {}
    diagnostics = progress.get('diagnostics') or {}
    summary = diagnostics.get('summary') or {}
    error = '历史货号缺失或变体映射不明确，请人工核对原发布记录'
    counts = []
    mapping = None
    for source in (progress, diagnostics, summary):
        for key in ('erpSkuCount', 'itemCount', 'item_count'):
            if key in source:
                value = str(source[key])
                if not value.isdecimal():
                    raise ValueError(error)
                counts.append(int(value))
        if 'variantOffers' in source:
            if mapping is not None and mapping != source['variantOffers']:
                raise ValueError(error)
            mapping = source['variantOffers']
    if not history or max(counts, default=0) > len(history) or not all(map(valid_offer, history)):
        raise ValueError(error)
    if not mapping:
        # A merge summary can describe just the first offer, even for many variants.
        if len(history) > 1 or (task.publish_mode in ('merge', 'variant', 'variants', 'group', 'grouped')
                                and str(summary.get('erpSkuCount')) not in ('0', '1')):
            raise ValueError(error)
        return product
    if not isinstance(mapping, list) or len(mapping) != len(history):
        raise ValueError(error)
    rows = product.get('skus') or product.get('skuList') or product.get('variants') or []
    by_id = {str(row.get('variantId')): row for row in rows if isinstance(row, dict) and row.get('variantId')}
    if len(by_id) != len(rows) or len(rows) != len(mapping):
        raise ValueError(error)
    restored = []
    for entry in mapping:
        if not isinstance(entry, dict):
            raise ValueError(error)
        row = by_id.pop(str(entry.get('variantId')), None)
        code = entry.get('offerId')
        if row is None or not valid_offer(code):
            raise ValueError(error)
        restored.append(dict(row, skuCode=code, offerId=code, offer_id=code))
        restored[-1].pop('offerProvenance', None)
    if {row['offerId'] for row in restored} != history:
        raise ValueError(error)
    return dict(product, skus=restored)


def reserve(session, task, offers, *, external_id=None):
    """Caller commits before crossing the remote submission boundary."""
    if not task.store_id or not offers:
        raise ValueError('缺少店铺或货号，请核对发布记录')
    check_store_offers(session, task.store_id, task.product_id, offers, queue=True, external_id=external_id)
    existing = set(session.scalars(select(OfferReservation.offer_id).where(
        OfferReservation.store_id == task.store_id, OfferReservation.offer_id.in_(offers))))
    session.add_all(OfferReservation(store_id=task.store_id, offer_id=code,
                                     product_id=task.product_id, task_id=task.id)
                    for code in offers - existing)
    existing_claims = set(session.scalars(select(OfferReservationClaim.offer_id).where(
        OfferReservationClaim.store_id == task.store_id,
        OfferReservationClaim.offer_id.in_(offers),
        OfferReservationClaim.task_id == task.id)))
    session.add_all(OfferReservationClaim(store_id=task.store_id, offer_id=code, task_id=task.id)
                    for code in offers - existing_claims)


def release_never_submitted(session, task):
    """Release this task's claim and preserve offers still claimed by other tasks."""
    session.execute(delete(OfferReservationClaim).where(
        OfferReservationClaim.store_id == task.store_id, OfferReservationClaim.task_id == task.id))
    remaining = select(OfferReservationClaim.offer_id).where(
        OfferReservationClaim.store_id == task.store_id,
        OfferReservationClaim.offer_id == OfferReservation.offer_id).exists()
    session.execute(delete(OfferReservation).where(
        OfferReservation.store_id == task.store_id,
        ~remaining))


def lock_store(session, store_id, *, external_id=None):
    """Acquire the publish lock order's first row and verify the selected identity."""
    actual = session.scalar(select(Store.store_id).where(Store.id == store_id).with_for_update())
    if actual is None or (external_id is not None and external_id != actual):
        raise ValueError('目标店铺不存在或店铺标识已变更')
    return actual


def check_store_offers(session, store_id, product_id, offers, *, queue=False, external_id=None):
    if not session or not store_id or not offers:
        return
    if isinstance(store_id, str):
        from ..store.service import resolve_store
        store = resolve_store(session, store_id)
        if not store:
            return
        store_id = store.id
    if queue:
        # Store locks precede catalog product locks in publish and retry paths.
        lock_store(session, store_id, external_id=external_id)

    conflict = session.scalar(select(OfferReservation).where(
        OfferReservation.store_id == store_id, OfferReservation.offer_id.in_(offers),
        OfferReservation.product_id != product_id))
    if conflict:
        raise ValueError(f'同店货号冲突：{conflict.offer_id} 已用于商品 {conflict.product_id}，请修正货号后重试')
    online = session.execute(select(OnlineProduct.ozon_offer_id, OnlineProduct.ozon_product_id).where(
        OnlineProduct.store_id == store_id, OnlineProduct.ozon_offer_id.in_(offers)))
    unknown = {(offer, remote_id) for offer, remote_id in online}
    tasks = select(PublishTask.product_id, PublishTask.listing_snapshot, PublishTask.progress,
                   PublishTask.ozon_product_ids, PublishTask.status, PublishTask.ozon_task_id).where(
        PublishTask.store_id == store_id, PublishTask.platform == 'ozon')
    for owner, snapshot, progress, remote_ids, status, remote_task in session.execute(tasks.execution_options(yield_per=100)):
        # Pre-0049 attempts can lack a remote task ID even after a timeout.
        history = historical_offers(progress)
        if (status in ('failed', 'skipped') and (progress or {}).get('neverSubmitted')
                and not (remote_task or remote_ids or history)):
            continue
        overlap = offers.intersection(snapshot_offers(snapshot) | history)
        if not overlap:
            continue
        if owner != product_id:
            raise ValueError(f'同店货号冲突：{min(overlap)} 已用于商品 {owner}，请修正货号后重试')
        if unknown:
            unknown.difference_update((code, str(pid)) for code in overlap for pid in remote_ids or [] if pid)
    if unknown:
        raise ValueError(f'同店货号冲突：{min(unknown)[0]} 已存在于在线商品，请核对归属或修改货号')
