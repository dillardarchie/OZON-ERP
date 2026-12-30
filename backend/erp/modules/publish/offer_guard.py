"""Guard local store offer ownership before queueing and before Ozon submission."""
from sqlalchemy import select

from ..online_products.models import OnlineProduct
from ..store.models import Store
from .models import OfferReservation, PublishTask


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
        payload = source.get('payload') or {}
        items = payload.get('items') if isinstance(payload, dict) else payload
        if isinstance(items, list):
            codes.update(item_offers(row for row in items if isinstance(row, dict)))
    return codes


def reserve(session, task, offers):
    """Caller commits before crossing the remote submission boundary."""
    if not task.store_id or not offers:
        raise ValueError('缺少店铺或货号，请核对发布记录')
    check_store_offers(session, task.store_id, task.product_id, offers, queue=True)
    existing = set(session.scalars(select(OfferReservation.offer_id).where(
        OfferReservation.store_id == task.store_id, OfferReservation.offer_id.in_(offers))))
    session.add_all(OfferReservation(store_id=task.store_id, offer_id=code,
                                     product_id=task.product_id, task_id=task.id)
                    for code in offers - existing)


def check_store_offers(session, store_id, product_id, offers, *, queue=False):
    if not session or not store_id or not offers:
        return
    if isinstance(store_id, str):
        from ..store.service import resolve_store
        store = resolve_store(session, store_id)
        if not store:
            return
        store_id = store.id
    if queue:
        # Serialize competing queue/retry decisions until the task snapshot is committed.
        if session.scalar(select(Store.id).where(Store.id == store_id).with_for_update()) is None:
            raise ValueError('目标店铺不存在')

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
