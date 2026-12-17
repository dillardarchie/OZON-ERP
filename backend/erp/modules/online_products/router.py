"""在线商品 API。

迁移自旧 online_product_routes.py。同步/改价/库存均通过共享 ozon_client；
反向编辑（edit-data）读写走 reverse.py，提交复用 publish 模块的 payload
builder，保证与发布引擎同一套组装逻辑。
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.database import get_session
from ...shared import ozon_client
from ...shared.ozon_client import OzonAPIError
from ..content_optimizer.listing_status import list_statuses
from ..store import service as store_service
from . import attribute_edits, reverse, service
from .models import OnlineProduct, OnlineStatusSyncRun

router = APIRouter(prefix="/api/online-products", tags=["online-products"])

# 同店状态同步进程内锁（非阻塞）：避免同一店铺并发批量同步互相覆盖/浪费限流额度。
_STORE_SYNC_LOCKS: set[str] = set()
_STORE_SYNC_LOCKS_GUARD = threading.Lock()


def _try_acquire_store_lock(key: Any) -> bool:
    lock_key = str(key)
    with _STORE_SYNC_LOCKS_GUARD:
        if lock_key in _STORE_SYNC_LOCKS:
            return False
        _STORE_SYNC_LOCKS.add(lock_key)
        return True


def _release_store_lock(key: Any) -> None:
    lock_key = str(key)
    with _STORE_SYNC_LOCKS_GUARD:
        _STORE_SYNC_LOCKS.discard(lock_key)


def _record_sync_run(
    session: Session,
    *,
    store_id: int | None,
    trigger: str,
    status: str,
    requested: int,
    succeeded: int,
    failed: int,
    skipped: int,
    error_message: str,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> None:
    session.add(
        OnlineStatusSyncRun(
            store_id=store_id,
            trigger=trigger,
            status=status,
            requested=requested,
            succeeded=succeeded,
            failed=failed,
            skipped=skipped,
            error_message=(error_message or "")[:2000],
            started_at=started_at or datetime.now(),
            finished_at=finished_at or datetime.now(),
        )
    )
    session.flush()


class SyncRequest(BaseModel):
    storeId: str | None = None
    statusFilter: str | None = None
    visibilityFilter: str | None = None
    limit: int | None = Field(default=None, ge=1, le=10000)


class SyncStatusRequest(BaseModel):
    storeId: str | None = None
    ids: list[int] | None = None
    limit: int | None = Field(default=None, ge=1)


class ProductUpdate(BaseModel):
    group: str | None = None
    rating: str | None = None
    status: str | None = None
    price: float | None = None
    originalPrice: float | None = None
    stock: int | None = None
    note: str | None = None
    publisher: str | None = None
    category: str | None = None


class PriceUpdate(BaseModel):
    price: float
    oldPrice: float | None = None
    originalPrice: float | None = None


class StockWarehouseUpdate(BaseModel):
    warehouseId: str
    stock: int = Field(ge=0)


class StockUpdate(BaseModel):
    stock: int | None = Field(default=None, ge=0)
    warehouseId: str | None = None
    stocks: list[StockWarehouseUpdate] | None = None


class BatchUpdate(BaseModel):
    ids: list[int]
    updates: dict[str, Any]


class BatchDelete(BaseModel):
    ids: list[int]


def _ozon_error(exc: OzonAPIError, prefix: str = "Ozon 调用失败") -> HTTPException:
    return HTTPException(status_code=exc.status_code or 502, detail=f"{prefix}: {exc.message}")


@router.get("", summary="在线商品列表")
def list_online_products(
    page: int = Query(default=1, ge=1),
    # 老前端一次拉 1000 条（online-products.js:117）；上限放宽到 5000 以兼容大店
    pageSize: int = Query(default=50, le=5000),
    status: str = "",
    group: str = "",
    rating: str = "",
    store: str = "",
    storeId: str = "",
    issueLevel: str = "",
    keyword: str = "",
    # 排序白名单（方案 v2 M8）：stock/content_score/listed_at(+别名)，非法值 422；
    # 不传时仍按 updated_at desc，向后兼容。
    sortBy: str = Query(default="", pattern=r"^(stock|total_stock|total_fbs_stock|content_score|content_rating|score|listed_at|created_at|time|updated_at)?$"),
    sortDir: str = Query(default="", pattern=r"^(asc|desc)?$"),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    items, total = service.find_all(
        session,
        filters={"status": status, "issueLevel": issueLevel, "group": group, "rating": rating, "store": store, "storeId": storeId},
        page=page,
        page_size=pageSize,
        keyword=keyword,
        sort_by=sortBy or None,
        sort_dir=sortDir or None,
    )
    optimization = list_statuses(session, items)
    for item in items:
        item["optimizationStatus"] = optimization[item["id"]]
    return {"list": items, "total": total, "page": page, "pageSize": pageSize}


@router.get("/stats", summary="在线商品状态统计")
def stats(session: Session = Depends(get_session)) -> dict[str, Any]:
    return service.get_stats(session)


@router.get("/count-by-filter", summary="按当前筛选的状态页签计数")
def count_by_filter(
    keyword: str = "",
    group: str = "",
    store: str = "",
    storeId: str = "",
    rating: str = "",
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """页签徽标计数：除 status 外筛选全生效（含 keyword）。不传筛选时与 /stats 等价。"""
    return service.get_count_by_filter(
        session, keyword=keyword, group=group, store=store, store_id=storeId, rating=rating,
    )


@router.get("/overview", summary="在线商品概览统计")
def overview(session: Session = Depends(get_session)) -> dict[str, Any]:
    """{onsale, lowScore, lowScoreThreshold, pendingOptimize, addedThisMonth}（见 service.get_overview）。"""
    return service.get_overview(session)


def _attribute_edit_http_error(exc: attribute_edits.AttributeEditError | OzonAPIError) -> HTTPException:
    if isinstance(exc, OzonAPIError):
        return HTTPException(status_code=exc.status_code if exc.status_code in {401, 403, 429} else 502,
                             detail=exc.message)
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get("/attribute-edits", summary="在线商品属性修改记录")
def list_attribute_edits(session: Session = Depends(get_session)) -> dict[str, Any]:
    return {"items": attribute_edits.recent(session)}


@router.post("/attribute-edits/preview", summary="预览同店同类目属性与线上值")
def preview_attribute_edits(body: attribute_edits.PreviewRequest,
                            session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return attribute_edits.preview(session, body.ids)
    except (attribute_edits.AttributeEditError, OzonAPIError) as exc:
        raise _attribute_edit_http_error(exc) from exc


@router.get("/{item_id}/attribute-values/{attribute_id}", summary="读取在线商品适用的字典值")
def get_online_attribute_values(item_id: int, attribute_id: int, q: str = Query("", max_length=120),
                                session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return {"items": attribute_edits.candidates(session, item_id, attribute_id, q.strip())}
    except (attribute_edits.AttributeEditError, OzonAPIError) as exc:
        raise _attribute_edit_http_error(exc) from exc


@router.post("/attribute-edits", summary="提交在线商品属性修改")
def submit_attribute_edits(body: attribute_edits.EditRequest,
                           session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return attribute_edits.submit(session, body)
    except (attribute_edits.AttributeEditError, OzonAPIError) as exc:
        raise _attribute_edit_http_error(exc) from exc


@router.post("/attribute-edits/{request_id}/refresh", summary="刷新任务并回读线上属性")
def refresh_attribute_edit(request_id: UUID, session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return attribute_edits.refresh(session, str(request_id))
    except (attribute_edits.AttributeEditError, OzonAPIError) as exc:
        raise _attribute_edit_http_error(exc) from exc


@router.get("/{item_id}", summary="在线商品详情")
def get_online_product(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    return item


def _warehouse_rows(raw: Any) -> list[dict[str, Any]]:
    """Ozon /v2/warehouse/list 兼容顶层 warehouses 与 result.warehouses 两种包裹。"""
    rows: Any = []
    if isinstance(raw, dict):
        rows = raw.get("warehouses")
        if not rows and isinstance(raw.get("result"), dict):
            rows = raw["result"].get("warehouses")
    elif isinstance(raw, list):
        rows = raw
    return [w for w in (rows or []) if isinstance(w, dict) and w.get("warehouse_id")]


def _warehouse_name(wh: dict[str, Any]) -> str:
    for key in ("name", "warehouse_name", "warehouseName"):
        value = wh.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _warehouse_lookup(warehouses: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """code/id → 仓库对象：warehouse_id、name、warehouse_name 等都可作为映射键。"""
    lookup: dict[str, dict[str, Any]] = {}
    for wh in warehouses:
        wid = str(wh.get("warehouse_id") or "").strip()
        if wid:
            lookup[wid] = wh
        for key in ("name", "warehouse_name", "warehouseName", "code", "warehouse_code", "warehouseCode"):
            value = wh.get(key)
            if isinstance(value, str) and value.strip():
                lookup.setdefault(value.strip().lower(), wh)
    return lookup


def _warehouse_mode(wh: dict[str, Any]) -> str:
    """仓库行 → BCS 模式：优先 warehouse_type，其次 is_rfbs/is_fbp。"""
    raw = wh.get("warehouse_type") or ""
    if raw:
        return service._normalize_mode(raw)
    if wh.get("is_rfbs"):
        return "rFBS"
    if wh.get("is_fbp"):
        return "fbp"
    return ""


def _stocks_by_type(session: Session, client_id: str, api_key: str, infos: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """按 /v4/product/info/stocks 聚合 present，并用仓库列表把 code 映射成名称。"""
    pids = [str(i.get("id")) for i in infos if i.get("id")]
    offers = [str(i.get("offer_id")) for i in infos if i.get("offer_id")]
    if not pids and not offers:
        return {}
    try:
        rows = ozon_client.get_product_stocks(product_ids=pids, offer_ids=offers, client_id=client_id, api_key=api_key)
    except Exception:
        return {}
    warehouses: list[dict[str, Any]] = []
    try:
        warehouses = _warehouse_rows(ozon_client.list_warehouses(client_id=client_id, api_key=api_key))
    except Exception:
        warehouses = []
    lookup = _warehouse_lookup(warehouses)
    # type 键 → 模式口径键：fbs/ogl→OGL、rfbs→rFBS、fbp→fbp、fbo→FBO
    by_type_key: dict[str, list[dict[str, Any]]] = {}
    for w in warehouses:
        by_type_key.setdefault(_warehouse_mode(w), []).append(w)

    def _type_key(t: Any) -> str:
        raw_t = str(t or "").strip().lower()
        if raw_t in ("fbs", "ogl") or raw_t.startswith("ogl") or raw_t == "":
            return "OGL"
        if raw_t == "rfbs":
            return "rFBS"
        if raw_t == "fbp":
            return "fbp"
        if raw_t == "fbo":
            return "FBO"
        return service._normalize_mode(raw_t)

    def _agg(item: dict[str, Any]) -> list[dict[str, Any]]:
        stocks = item.get("stocks") or []
        present_by_key: dict[tuple[str, str], int] = {}
        for s in stocks:
            if not isinstance(s, dict):
                continue
            k = _type_key(s.get("type"))
            wids = s.get("warehouse_ids") or []
            wid = str(wids[0]) if wids else ""
            try:
                present = int(s.get("present") or s.get("stock") or 0)
            except (TypeError, ValueError):
                present = 0
            key = (k, wid)
            present_by_key[key] = present_by_key.get(key, 0) + present
        out: list[dict[str, Any]] = []
        for (k, wid), pres in present_by_key.items():
            # warehouse_ids 可能是编码（AI-18）而非数字 id：用 code/name/id 多键映射
            wh = lookup.get(wid) if wid else None
            if wh is None:
                cands = by_type_key.get(k) or []
                wh = cands[0] if cands else None
                if wh is not None:
                    wid = str(wh.get("warehouse_id") or "")
            name = _warehouse_name(wh) if wh else ""
            if not name:
                # 没查到名称时保留原始 code/id，满足“无名称回退编码”。
                name = wid or k
            out.append({
                "warehouseId": wid,
                "name": name,
                "mode": k,
                "stock": pres,
            })
        # 仓库列表里有但该类型无库存行时补 0 行（BCS 弹窗会列出全部仓库）
        seen_modes = {r["mode"] for r in out}
        for w in warehouses:
            m = _warehouse_mode(w)
            if m and m not in seen_modes:
                out.append({
                    "warehouseId": str(w.get("warehouse_id") or ""),
                    "name": _warehouse_name(w) or str(w.get("warehouse_id") or ""),
                    "mode": m,
                    "stock": 0,
                })
                seen_modes.add(m)
        return out
    result: dict[str, list[dict[str, Any]]] = {}
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("product_id") or item.get("id") or "")
        offer = str(item.get("offer_id") or "")
        agg = _agg(item)
        if pid:
            result[pid] = agg
        if offer and offer not in result:
            result[offer] = agg
    return result


def _sync_price_details(session: Session, client_id: str, api_key: str, infos: list[dict[str, Any]]) -> None:
    """同步后批量回填价格明细（v5 prices：促销价/对手价/最低价/指数颜色），失败不影响主同步。"""
    offer_ids = [str(i.get("offer_id")) for i in infos if i.get("offer_id")]
    if not offer_ids:
        return
    try:
        rows = ozon_client.get_product_prices(offer_ids=offer_ids, client_id=client_id, api_key=api_key)
    except Exception:
        return
    by_offer = {str(r.get("offer_id") or ""): r for r in rows if isinstance(r, dict)}
    for info in infos:
        row = by_offer.get(str(info.get("offer_id") or ""))
        if not row:
            continue
        try:
            payload = service.price_detail_payload(row, "")
            service.upsert(session, {"ozon_product_id": str(info.get("id") or ""), "price_detail": payload})
        except Exception:
            continue


def _sync_status_store(
    session: Session,
    store_key: Any,
    store_rows: list[OnlineProduct],
    *,
    trigger: str = "manual",
) -> dict[str, Any]:
    """单店状态批量解析：只调用 /v3/product/info/list，失败不抛到其它店。"""
    started_at = datetime.now()
    resolved_store = None
    if store_key is not None:
        try:
            resolved_store = store_service.find_by_id(session, int(store_key))
        except (TypeError, ValueError):
            resolved_store = None
    client_id, api_key, store_name, store_pk = service.get_store_info(session, store_key)
    if resolved_store is not None:
        store_name = store_name or (resolved_store.alias or resolved_store.store_id or "")
    summary_store_id = str(store_pk if store_pk is not None else (store_key if store_key is not None else ""))
    summary_name = store_name or (f"店铺 {summary_store_id}" if summary_store_id else "未知店铺")

    def _summary(status: str, checked: int, updated: int, failed: int, skipped: int, message: str) -> dict[str, Any]:
        return {
            "storeId": summary_store_id,
            "storeName": summary_name,
            "status": status,
            "checked": checked,
            "updated": updated,
            "failed": failed,
            "skipped": skipped,
            "message": message,
            "storePk": store_pk,
        }

    lock_key = store_pk if store_pk is not None else f"store:{store_key}"
    if not _try_acquire_store_lock(lock_key):
        msg = "该店铺正在同步，请稍后重试"
        _record_sync_run(
            session, store_id=store_pk, trigger=trigger, status="skipped",
            requested=len(store_rows), succeeded=0, failed=0, skipped=len(store_rows),
            error_message=msg, started_at=started_at,
        )
        return _summary("skipped", 0, 0, 0, len(store_rows), msg)

    try:
        if not client_id or not api_key:
            msg = "未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key"
            for row in store_rows:
                service.record_status_sync_failure(session, row, msg)
            _record_sync_run(
                session, store_id=store_pk, trigger=trigger, status="skipped",
                requested=len(store_rows), succeeded=0, failed=0, skipped=len(store_rows),
                error_message=msg, started_at=started_at,
            )
            return _summary("skipped", 0, 0, 0, len(store_rows), msg)

        updated = 0
        failed = 0
        checked = 0
        error_messages: list[str] = []

        def _fail_rows(rows: list[OnlineProduct], msg: str) -> None:
            nonlocal failed, checked
            if msg not in error_messages:
                error_messages.append(msg)
            for row in rows:
                service.record_status_sync_failure(session, row, msg)
                failed += 1
                checked += 1

        def _process_batches(rows: list[OnlineProduct], *, use_offer: bool) -> None:
            nonlocal updated, failed, checked
            batch_size = 500
            index = 0
            while index < len(rows):
                batch = rows[index:index + batch_size]
                index += batch_size
                if use_offer:
                    keys = [str(r.ozon_offer_id or r.sku or "").strip() for r in batch]
                    call_kwargs: dict[str, Any] = {"offer_ids": keys}
                else:
                    keys = [str(r.ozon_product_id or r.product_id or "").strip() for r in batch]
                    call_kwargs = {}
                try:
                    info_rows = ozon_client.get_product_info_list(
                        [] if use_offer else keys,
                        client_id=client_id,
                        api_key=api_key,
                        max_ids=batch_size,
                        **call_kwargs,
                    )
                except OzonAPIError as exc:
                    msg = service.describe_ozon_error(exc)
                    _fail_rows(batch, msg)
                    if exc.status_code in (401, 403, 429) and index < len(rows):
                        _fail_rows(rows[index:], msg)
                        index = len(rows)
                    continue
                by_id = {str(it.get("id")): it for it in info_rows if isinstance(it, dict) and it.get("id") not in (None, "")}
                by_offer = {str(it.get("offer_id")): it for it in info_rows if isinstance(it, dict) and it.get("offer_id") not in (None, "")}
                for row, key in zip(batch, keys):
                    item = (by_offer.get(key) if use_offer else by_id.get(key))
                    if item is None:
                        msg = "Ozon 未返回该商品（可能已删除或不可见）"
                        _fail_rows([row], msg)
                        continue
                    service.apply_status_snapshot(session, row, item, service._now())
                    updated += 1
                    checked += 1

        pid_rows: list[OnlineProduct] = []
        offer_rows: list[OnlineProduct] = []
        missing_rows: list[OnlineProduct] = []
        for row in store_rows:
            pid = str(row.ozon_product_id or row.product_id or "").strip()
            offer = str(row.ozon_offer_id or row.sku or "").strip()
            if pid:
                pid_rows.append(row)
            elif offer:
                offer_rows.append(row)
            else:
                missing_rows.append(row)
        if missing_rows:
            _fail_rows(missing_rows, "商品缺少 Ozon 商品 ID/offer_id，无法同步状态")
        _process_batches(pid_rows, use_offer=False)
        _process_batches(offer_rows, use_offer=True)

        if failed and updated:
            status = "partial"
        elif failed:
            status = "failed"
        else:
            status = "ok"
        message = "；".join(error_messages)[:500]
        _record_sync_run(
            session, store_id=store_pk, trigger=trigger, status=status,
            requested=len(store_rows), succeeded=updated, failed=failed, skipped=0,
            error_message=message, started_at=started_at,
        )
        return _summary(status, checked, updated, failed, 0, message)
    finally:
        _release_store_lock(lock_key)


@router.post("/sync-status", summary="批量同步商品状态与问题（多店，轻量）")
def sync_status_online_products(body: SyncStatusRequest, session: Session = Depends(get_session)) -> dict[str, Any]:
    if body.ids is not None and len(body.ids) > 5000:
        raise HTTPException(status_code=422, detail="ids 数量不能超过 5000，请分批同步商品状态")
    stmt = select(OnlineProduct).order_by(OnlineProduct.id.asc())
    if body.ids:
        stmt = stmt.where(OnlineProduct.id.in_([int(i) for i in body.ids]))
    if body.storeId not in (None, ""):
        store_obj = store_service.resolve_store(session, body.storeId)
        if store_obj is None:
            raise HTTPException(status_code=401, detail="未找到指定店铺：请检查店铺 ID 或店铺管理配置")
        stmt = stmt.where(OnlineProduct.store_id == store_obj.id)
    rows = list(session.scalars(stmt).all())
    if body.limit:
        rows = rows[: body.limit]

    groups: dict[Any, list[OnlineProduct]] = {}
    for row in rows:
        groups.setdefault(row.store_id, []).append(row)

    total_checked = total_updated = total_failed = total_skipped = 0
    summaries: list[dict[str, Any]] = []
    for store_key, store_rows in groups.items():
        summary = _sync_status_store(session, store_key, store_rows, trigger="manual")
        summaries.append({k: v for k, v in summary.items() if k != "storePk"})
        total_checked += int(summary["checked"])
        total_updated += int(summary["updated"])
        total_failed += int(summary["failed"])
        total_skipped += int(summary["skipped"])
    return {
        "checked": total_checked,
        "updated": total_updated,
        "failed": total_failed,
        "skipped": total_skipped,
        "finishedAt": service._now(),
        "storeSummary": summaries,
    }


@router.post("/{item_id}/sync-status", summary="同步单个商品状态与问题")
def sync_single_status(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    row = session.get(OnlineProduct, item_id)
    if not row:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    product_id = str(row.ozon_product_id or row.product_id or "").strip()
    offer_id = str(row.ozon_offer_id or row.sku or "").strip()
    if not product_id and not offer_id:
        raise HTTPException(status_code=400, detail="该商品无 Ozon 商品 ID，无法同步状态")

    client_id, api_key, _store_name, store_pk = service.get_store_info(session, row.store_id)
    if not client_id or not api_key:
        msg = "未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key"
        service.record_status_sync_failure(session, row, msg)
        session.commit()
        raise HTTPException(status_code=401, detail=msg)

    lock_key = store_pk if store_pk is not None else f"store:{row.store_id}"
    if not _try_acquire_store_lock(lock_key):
        raise HTTPException(status_code=409, detail="该店铺正在同步，请稍后重试")
    started_at = datetime.now()
    try:
        try:
            if product_id:
                info_rows = ozon_client.get_product_info_list(
                    [product_id], client_id=client_id, api_key=api_key, max_ids=100
                )
            else:
                info_rows = ozon_client.get_product_info_list(
                    [], client_id=client_id, api_key=api_key, max_ids=100, offer_ids=[offer_id]
                )
        except OzonAPIError as exc:
            msg = service.describe_ozon_error(exc)
            service.record_status_sync_failure(session, row, msg)
            _record_sync_run(
                session, store_id=store_pk, trigger="single", status="failed",
                requested=1, succeeded=0, failed=1, skipped=0, error_message=msg, started_at=started_at,
            )
            session.commit()
            status_code = 401 if exc.status_code == 401 else 502
            raise HTTPException(status_code=status_code, detail=msg) from exc

        info: dict[str, Any] | None = None
        for candidate in info_rows or []:
            if not isinstance(candidate, dict):
                continue
            if product_id and str(candidate.get("id")) == product_id:
                info = candidate
                break
            if offer_id and str(candidate.get("offer_id")) == offer_id:
                info = candidate
                break
        if info is None and len(info_rows or []) == 1 and isinstance(info_rows[0], dict):
            info = info_rows[0]
        if info is None:
            msg = "Ozon 未返回该商品状态信息"
            service.record_status_sync_failure(session, row, msg)
            _record_sync_run(
                session, store_id=store_pk, trigger="single", status="failed",
                requested=1, succeeded=0, failed=1, skipped=0, error_message=msg, started_at=started_at,
            )
            session.commit()
            raise HTTPException(status_code=502, detail=msg)
        updated = service.apply_status_snapshot(session, row, info, service._now())
        _record_sync_run(
            session, store_id=store_pk, trigger="single", status="ok",
            requested=1, succeeded=1, failed=0, skipped=0, error_message="", started_at=started_at,
        )
        return updated
    finally:
        _release_store_lock(lock_key)


@router.post("/sync", summary="全量同步店铺商品")
def sync_online_products(body: SyncRequest, session: Session = Depends(get_session)) -> dict[str, Any]:
    started_at = datetime.now()
    client_id, api_key, store_name, store_pk = service.get_store_info(session, body.storeId)
    if not client_id:
        raise HTTPException(
            status_code=401,
            detail="未找到可用店铺凭证：请确认已在店铺管理添加店铺并填写 Client ID 与 API Key",
        )

    try:
        all_items = ozon_client.list_all_products(
            client_id=client_id,
            api_key=api_key,
            status_filter=body.statusFilter,
            visibility=body.visibilityFilter,
        )
        # 全量 ALL 不返回归档商品：额外拉取 ARCHIVED 合并，避免本地已有归档行被当成孤儿。
        if not body.statusFilter and not body.visibilityFilter:
            try:
                archived_items = ozon_client.list_all_products(
                    client_id=client_id, api_key=api_key, visibility="ARCHIVED"
                )
                seen_pids = {str(i.get("product_id")) for i in all_items if i.get("product_id")}
                for archived_item in archived_items or []:
                    pid = str(archived_item.get("product_id") or "")
                    if pid and pid not in seen_pids:
                        all_items.append(archived_item)
                        seen_pids.add(pid)
            except OzonAPIError:
                pass  # 归档补充拉取失败不阻断主同步
    except OzonAPIError as exc:
        raise _ozon_error(exc, "拉取商品列表失败") from exc

    if body.limit:
        all_items = all_items[: body.limit]
    total = len(all_items)

    if total == 0:
        orphan_deleted = 0
        if not body.statusFilter and not body.visibilityFilter:
            orphan_deleted = service.cleanup_orphans(session, [], store_id=store_pk)
        _record_sync_run(
            session, store_id=store_pk, trigger="full", status="ok",
            requested=0, succeeded=0, failed=0, skipped=0, error_message="", started_at=started_at,
        )
        return {
            "total": 0,
            "synced": 0,
            "inserted": 0,
            "updated": 0,
            "failed": 0,
            "orphanDeleted": orphan_deleted,
            "storeId": body.storeId,
            "storeName": store_name,
        }

    product_ids = [item.get("product_id") for item in all_items if item.get("product_id")]
    list_items_by_id = {str(item.get("product_id")): item for item in all_items if item.get("product_id")}
    synced = inserted = updated = failed = 0

    for start in range(0, len(product_ids), 100):
        batch = product_ids[start : start + 100]
        try:
            info_list = ozon_client.get_product_info_list(batch, client_id=client_id, api_key=api_key)
        except OzonAPIError as exc:
            print(f"[在线商品同步] 第 {start}-{start + len(batch)} 批获取详情失败: {exc.message}")
            failed += len(batch)
            continue

        _sync_price_details(session, client_id, api_key, info_list)
        stocks_by_pid = _stocks_by_type(session, client_id, api_key, info_list)

        rating_by_sku: dict[str, dict[str, Any]] = {}
        try:
            rating_rows = ozon_client.get_product_content_ratings(
                [info.get("sku") for info in info_list if info.get("sku")],
                client_id=client_id,
                api_key=api_key,
            )
            rating_by_sku = {str(row.get("sku", "")): row for row in rating_rows}
        except OzonAPIError as exc:
            print(f"[在线商品同步] 内容评分拉取失败（不影响商品同步）: {exc.message}")

        for ozon_info in info_list:
            try:
                ozon_info = dict(ozon_info)
                ozon_info.update(
                    {
                        k: v
                        for k, v in list_items_by_id.get(str(ozon_info.get("id")), {}).items()
                        if k not in ("product_id", "offer_id") and v not in (None, "")
                    }
                )
                if stocks_by_pid.get(str(ozon_info.get("id") or "")):
                    ozon_info["stocks"] = {"stocks": stocks_by_pid[str(ozon_info.get("id") or "")]}
                score_row = rating_by_sku.get(str(ozon_info.get("sku", "")))
                if score_row:
                    ozon_info["content_rating"] = score_row.get("rating", score_row.get("score"))
                local_data = service.from_ozon_info(
                    ozon_info, store_name=store_name, store_id=store_pk, session=session
                )
                existing = service.find_by_ozon_product_id(session, local_data.get("ozon_product_id", ""))
                service.upsert(session, local_data)
                if existing:
                    updated += 1
                else:
                    inserted += 1
                synced += 1
            except Exception as exc:
                print(f"[在线商品同步] upsert 失败 (product_id={ozon_info.get('id')}): {exc}")
                failed += 1

    valid_ozon_ids = [str(pid) for pid in product_ids if pid]
    orphan_deleted = 0
    if not body.statusFilter and not body.visibilityFilter:
        try:
            orphan_deleted = service.cleanup_orphans(session, valid_ozon_ids, store_id=store_pk)
        except Exception as exc:
            print(f"[在线商品同步] 清理残留商品失败（非致命）: {exc}")

    run_status = "ok" if failed == 0 else ("partial" if synced else "failed")
    _record_sync_run(
        session, store_id=store_pk, trigger="full", status=run_status,
        requested=total, succeeded=synced, failed=failed, skipped=0,
        error_message="" if failed == 0 else f"{failed} 件商品同步失败", started_at=started_at,
    )
    return {
        "total": total,
        "synced": synced,
        "inserted": inserted,
        "updated": updated,
        "failed": failed,
        "orphanDeleted": orphan_deleted,
        "storeId": body.storeId,
        "storeName": store_name,
    }


@router.post("/{item_id}/sync", summary="同步单个在线商品")
def sync_single_online_product(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    product_id = item.get("ozonProductId") or item.get("productId")
    if not product_id:
        raise HTTPException(status_code=400, detail="该商品无 Ozon 商品 ID，无法同步")

    client_id, api_key, store_name, store_pk = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        raise HTTPException(status_code=401, detail="未配置 Ozon API 凭证")

    try:
        ozon_info = ozon_client.get_product_info(product_id=product_id, client_id=client_id, api_key=api_key)
    except OzonAPIError as exc:
        raise _ozon_error(exc, "同步失败") from exc
    if not ozon_info:
        raise HTTPException(status_code=404, detail="Ozon 未返回商品信息")

    try:
        sku = ozon_info.get("sku")
        rows = ozon_client.get_product_content_ratings([sku] if sku else [], client_id=client_id, api_key=api_key)
        if rows:
            ozon_info["content_rating"] = rows[0].get("rating", rows[0].get("score"))
    except OzonAPIError as exc:
        print(f"[在线商品同步] 单品内容评分拉取失败（不影响同步）: {exc.message}")

    _sync_price_details(session, client_id, api_key, [ozon_info])
    _sbt = _stocks_by_type(session, client_id, api_key, [ozon_info])
    if _sbt.get(str(ozon_info.get("id") or "")):
        ozon_info = dict(ozon_info)
        ozon_info["stocks"] = {"stocks": _sbt[str(ozon_info.get("id") or "")]}
    if ozon_info.get("sku") not in (None, "") and not item.get("skuId"):
        pass  # sku_id 由 from_ozon_info 回填，不覆盖本地编辑字段循环

    local_data = service.from_ozon_info(
        ozon_info,
        store_name=store_name or item.get("store", ""),
        store_id=store_pk or item.get("storeId"),
        session=session,
    )
    # 保留本地用户编辑字段
    for key in ["publisher", "note", "group", "rating", "sourceId", "sourceLink", "sourceName", "mergeNo", "platformSku"]:
        if item.get(key):
            local_data[key] = item[key]
    result = service.upsert(session, local_data)
    try:
        run_store_id = int(store_pk or item.get("storeId"))
    except (TypeError, ValueError):
        run_store_id = None
    _record_sync_run(
        session, store_id=run_store_id, trigger="single", status="ok",
        requested=1, succeeded=1, failed=0, skipped=0, error_message="",
    )
    return result


@router.put("/{item_id}", summary="更新本地商品字段")
def update_online_product(item_id: int, body: ProductUpdate, session: Session = Depends(get_session)) -> dict[str, Any]:
    updated = service.update_local(session, item_id, body.model_dump(exclude_none=True))
    if not updated:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    return updated


@router.put("/{item_id}/price", summary="更新价格并推送 Ozon")
def update_online_product_price(item_id: int, body: PriceUpdate, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    offer_id = item.get("ozonOfferId") or item.get("sku")
    if not offer_id:
        raise HTTPException(status_code=400, detail="该商品无 Ozon offer_id，无法更新价格")

    client_id, api_key, _, _ = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        raise HTTPException(status_code=401, detail="未配置 Ozon API 凭证")

    old_price = body.oldPrice if body.oldPrice is not None else body.originalPrice
    price_item: dict[str, Any] = {"offer_id": str(offer_id), "price": {"price": f"{body.price:.2f}"}}
    if old_price and old_price > 0:
        price_item["price"]["old_price"] = f"{old_price:.2f}"
    try:
        ozon_client.update_prices([price_item], client_id=client_id, api_key=api_key)
    except OzonAPIError as exc:
        raise _ozon_error(exc, "推送到 Ozon 失败") from exc

    updates: dict[str, Any] = {"price": body.price, "originalPrice": old_price or 0}
    detail = dict(item.get("priceDetail") or {})
    if detail:
        detail["salePrice"] = body.price
        detail["promoPrice"] = body.price
        if old_price:
            detail["oldPrice"] = old_price
        detail["syncedAt"] = datetime.now(timezone.utc).isoformat()
        updates["priceDetail"] = detail
    updated = service.update_local(session, item_id, updates)
    return updated or {}


@router.put("/{item_id}/stock", summary="更新库存并推送 Ozon")
def update_online_product_stock(item_id: int, body: StockUpdate, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    offer_id = item.get("ozonOfferId") or item.get("sku")
    if not offer_id:
        raise HTTPException(status_code=400, detail="该商品无 Ozon offer_id，无法更新库存")

    client_id, api_key, _, _ = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        raise HTTPException(status_code=401, detail="未配置 Ozon API 凭证")

    updates: dict[str, Any] = {}
    push_items: list[dict[str, Any]] = []
    if body.stocks:
        for wh in body.stocks:
            push_items.append({"offer_id": str(offer_id), "stock": wh.stock, "warehouse_id": wh.warehouseId})
        merged = {str(s.get("warehouseId") or ""): dict(s) for s in (item.get("stocks") or []) if isinstance(s, dict)}
        for wh in body.stocks:
            key = str(wh.warehouseId)
            if key in merged:
                merged[key]["stock"] = wh.stock
            else:
                merged[key] = {"warehouseId": key, "name": key, "mode": "", "stock": wh.stock}
        stocks_list = list(merged.values())
        updates["stocks"] = stocks_list
        updates["stock"] = sum(int(s.get("stock") or 0) for s in stocks_list)
    elif body.warehouseId and body.stock is not None:
        push_items.append({"offer_id": str(offer_id), "stock": body.stock, "warehouse_id": body.warehouseId})
        stocks_list = []
        for s in item.get("stocks") or []:
            if isinstance(s, dict):
                row = dict(s)
                if str(row.get("warehouseId") or "") == str(body.warehouseId):
                    row["stock"] = body.stock
                stocks_list.append(row)
        if stocks_list:
            updates["stocks"] = stocks_list
            updates["stock"] = sum(int(s.get("stock") or 0) for s in stocks_list)
        else:
            updates["stock"] = body.stock
    elif body.stock is not None:
        push_items.append({"offer_id": str(offer_id), "stock": body.stock})
        updates["stock"] = body.stock
    else:
        raise HTTPException(status_code=400, detail="必须提供 stock、warehouseId 或 stocks 数组")

    try:
        ozon_client.update_stocks(push_items, client_id=client_id, api_key=api_key)
    except OzonAPIError as exc:
        raise _ozon_error(exc, "推送到 Ozon 失败") from exc

    updated = service.update_local(session, item_id, updates)
    return updated or {}


@router.get("/{item_id}/warehouses", summary="商品分仓库存（BCS 修改库存弹窗）")
def get_online_product_warehouses(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    local_stocks = [s for s in (item.get("stocks") or []) if isinstance(s, dict)]
    client_id, api_key, store_name, _ = service.get_store_info(session, item.get("storeId"))
    warehouses: list[dict[str, Any]] = []
    if client_id:
        try:
            rows = _warehouse_rows(ozon_client.list_warehouses(client_id=client_id, api_key=api_key))
            for wh in rows:
                warehouses.append({
                    "warehouseId": str(wh.get("warehouse_id")),
                    "name": _warehouse_name(wh),
                    "status": str(wh.get("status") or ""),
                    "isRfbs": bool(wh.get("is_rfbs")),
                    "mode": _warehouse_mode(wh),
                    "stock": 0,
                })
        except OzonAPIError:
            warehouses = []
    by_id = {str(s.get("warehouseId") or ""): s for s in local_stocks}
    seen: set[str] = set()
    for wh in warehouses:
        wid = str(wh["warehouseId"])
        seen.add(wid)
        local = by_id.get(wid)
        if local:
            wh["stock"] = int(local.get("stock") or 0)
            if local.get("name"):
                wh["name"] = local["name"]
            if local.get("mode"):
                wh["mode"] = local["mode"]
    for s in local_stocks:
        wid = str(s.get("warehouseId") or "")
        if wid and wid not in seen:
            warehouses.append({
                "warehouseId": wid,
                "name": s.get("name") or wid,
                "mode": s.get("mode") or "",
                "stock": int(s.get("stock") or 0),
                "status": "",
                "isRfbs": (s.get("mode") or "") == "rFBS",
            })
    # 本地分仓为空或全 0 且总量>0 时，实时调 /v4/product/info/stocks 按类型聚合回填并落库
    _local_present = sum(int(s.get("stock") or 0) for s in warehouses)
    if client_id and _local_present == 0 and int(item.get("stock") or 0) > 0:
        try:
            _pid = str(item.get("ozonProductId") or item.get("productId") or "")
            _offer = str(item.get("ozonOfferId") or item.get("sku") or "")
            _fake = [{"id": _pid, "offer_id": _offer}]
            _sbt = _stocks_by_type(session, client_id, client_id and api_key, _fake)
            _agg = _sbt.get(_pid) or _sbt.get(_offer) or []
            if _agg:
                _by_wid = {str(x.get("warehouseId") or ""): x for x in _agg if isinstance(x, dict)}
                for wh in warehouses:
                    _a = _by_wid.get(str(wh["warehouseId"]))
                    if _a is not None:
                        wh["stock"] = int(_a.get("stock") or 0)
                        if _a.get("mode"):
                            wh["mode"] = _a["mode"]
                        if _a.get("name"):
                            wh["name"] = _a["name"]
                service.upsert(session, {"ozon_product_id": _pid, "stocks": _agg})
        except Exception:
            pass
    return {
        "warehouses": warehouses,
        "totalStock": int(item.get("stock") or 0),
        "store": store_name or item.get("store") or "",
    }


@router.post("/batch/update", summary="批量更新本地字段")
def batch_update(body: BatchUpdate, session: Session = Depends(get_session)) -> dict[str, int]:
    if not body.ids:
        raise HTTPException(status_code=400, detail="ids 必须是非空数组")
    if not body.updates:
        raise HTTPException(status_code=400, detail="updates 不能为空")
    return {"affected": service.batch_update(session, body.ids, body.updates)}


@router.post("/batch/delete", summary="批量删除本地商品")
def batch_delete(body: BatchDelete, session: Session = Depends(get_session)) -> dict[str, int]:
    if not body.ids:
        raise HTTPException(status_code=400, detail="ids 必须是非空数组")
    return {"deleted": service.batch_delete(session, body.ids)}


@router.delete("/{item_id}", summary="删除本地商品")
def delete_online_product(item_id: int, session: Session = Depends(get_session)) -> dict[str, str]:
    if not service.delete_one(session, item_id):
        raise HTTPException(status_code=404, detail="在线商品不存在")
    return {"message": "商品已删除"}


@router.post("/sync-content-scores", summary="同步内容评分")
def sync_content_scores(session: Session = Depends(get_session)) -> dict[str, int]:
    products, _ = service.find_all(session, page=1, page_size=100000)
    by_store: dict[Any, list[dict[str, Any]]] = {}
    for product in products:
        by_store.setdefault(product.get("storeId"), []).append(product)

    updated = unrated = failed = 0
    for store_id, store_products in by_store.items():
        client_id, api_key, _, _ = service.get_store_info(session, store_id)
        if not client_id:
            failed += len(store_products)
            continue
        for start in range(0, len(store_products), 100):
            batch = store_products[start : start + 100]
            try:
                info_rows = ozon_client.get_product_info_list(
                    [p.get("ozonProductId") or p.get("productId") for p in batch],
                    client_id=client_id,
                    api_key=api_key,
                )
                sku_to_product = {str(row.get("sku")): None for row in info_rows if row.get("sku")}
                ratings = ozon_client.get_product_content_ratings(list(sku_to_product), client_id=client_id, api_key=api_key)
                rating_by_sku = {str(row.get("sku")): row for row in ratings}
                info_by_id = {str(row.get("id")): row for row in info_rows if row.get("id")}
                for product in batch:
                    info = info_by_id.get(str(product.get("ozonProductId") or product.get("productId"))) or {}
                    rating_row = rating_by_sku.get(str(info.get("sku")))
                    score = (rating_row or {}).get("rating")
                    if score is None:
                        unrated += 1
                        continue
                    payload = service.content_rating_payload(
                        info.get("sku"), score, (rating_row or {}).get("groups")
                    )
                    service.upsert(
                        session,
                        {
                            "ozon_product_id": product.get("ozonProductId") or product.get("productId"),
                            "content_score": float(payload["rating"]),
                            "content_groups": payload,
                            "last_synced_at": payload["syncedAt"],
                        },
                    )
                    updated += 1
            except (OzonAPIError, ValueError, TypeError) as exc:
                print(f"[内容评分同步] 批次失败: {exc}")
                failed += len(batch)
    return {"total": len(products), "updated": updated, "unrated": unrated, "failed": failed}


@router.get("/{item_id}/content-rating", summary="商品内容评级明细（三模块 + 推荐项）")
def get_content_rating(
    item_id: int,
    refresh: bool = Query(default=False),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    cached = item.get("contentGroups")
    if cached and not refresh:
        return cached

    client_id, api_key, _, _ = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        if cached:
            return cached
        raise HTTPException(
            status_code=401,
            detail="未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key",
        )

    try:
        sku = ozon_client.resolve_primary_sku(
            product_id=item.get("ozonProductId") or item.get("productId"),
            offer_id=item.get("ozonOfferId") or item.get("sku"),
            client_id=client_id,
            api_key=api_key,
        )
        if not sku:
            sku = ozon_client.resolve_primary_sku(
                offer_id=item.get("ozonOfferId") or item.get("sku"),
                client_id=client_id,
                api_key=api_key,
            )
        if not sku:
            raise ValueError("未能解析 Ozon 主 SKU（rating-by-sku 只接受数字 SKU）")
        rows = ozon_client.get_product_content_ratings([sku], client_id=client_id, api_key=api_key)
        if not rows:
            raise ValueError("Ozon 未返回内容评级")
        row = rows[0] or {}
        payload = service.content_rating_payload(sku, row.get("rating"), row.get("groups"))
        service.upsert(
            session,
            {
                "ozon_product_id": item.get("ozonProductId") or item.get("productId"),
                "content_score": float(payload["rating"]),
                "content_groups": payload,
                "last_synced_at": payload["syncedAt"],
            },
        )
        return payload
    except OzonAPIError as exc:
        raise _ozon_error(exc, "Ozon 内容评级读取失败") from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=502, detail=f"内容评级读取失败: {exc}") from exc


@router.get("/{item_id}/price-detail", summary="商品价格明细（卖家后台式）")
def get_price_detail(
    item_id: int,
    refresh: bool = Query(default=False),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    cached = item.get("priceDetail")
    if cached and not refresh:
        return cached

    client_id, api_key, _, _ = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        if cached:
            return cached
        raise HTTPException(
            status_code=401,
            detail="未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key",
        )

    offer_id = item.get("ozonOfferId") or item.get("sku")
    product_id = item.get("ozonProductId") or item.get("productId")
    try:
        items = ozon_client.get_product_prices(
            offer_ids=[offer_id] if offer_id else None,
            product_ids=[product_id] if product_id and not offer_id else None,
            client_id=client_id,
            api_key=api_key,
        )
        if not items:
            if cached:
                return cached
            raise ValueError("Ozon 未返回该商品价格信息")

        sale_schema = ""
        try:
            info_rows = ozon_client.get_product_info_list([product_id], client_id=client_id, api_key=api_key)
            commissions = (info_rows[0] or {}).get("commissions") or []
            if commissions:
                sale_schema = str(commissions[0].get("sale_schema") or "")
        except (OzonAPIError, ValueError, TypeError):
            sale_schema = ""

        payload = service.price_detail_payload(items[0] or {}, sale_schema)
        service.upsert(
            session,
            {
                "ozon_product_id": product_id,
                "price_detail": payload,
            },
        )
        return payload
    except OzonAPIError as exc:
        raise _ozon_error(exc, "Ozon 价格明细读取失败") from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=502, detail=f"价格明细读取失败: {exc}") from exc


@router.get("/{item_id}/edit-data", summary="在线商品反向编辑数据")
def get_edit_data(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    try:
        return reverse.load_edit_data(session, item)
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except (OzonAPIError, ValueError) as exc:
        message = exc.message if isinstance(exc, OzonAPIError) else str(exc)
        status = getattr(exc, "status_code", None) or 502
        raise HTTPException(status_code=status, detail=f"Ozon 商品反向读取失败: {message}") from exc


@router.put("/{item_id}/edit-data", summary="提交在线商品反向编辑")
def save_edit_data(
    item_id: int,
    body: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    if (body or {}).get("_offlineDraft"):
        raise HTTPException(
            status_code=409,
            detail="当前是本地只读草稿，未从 Ozon 读取到完整数据；请恢复网络后重新打开再更新",
        )
    try:
        result = reverse.submit_edit_data(session, item, dict(body or {}))
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except (OzonAPIError, ValueError) as exc:
        message = exc.message if isinstance(exc, OzonAPIError) else str(exc)
        status = getattr(exc, "status_code", None) or 502
        raise HTTPException(status_code=status, detail=f"Ozon 更新失败: {message}") from exc
    return {**result, "message": "已提交 Ozon 更新"}


# ===== 操作列新增动作：归档 / 复制 / 监控 =====


class ArchiveRequest(BaseModel):
    archived: bool = True


def _resolve_ozon_product_id(item: dict[str, Any]) -> str:
    return str(item.get("ozonProductId") or item.get("productId") or "").strip()


@router.post("/{item_id}/archive", summary="归档 / 取消归档在线商品")
def archive_online_product(
    item_id: int,
    body: ArchiveRequest | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """调用 Ozon /v1/product/archive|unarchive，成功后同步本地状态。

    Ozon 归档只接受数字 product_id（不接受 offer_id），因此这里先解析并校验，
    再决定是否发起请求，避免把 Ozon 的 400 透传成 502。
    """
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    archived = True if body is None else bool(body.archived)
    product_id = _resolve_ozon_product_id(item)
    if not product_id:
        raise HTTPException(status_code=400, detail="该商品无 Ozon 商品 ID，无法归档")

    client_id, api_key, _store_name, _store_pk = service.get_store_info(session, item.get("storeId"))
    if not client_id or not api_key:
        raise HTTPException(status_code=401, detail="未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key")

    try:
        if archived:
            result = ozon_client.archive_products([product_id], client_id=client_id, api_key=api_key)
        else:
            result = ozon_client.unarchive_products([product_id], client_id=client_id, api_key=api_key)
    except OzonAPIError as exc:
        raise _ozon_error(exc, "Ozon 归档失败" if archived else "Ozon 取消归档失败") from exc

    # Ozon 该接口有两种返回形态：`{"result": true}`（单条/整批成功），
    # 以及逐条模式 `{"result": [{"updated": true}, {"updated": false, "errors": [...]}]}`。
    # 两种都要处理，否则 bool 会被当列表迭代抛 TypeError。
    raw_result = (result or {}).get("result") if isinstance(result, dict) else result
    if raw_result is False:
        raise HTTPException(
            status_code=502,
            detail=f"Ozon 拒绝{'归档' if archived else '取消归档'}：{result}",
        )
    if isinstance(raw_result, list):
        failed = [r for r in raw_result if isinstance(r, dict) and r.get("updated") is False]
        if failed:
            reasons = "; ".join(str(r.get("errors") or r) for r in failed)
            raise HTTPException(
                status_code=502,
                detail=f"Ozon 拒绝{'归档' if archived else '取消归档'}: {reasons}",
            )

    row = session.get(OnlineProduct, item_id)
    if row is None:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    if archived:
        # 归档成功：写 archived 快照（归档优先，保留旧问题）。
        updated = service.apply_archive_snapshot(session, row, service._now())
        return {
            "item": updated,
            "archived": True,
            "message": "已归档并从 Ozon 确认",
        }

    # 取消归档：不再无条件写 onsale；调用 info/list 获取真实状态写快照。
    started_at = datetime.now()
    try:
        info_rows = ozon_client.get_product_info_list(
            [product_id], client_id=client_id, api_key=api_key, max_ids=100
        )
        info: dict[str, Any] | None = None
        for candidate in info_rows or []:
            if isinstance(candidate, dict) and str(candidate.get("id")) == product_id:
                info = candidate
                break
        if info is None and len(info_rows or []) == 1 and isinstance(info_rows[0], dict):
            info = info_rows[0]
        if info is not None:
            updated = service.apply_status_snapshot(session, row, info, service._now())
        else:
            msg = "Ozon 未返回该商品状态信息，请稍后同步商品状态"
            row.status = "not_updated"
            row.status_sync_error = msg
            session.flush()
            updated = service.row_dict(row)
    except OzonAPIError as exc:
        msg = service.describe_ozon_error(exc)
        row.status = "not_updated"
        row.status_sync_error = msg
        session.flush()
        updated = service.row_dict(row)
    try:
        run_store_id = int(_store_pk or item.get("storeId"))
    except (TypeError, ValueError):
        run_store_id = None
    _record_sync_run(
        session, store_id=run_store_id, trigger="single",
        status="ok" if updated.get("status") != "not_updated" else "failed",
        requested=1, succeeded=1 if updated.get("status") != "not_updated" else 0,
        failed=0 if updated.get("status") != "not_updated" else 1,
        skipped=0, error_message=str(updated.get("statusSyncError") or ""), started_at=started_at,
    )
    return {
        "item": updated,
        "archived": False,
        "message": "已取消归档并从 Ozon 确认",
    }


@router.post("/{item_id}/duplicate", summary="复制在线商品为采集箱草稿")
def duplicate_online_product(
    item_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """把在线商品复制成采集箱里的一条本地草稿（不调用 Ozon 上品接口）。

    复用 catalog.collect_product 的去重/落库语义，但必须清掉 originalUrl、sku、
    skuList 这三个去重键，否则会命中自身而走「合并已有」分支，复制不出新行。
    """
    from ..catalog import service as catalog_service  # 延迟导入，避免模块级循环依赖

    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    title = str(item.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="该商品标题为空，无法复制")

    price = float(item.get("price") or 0)
    old_price = float(item.get("originalPrice") or 0)
    image = str(item.get("image") or "").strip()

    payload: dict[str, Any] = {
        "title": f"{title} - 副本",
        "platform": "ozon",
        "status": "unpublished",
        "price": price,
        "oldPrice": old_price or None,
        "currency": "CNY",
        "currencyCode": "CNY",
        "category": str(item.get("category") or ""),
        "brand": "",
        "group": str(item.get("group") or "未分组"),
        "store": str(item.get("store") or ""),
        "storeId": item.get("storeId"),
        "note": str(item.get("note") or ""),
        "images": [image] if image else [],
        "detailImages": [],
        "attributes": [],
        # 去重键全部清空：复制出的是新草稿，不应命中自身
        "originalUrl": "",
        "sku": "",
        "skuList": [],
        "sourceName": str(item.get("sourceName") or ""),
        "sourceLink": str(item.get("sourceLink") or ""),
        "sourceId": str(item.get("sourceId") or ""),
        "productId": "",
        "ozonProductId": None,
    }

    try:
        product, existed = catalog_service.collect_product(session, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"复制失败: {exc}") from exc

    return {
        "product": product,
        "existed": existed,
        "message": "已生成采集箱草稿" if not existed else "已合并到已有草稿",
    }


@router.post("/{item_id}/monitor", summary="加入选品监控")
def monitor_online_product(
    item_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """把在线商品写入选品资产库（selection_assets），供监控/比价使用。

    唯一键是 (platform, competitor_sku)，重复加入走更新而不是插入。价格只在店铺
    币种为 RUB 时写入 current_price_rub，其余币种保留原始值到 competitor_dimensions，
    不把 CNY 数值伪装成卢布。
    """
    from ..selection.models import SelectionAsset  # 延迟导入，避免模块级循环依赖

    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    competitor_sku = _resolve_ozon_product_id(item) or str(item.get("sku") or "").strip()
    if not competitor_sku:
        raise HTTPException(status_code=400, detail="该商品缺少 Ozon 商品 ID 与 SKU，无法加入监控")

    title = str(item.get("title") or "").strip() or competitor_sku
    price = float(item.get("price") or 0)
    currency = "CNY"
    detail = item.get("priceDetail") or {}
    if isinstance(detail, dict) and detail.get("currency"):
        currency = str(detail.get("currency")).upper()

    product_url = f"https://www.ozon.ru/product/{competitor_sku}/" if competitor_sku.isdigit() else ""

    row = session.scalars(
        select(SelectionAsset).where(
            SelectionAsset.platform == "ozon",
            SelectionAsset.competitor_sku == competitor_sku,
        )
    ).first()

    created = row is None
    if row is None:
        row = SelectionAsset(
            id=uuid4().hex,
            platform="ozon",
            competitor_sku=competitor_sku,
            title=title,
            observed_at=datetime.now(timezone.utc),
            version=1,
            task_name="在线商品监控",
        )
        session.add(row)
    else:
        row.version = int(row.version or 0) + 1
        row.observed_at = datetime.now(timezone.utc)

    row.title = title
    row.category = str(item.get("category") or "")
    row.image_url = str(item.get("image") or "")
    if product_url:
        row.product_url = product_url
    if currency == "RUB":
        row.current_price_rub = price or None
    row.competitor_dimensions = {
        "source": "online_products",
        "onlineProductId": item.get("id"),
        "currency": currency,
        "price": price,
        "originalPrice": float(item.get("originalPrice") or 0),
        "stock": int(item.get("stock") or 0),
    }
    session.flush()

    return {
        "assetId": row.id,
        "created": created,
        "competitorSku": competitor_sku,
        "message": "已加入选品监控" if created else "监控记录已更新",
    }
