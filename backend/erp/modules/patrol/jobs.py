"""持久化巡查。每轮独立会话，浏览器等待期间释放数据库连接。"""
from datetime import datetime, timezone
from threading import Lock, Thread

from fastapi import HTTPException
from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from . import audit, browser_worker, service
from .models import (
    PatrolKickItem, PatrolKickRun, PatrolMonitorTask, PatrolOperationLog,
    PatrolProduct, PatrolRun, PatrolRunItem, PatrolSnapshot, amount,
)

ACTIVE = ("queued", "running", "waiting_verification")
PENDING = ("pending", "fetching", "waiting_verification")
_RESTART = "服务重启，任务已中断，请核对结果"
_browser_lock = Lock()


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def start_worker(session, target, job_id):
    factory = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    session.commit()
    Thread(target=target, args=(factory, job_id), name=f"patrol-{job_id}", daemon=True).start()


def create_run(session, body):
    stmt = select(PatrolProduct.id, PatrolProduct.sku)
    if body.shopId:
        stmt = stmt.where(PatrolProduct.store_pk == body.shopId)
    if body.scope == "selected":
        if not body.productIds:
            raise HTTPException(422, "请至少选择一个商品")
        stmt = stmt.where(PatrolProduct.id.in_(body.productIds))
    targets = session.execute(stmt.order_by(PatrolProduct.id)).all()
    if not targets or (body.scope == "selected" and len(targets) != len(set(body.productIds))):
        raise HTTPException(404, "巡查商品不存在或与所选店铺不匹配")
    key = audit.digest([body.scope, body.shopId, [pk for pk, _ in targets] if body.scope == "selected" else None])
    run = PatrolRun(scope=body.scope, driver=body.driver, total=len(targets), idempotency_key=key)
    session.add(run)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        existing = session.scalar(select(PatrolRun.id).where(PatrolRun.idempotency_key == key))
        if existing:
            return existing
        raise
    session.add_all(PatrolRunItem(run_id=run.id, product_id=pk, sku=sku) for pk, sku in targets)
    audit.log(session, "run", {"scope": body.scope, "shopId": body.shopId}, {"runId": run.id, "total": len(targets)})
    start_worker(session, run_job, run.id)
    return run.id


def _get(session, run_id, *, lock=False):
    run = session.get(PatrolRun, run_id, with_for_update=lock)
    if not run:
        raise HTTPException(404, "巡查任务不存在")
    return run


def progress(session, run_id):
    run = _get(session, run_id)
    items = session.scalars(select(PatrolRunItem).where(PatrolRunItem.run_id == run_id)
                            .order_by(PatrolRunItem.product_id))
    return service.fields(run, "id status total processed succeeded failed_count hijacked_count "
                               "stage verification message error") | {
        "percent": (run.processed * 200 + run.total) // (2 * run.total) if run.total else 0,
        "items": [service.fields(i, "product_id sku status error") for i in items],
    }


def _finish(run, status, message):
    run.status = run.stage = status
    run.verification = run.idempotency_key = None
    run.message = message
    run.finished_at = now()
    if status in {"failed", "interrupted"}:
        run.error = message


def _stop(session, run, status, message):
    unfinished = select(PatrolRunItem.product_id).where(
        PatrolRunItem.run_id == run.id, PatrolRunItem.status.in_(("fetching", "waiting_verification")),
    )
    session.execute(update(PatrolProduct).where(PatrolProduct.id.in_(unfinished))
                    .values(patrol_status=case((PatrolProduct.created_patrol.is_(None), "0"), else_="2")))
    session.execute(update(PatrolRunItem).where(PatrolRunItem.run_id == run.id, PatrolRunItem.status.in_(PENDING))
                    .values(status="skipped", error=message))
    run.processed = run.total
    _finish(run, status, message)


def cancel(session, run_id):
    run = _get(session, run_id, lock=True)
    if run.status in ACTIVE:
        _stop(session, run, "cancelled", "已停止，未完成的商品已跳过")
        audit.log(session, "cancel", {"runId": run.id})
    return {"ok": True}


class Cancellation:
    """W1 每次轮询调用 is_set，直接查询持久状态以响应取消。"""
    def __init__(self, factory, run_id):
        self.factory = factory
        self.run_id = run_id

    def is_set(self):
        with self.factory() as session:
            return session.scalar(select(PatrolRun.status).where(PatrolRun.id == self.run_id)) not in ACTIVE


def _verification(factory, run_id, pk, verification):
    with factory.begin() as session:
        run = _get(session, run_id, lock=True)
        if run.status not in ACTIVE:
            return
        item = session.get(PatrolRunItem, (run_id, pk))
        run.verification = verification
        run.status = "waiting_verification" if verification else "running"
        run.message = verification["message"] if verification else "正在读取报价"
        run.stage = item.status = "waiting_verification" if verification else "fetching"


def _record(session, run, item, result):
    product = session.get(PatrolProduct, item.product_id, with_for_update=True)
    if item.sku != product.sku:
        result = {"status": "failed", "error": "巡查期间商品 SKU 已变化，请重新巡查"}
    snapshot = PatrolSnapshot(run_id=run.id, product_id=item.product_id, checked_at=now(),
                              status=result["status"], error=result.get("error"))
    session.add(snapshot)
    run.processed += 1
    run.status = "running"
    run.verification = None
    if snapshot.status != "success":
        item.status = "failed"
        run.error = item.error = snapshot.error
        run.failed_count += 1
        product.patrol_status = "2" if product.created_patrol else "0"
        return
    item.status = "success"
    run.succeeded += 1
    sellers = result["sellers"]
    snapshot.sellers = sellers
    snapshot.competitor_count = product.patrol_number = len(sellers)
    snapshot.hijacked = bool(sellers)
    snapshot.currency = "RUB"
    run.hijacked_count += int(bool(sellers))
    product.patrol_status = "2"
    product.patrol_staos = "2" if sellers else "1"
    product.created_patrol = snapshot.checked_at
    prices = [row["price"] for row in sellers]
    product.patrol_min = min(prices, key=amount, default=None)
    product.patrol_max = max(prices, key=amount, default=None)
    snapshot.min_price = product.patrol_min_value
    snapshot.max_price = product.patrol_max_value
    own = result["own"]
    product.card_price = own.get("cardPrice")
    product.sprice = own.get("sprice")
    product.original_price = own.get("originalPrice")
    session.execute(update(PatrolKickItem).where(PatrolKickItem.user_shop_id == product.id)
                    .values(patrol_number=len(sellers)))


def _inspect(factory, run_id, pk, rate, cancel_flag, fetcher=None):
    with factory.begin() as session:
        run = _get(session, run_id, lock=True)
        if run.status not in ACTIVE:
            return False
        item = session.get(PatrolRunItem, (run_id, pk))
        run.stage = item.status = "fetching"
        run.message = "正在打开 Ozon 商品页"
        sku = item.sku
        session.get(PatrolProduct, pk).patrol_status = "1"
    notify = lambda v: _verification(factory, run_id, pk, v)
    if fetcher is not None:
        result = fetcher.inspect_sku(sku, rate, notify, cancel_flag)
    else:
        result = browser_worker.inspect_sku(sku, rate, notify, cancel_flag)
    with factory.begin() as session:
        run = _get(session, run_id, lock=True)
        if run.status not in ACTIVE:
            return False
        _record(session, run, session.get(PatrolRunItem, (run_id, pk)), result)
        if run.processed == run.total:
            if run.failed_count:
                _finish(run, "partial" if run.succeeded else "failed", f"{run.failed_count} 个商品巡查失败，详见明细")
            else:
                _finish(run, "completed", "巡查完成")
    return True


def run_job(factory, run_id):
    with _browser_lock:
        fetcher = None
        try:
            with factory.begin() as session:
                run = _get(session, run_id, lock=True)
                if run.status != "queued":
                    return
                run.status, run.started_at = "running", now()
                rate = service.exchange_rate(session)
                targets = list(session.scalars(select(PatrolRunItem.product_id)
                               .where(PatrolRunItem.run_id == run_id).order_by(PatrolRunItem.product_id)))
            cancel_flag = Cancellation(factory, run_id)
            # 一次巡查 run 复用同一个 Camoufox 浏览器/页面，逐 SKU 串行读取并即时记录进度。
            fetcher = browser_worker.open_fetcher()
            for pk in targets:
                if not _inspect(factory, run_id, pk, rate, cancel_flag, fetcher):
                    break
        except Exception:
            with factory.begin() as session:
                run = _get(session, run_id, lock=True)
                if run.status in ACTIVE:
                    _stop(session, run, "failed", "巡查任务异常中断，未完成的商品已跳过")
        finally:
            if fetcher is not None:
                fetcher.close()


def mark_interrupted(factory):
    with factory.begin() as session:
        runs = list(session.scalars(select(PatrolRun).where(PatrolRun.status.in_(ACTIVE))))
        for run in runs:
            _stop(session, run, "interrupted", _RESTART)
        kicks = session.execute(update(PatrolKickRun).where(PatrolKickRun.status.in_(ACTIVE))
                                .values(status="interrupted", message=_RESTART, finished_at=now()))
        tasks = session.execute(update(PatrolMonitorTask).where(PatrolMonitorTask.status == 0)
                                .values(status=3, active_key=None, error_msg=_RESTART))
        session.execute(update(PatrolOperationLog).where(PatrolOperationLog.status == "running")
                        .values(status="interrupted", message=_RESTART))
        return len(runs) + kicks.rowcount + tasks.rowcount
