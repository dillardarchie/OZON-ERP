"""在线商品镜像 → 巡查商品。分批提交，保留巡查历史、黑盒和 PSD。"""
from threading import Lock
from typing import get_args

from fastapi import HTTPException
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from ..online_products.models import OnlineProduct
from . import audit, jobs, schemas, service
from .models import PatrolKickItem, PatrolMonitorTask, PatrolProduct

_STATUS = {
    "onsale": "IN_SALE", "active": "IN_SALE", "ready": "TO_SUPPLY",
    "reviewing": "PARTIAL_APPROVED", "error": "VALIDATION_STATE_FAIL",
    "rejected": "VALIDATION_STATE_FAIL", "offline": "REMOVED_FROM_SALE", "archived": "ARCHIVED",
}
_sync_lock = Lock()


def _status(row):
    if (row.status_snapshot or {}).get("isAutoArchived"):
        return "MANUAL_ARCHIVED"
    for code in (row.ozon_status, row.status):
        if code and code.upper() in get_args(schemas.Status)[1:]:
            return code.upper()
    return _STATUS.get(row.status)


def start(session, body):
    shop_ids = sorted(set(body.shopIds))
    shops = service.shops(session)
    if not shops.keys() >= set(shop_ids):
        raise HTTPException(404, "所选店铺不存在")
    shop = shops[shop_ids[0]] if len(shop_ids) == 1 else {}
    request = {"shopIds": shop_ids, "filter": body.filter}
    key = audit.digest(request)
    task = PatrolMonitorTask(task_type="SYNC", shop_id=shop.get("id"), shop_name=shop.get("keyName"),
                             request=request, active_key=key)
    session.add(task)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        existing = session.scalar(select(PatrolMonitorTask.task_id).where(PatrolMonitorTask.active_key == key))
        if existing:
            return existing
        raise
    audit.log(session, "load", request, {"jobId": task.task_id})
    jobs.start_worker(session, load, task.id)
    return task.task_id


def progress(session, job_id):
    task = session.scalar(select(PatrolMonitorTask).where(PatrolMonitorTask.task_id == job_id,
                                                         PatrolMonitorTask.task_type == "SYNC"))
    if not task:
        raise HTTPException(404, "加载任务不存在")
    return {"id": job_id, "status": {0: "running", 1: "completed", 3: "failed"}[task.status],
            "total": task.total_count, "processed": task.completed_count, "error": task.error_msg,
            "message": task.error_msg or ("加载完成" if task.status == 1 else "正在加载商品")}


def _pid(row):
    value = str(row.ozon_product_id or row.product_id or "").strip()
    return value if value.strip("0") else None


def _merge(session, sources, shops):
    existing = list(session.scalars(select(PatrolProduct).where(or_(
        PatrolProduct.online_product_id.in_([s.id for s in sources]),
        PatrolProduct.product_id.in_([_pid(s) for s in sources if _pid(s)]),
    )).order_by(PatrolProduct.id).with_for_update()))
    by_key = {(p.store_pk, p.product_id): p for p in existing if p.product_id}
    by_id = {p.online_product_id: p for p in existing}
    for source in sources:
        sid, pid = source.store_id, _pid(source)
        shop = shops[sid]
        row = by_key.get((sid, pid)) or by_id.get(source.id)
        if row is None:
            row = PatrolProduct(store_pk=sid, product_id=pid)
            session.add(row)
        if row.store_pk != sid or (row.product_id and row.product_id != pid):
            raise ValueError("在线商品关联发生变化")
        if pid:
            by_key[sid, pid] = row
        row.store_id, row.shop_name = shop["shopUsername"], shop["keyName"]
        row.online_product_id, row.product_id = source.id, pid
        # 在线商品的 sku 通常是卖家货号，sku_id 才是前台 SKU。
        sku = source.sku_id or source.platform_sku or (source.sku if source.sku != source.ozon_offer_id else None)
        row.sku = sku or None
        row.offer_id = source.ozon_offer_id or source.sku or None
        row.name = " ".join((source.title or "").split()) or None
        row.filter = _status(source)
        row.image, row.xh = source.image or None, source.merge_no or None
        price = source.price_detail or {}
        row.currency_code = price.get("currency") or price.get("currencyCode") or shop["currencyCode"]
        row.price = price.get("salePrice", source.price)
        row.old_price = price.get("oldPrice", source.original_price)
        row.min_price = price.get("minPrice")
    session.flush()
    products = {p.id: p for p in existing}
    for kick in session.scalars(select(PatrolKickItem).where(PatrolKickItem.user_shop_id.in_(list(products)))):
        product = products[kick.user_shop_id]
        for field in ("shop_name", "product_id", "sku", "offer_id", "name", "image", "xh", "price", "currency_code"):
            setattr(kick, field, getattr(product, field))


def load(factory, task_id):
    with _sync_lock, factory() as session:
        try:
            task = session.get(PatrolMonitorTask, task_id)
            if task.status != 0:
                return
            shops = service.shops(session)
            status = task.request["filter"]
            stmt = select(OnlineProduct.id, OnlineProduct.status, OnlineProduct.ozon_status,
                          OnlineProduct.status_snapshot).where(OnlineProduct.store_id.in_(task.request["shopIds"]))
            targets = [r.id for r in session.execute(stmt.order_by(OnlineProduct.id))
                       if status == "ALL" or status == _status(r)
                       or (status == "ARCHIVED" and _status(r) == "MANUAL_ARCHIVED")]
            task.total_count = len(targets)
            session.commit()
            for start_at in range(0, len(targets), 500):
                ids = targets[start_at:start_at + 500]
                rows = list(session.scalars(select(OnlineProduct).where(OnlineProduct.id.in_(ids))
                                            .order_by(OnlineProduct.id)))
                if len(rows) != len(ids) or any(r.store_id not in task.request["shopIds"] for r in rows):
                    raise ValueError("商品来源已变化")
                _merge(session, rows, shops)
                task.completed_count += len(rows)
                session.commit()
            task.status, task.active_key = 1, None
            session.commit()
        except Exception:
            session.rollback()
            session.execute(update(PatrolMonitorTask).where(PatrolMonitorTask.id == task_id)
                            .values(status=3, active_key=None, error_msg="加载本地在线商品失败，请检查商品与店铺关联"))
            session.commit()
