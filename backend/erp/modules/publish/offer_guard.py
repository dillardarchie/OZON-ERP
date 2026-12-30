"""Guard local store offer ownership before queueing and before Ozon submission."""
from sqlalchemy import select

from ..online_products.models import OnlineProduct
from ..store.models import Store
from .models import PublishTask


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

    online = session.execute(select(OnlineProduct.ozon_offer_id, OnlineProduct.ozon_product_id).where(
        OnlineProduct.store_id == store_id, OnlineProduct.ozon_offer_id.in_(offers)))
    unknown = {(offer, remote_id) for offer, remote_id in online}
    tasks = select(PublishTask.product_id, PublishTask.listing_snapshot, PublishTask.progress,
                   PublishTask.ozon_product_ids).where(
        PublishTask.store_id == store_id, PublishTask.platform == 'ozon',
        PublishTask.status.in_(['pending', 'processing', 'published', 'published_with_errors'])
        | PublishTask.ozon_task_id.is_not(None))
    for owner, snapshot, progress, remote_ids in session.execute(tasks.execution_options(yield_per=100)):
        # Older tasks retained offer IDs in payload diagnostics before migration 0048.
        summary = ((progress or {}).get('diagnostics') or {}).get('summary') or {}
        overlap = offers.intersection(snapshot_offers(snapshot) | set(summary.get('offerIds') or []))
        if not overlap:
            continue
        if owner != product_id:
            raise ValueError(f'同店货号冲突：{min(overlap)} 已用于商品 {owner}，请修正货号后重试')
        if unknown:
            unknown.difference_update((code, str(pid)) for code in overlap for pid in remote_ids or [] if pid)
    if unknown:
        raise ValueError(f'同店货号冲突：{min(unknown)[0]} 已存在于在线商品，请核对归属或修改货号')
