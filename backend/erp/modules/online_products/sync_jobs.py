"""DB 持久化的在线商品后台同步任务。

- ``products``：按店铺拉取 Ozon 商品列表，每批 100 件回读详情 / 价格明细 / 库存 / 评级并 upsert；
  未传 storeId 时遍历全部可同步店铺（API 凭证完整且授权 active），其余店铺跳过并记录中文原因。
- ``ratings``：遍历全部本地商品（可按 storeId 过滤），按店铺每批 100 件严格按 SKU 回填官方内容评级。

任务状态写入 ``online_sync_jobs``，每批 commit 更新进度；进程重启时遗留的 queued/running 只标记
``interrupted``，不会自动重发。所有 Ozon 调用沿用 ``erp.shared.ozon_client``。
"""
from __future__ import annotations

import copy
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ...shared import ozon_client
from ...shared.ozon_client import OzonAPIError
from ..store import service as store_service
from ..store.models import Store
from . import service
from .models import OnlineProduct, OnlineStatusSyncRun, OnlineSyncJob

KINDS = ("products", "ratings")
ACTIVE_STATUSES = ("queued", "running")
TERMINAL_STATUSES = ("succeeded", "partial", "failed", "interrupted", "cancelled")
BATCH_SIZE = 100
_MAX_STORED_ERRORS = 100

_create_lock = threading.Lock()

# 批内价格/库存/评级是彼此独立的只读调用：单店仍按店顺序、批大小 100，
# 仅批内并行最多 3 个只读子请求（远低于每店读并发上限 6），显著降低等待时长。
_SUBCALL_WORKERS = 3


class SyncJobValidationError(ValueError):
    """同步任务入参校验失败（router 映射为 422 中文错误）。"""


# ===== 小工具 =====


def _now() -> datetime:
    return datetime.now()


def _fmt(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


def _exc_msg(exc: BaseException) -> str:
    if isinstance(exc, OzonAPIError):
        return exc.message or str(exc)
    return f"{type(exc).__name__}: {exc}"


def _new_result(request: dict[str, Any] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "stores": [],
        "skippedStores": [],
        "storeErrors": [],
        "subErrors": {"prices": 0, "stocks": 0, "warehouses": 0, "ratings": 0, "cleanup": 0},
        "errors": [],
        "errorCount": 0,
    }
    if request:
        result["request"] = copy.deepcopy(request)
    return result


def _job_request(job: OnlineSyncJob) -> dict[str, Any]:
    raw = job.result_json if isinstance(job.result_json, dict) else {}
    request = raw.get("request") if isinstance(raw, dict) else None
    return copy.deepcopy(request) if isinstance(request, dict) else {}


def _selected_ids_from_request(request: dict[str, Any]) -> list[int] | None:
    raw_ids = request.get("ids") if isinstance(request, dict) else None
    if not isinstance(raw_ids, list):
        return None
    ids: list[int] = []
    for value in raw_ids:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    return ids


def _positive_skus(infos: list[dict[str, Any]]) -> list[Any]:
    """仅保留可提交 Ozon 的正整数 SKU（去重）；避免 0/空 SKU 导致整批 400。"""
    skus: list[Any] = []
    seen: set[str] = set()
    for info in infos:
        sku = info.get("sku")
        if sku in (None, ""):
            continue
        try:
            value = int(sku)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        key = str(value)
        if key in seen:
            continue
        seen.add(key)
        skus.append(sku)
    return skus


def _record_error(result: dict[str, Any], message: str) -> None:
    result["errorCount"] = int(result.get("errorCount") or 0) + 1
    errors = result.setdefault("errors", [])
    if len(errors) < _MAX_STORED_ERRORS:
        errors.append(str(message)[:500])


# ===== 店铺凭证判定：统一复用 store 模块（p31 store-credential 语义） =====


def _credential_ok(session: Session, store: Store) -> tuple[bool, str]:
    """返回 (是否可同步, 中文原因)；绝不返回密钥或密文。"""
    credential_status, reason = store_service.store_credential_status(session, store)
    return credential_status == "ok", reason


def _resolve_store(session: Session, ref: Any) -> Store | None:
    if ref in (None, ""):
        return None
    text = str(ref).strip()
    if not text:
        return None
    store = store_service.find_by_store_id(session, text)
    if store:
        return store
    if text.isdigit():
        return session.get(Store, int(text))
    return None


def _credentials_for_store(session: Session, store: Store) -> tuple[str | None, str | None, str, int | None]:
    client_id, api_key, store_name, store_pk = service.get_store_info(session, store.id)
    if not store_name:
        store_name = store.alias or store.store_id or ""
    return client_id, api_key, store_name or (store.alias or store.store_id or ""), store_pk


# ===== Job DTO =====


def _percent(job: OnlineSyncJob) -> int:
    if job.status == "succeeded":
        return 100
    total = int(job.total or 0)
    processed = int(job.processed or 0)
    if total <= 0:
        return 0
    return max(0, min(100, int(processed * 100 / total)))


def job_dict(job: OnlineSyncJob) -> dict[str, Any]:
    return {
        "jobId": job.id,
        "kind": job.kind,
        "storeId": job.store_id,
        "status": job.status,
        "total": int(job.total or 0),
        "processed": int(job.processed or 0),
        "percent": _percent(job),
        "inserted": int(job.inserted or 0),
        "updated": int(job.updated or 0),
        "unrated": int(job.unrated or 0),
        "failed": int(job.failed or 0),
        "orphanDeleted": int(job.orphan_deleted or 0),
        "cancelRequested": bool(job.cancel_requested),
        "error": job.error or "",
        "result": job.result_json or {},
        "createdAt": _fmt(job.created_at),
        "startedAt": _fmt(job.started_at),
        "finishedAt": _fmt(job.finished_at),
        "updatedAt": _fmt(job.updated_at),
    }


def get_job(session: Session, job_id: str) -> OnlineSyncJob | None:
    return session.get(OnlineSyncJob, str(job_id))


def latest_job(session: Session, kind: str) -> OnlineSyncJob | None:
    return session.scalar(
        select(OnlineSyncJob)
        .where(OnlineSyncJob.kind == kind)
        .order_by(OnlineSyncJob.created_at.desc(), OnlineSyncJob.id.desc())
        .limit(1)
    )


def _persist_job(session: Session, job: OnlineSyncJob, result: dict[str, Any]) -> None:
    # 每次写入独立快照：同一 dict 反复赋值时 SQLAlchemy 不会识别 JSON 列的原地变更。
    job.result_json = copy.deepcopy(result)
    job.updated_at = _now()
    session.commit()


def _stop_if_cancelled(session: Session, job: OnlineSyncJob, result: dict[str, Any]) -> bool:
    """批间检查取消标记；已取消时落终态并返回 True。"""
    try:
        session.refresh(job, attribute_names=["cancel_requested"])
    except Exception:
        pass
    if not job.cancel_requested:
        return False
    job.status = "cancelled"
    _record_error(result, "任务已按请求取消，未处理的商品保持原状态")
    job.error = "任务已按请求取消"
    job.result_json = copy.deepcopy(result)
    job.finished_at = _now()
    job.updated_at = job.finished_at
    session.commit()
    return True


def _finish_job(
    session: Session,
    job: OnlineSyncJob,
    status: str,
    result: dict[str, Any],
    extra_errors: list[str] | None = None,
) -> None:
    for message in extra_errors or []:
        if message and message not in result.get("errors", []):
            _record_error(result, message)
    errors = result.get("errors") or []
    if errors:
        summary = "；".join(str(item) for item in errors[:5])
        total_errors = int(result.get("errorCount") or len(errors))
        if total_errors > 5:
            summary += f"（共 {total_errors} 条错误）"
        job.error = summary[:2000]
    else:
        job.error = ""
    job.status = status
    job.result_json = copy.deepcopy(result)
    job.finished_at = _now()
    job.updated_at = job.finished_at
    session.commit()


# ===== 仓库 / 库存聚合（沿用 router._stocks_by_type 口径，仓库列表由任务级缓存传入） =====


def _warehouse_rows(raw: Any) -> list[dict[str, Any]]:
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
    raw = wh.get("warehouse_type") or ""
    if raw:
        return service._normalize_mode(raw)
    if wh.get("is_rfbs"):
        return "rFBS"
    if wh.get("is_fbp"):
        return "fbp"
    return ""


def _stocks_by_type(rows: Any, warehouses: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    lookup = _warehouse_lookup(warehouses)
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
            wh = lookup.get(wid) if wid else None
            if wh is None:
                cands = by_type_key.get(k) or []
                wh = cands[0] if cands else None
                if wh is not None:
                    wid = str(wh.get("warehouse_id") or "")
            name = _warehouse_name(wh) if wh else ""
            if not name:
                name = wid or k
            out.append({"warehouseId": wid, "name": name, "mode": k, "stock": pres})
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


def _fetch_price_rows(
    client_id: str, api_key: str, offer_ids: list[str]
) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    """仅发 HTTP 拉取价格明细，不在工作线程内碰 DB。"""
    if not offer_ids:
        return {}, None
    try:
        rows = ozon_client.get_product_prices(offer_ids=offer_ids, client_id=client_id, api_key=api_key)
    except Exception as exc:
        return None, _exc_msg(exc)
    return {str(r.get("offer_id") or ""): r for r in (rows or []) if isinstance(r, dict)}, None


def _fetch_stock_rows(
    client_id: str, api_key: str, pids: list[str], offers: list[str]
) -> tuple[Any, str | None]:
    if not pids and not offers:
        return [], None
    try:
        rows = ozon_client.get_product_stocks(
            product_ids=pids, offer_ids=offers, client_id=client_id, api_key=api_key
        )
        return rows or [], None
    except Exception as exc:
        return None, _exc_msg(exc)


def _fetch_rating_rows(
    client_id: str, api_key: str, skus: list[Any]
) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    if not skus:
        return {}, None
    try:
        rows = ozon_client.get_product_content_ratings(skus, client_id=client_id, api_key=api_key)
    except Exception as exc:
        return None, _exc_msg(exc)
    return {
        str(row.get("sku", "")): row for row in (rows or []) if isinstance(row, dict)
    }, None


# ===== products 店铺同步（任务与旧 /sync 兼容接口共用） =====


def _sync_store_products(
    session: Session,
    *,
    store_pk: int | None,
    store_name: str,
    client_id: str,
    api_key: str,
    status_filter: str | None = None,
    visibility_filter: str | None = None,
    merge_archived: bool = False,
    limit: int | None = None,
    selected_product_ids: list[str] | None = None,
    job: OnlineSyncJob | None = None,
    result: dict[str, Any] | None = None,
    store_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = result if result is not None else _new_result()
    is_selected = selected_product_ids is not None
    list_items_by_id: dict[str, dict[str, Any]] = {}
    product_ids: list[Any] = []
    if is_selected:
        # 选中同步：只回读明确选中的商品，不拉店铺全量列表，也不做孤儿清理。
        seen: set[str] = set()
        for raw_pid in selected_product_ids or []:
            pid = str(raw_pid or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            product_ids.append(pid)
    else:
        list_kwargs: dict[str, Any] = {
            "client_id": client_id,
            "api_key": api_key,
            "status_filter": status_filter,
        }
        if visibility_filter:
            list_kwargs["visibility"] = visibility_filter
        all_items = ozon_client.list_all_products(**list_kwargs)
        # 全量 ALL 不返回归档商品：兼容旧 /sync 路径额外拉取 ARCHIVED 合并，避免本地已有归档行被当成孤儿。
        if merge_archived and not status_filter and not visibility_filter:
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
            except (OzonAPIError, TypeError):
                pass  # 归档补充拉取失败或旧测试桩不支持 visibility 参数时不阻断主同步
        if limit:
            all_items = all_items[:limit]
        # 翻页边界重叠/重复 product_id 只处理一次，避免重复计数或重复写。
        seen_product_ids: set[str] = set()
        for item in all_items:
            if not isinstance(item, dict):
                continue
            raw_pid = item.get("product_id")
            if raw_pid in (None, ""):
                continue
            key = str(raw_pid)
            if key in seen_product_ids:
                continue
            seen_product_ids.add(key)
            product_ids.append(raw_pid)
            list_items_by_id[key] = item
    total = len(product_ids)

    if store_result is not None:
        store_result["total"] = total
    if job is not None:
        job.total = int(job.total or 0) + total
        _persist_job(session, job, result)

    if total == 0:
        orphan_deleted = 0
        if not is_selected and not status_filter and not visibility_filter:
            try:
                orphan_deleted = service.cleanup_orphans(session, [], store_id=store_pk)
            except Exception as exc:
                result["subErrors"]["cleanup"] += 1
                _record_error(result, f"店铺「{store_name}」清理残留商品失败：{_exc_msg(exc)}")
            if job is not None:
                job.orphan_deleted = int(job.orphan_deleted or 0) + orphan_deleted
                if store_result is not None:
                    store_result["orphanDeleted"] = orphan_deleted
                _persist_job(session, job, result)
        return {
            "total": 0,
            "synced": 0,
            "inserted": 0,
            "updated": 0,
            "failed": 0,
            "orphanDeleted": orphan_deleted,
            "cancelled": False,
        }

    synced = inserted = updated = failed = 0
    cancelled = False
    warehouses: list[dict[str, Any]] | None = None

    def get_warehouses() -> list[dict[str, Any]]:
        nonlocal warehouses
        if warehouses is None:
            try:
                warehouses = _warehouse_rows(
                    ozon_client.list_warehouses(client_id=client_id, api_key=api_key)
                )
            except Exception as exc:
                warehouses = []
                result["subErrors"]["warehouses"] += 1
                _record_error(result, f"店铺「{store_name}」仓库列表获取失败：{_exc_msg(exc)}")
        return warehouses

    for start in range(0, total, BATCH_SIZE):
        if job is not None and _stop_if_cancelled(session, job, result):
            cancelled = True
            break
        batch = product_ids[start : start + BATCH_SIZE]
        try:
            info_list = ozon_client.get_product_info_list(batch, client_id=client_id, api_key=api_key)
        except Exception as exc:
            cnt = len(batch)
            failed += cnt
            _record_error(
                result,
                f"店铺「{store_name}」第 {start + 1}-{start + cnt} 批商品详情获取失败：{_exc_msg(exc)}",
            )
            if job is not None:
                job.failed = int(job.failed or 0) + cnt
                job.processed = int(job.processed or 0) + cnt
                if store_result is not None:
                    store_result["failed"] = int(store_result.get("failed") or 0) + cnt
                _persist_job(session, job, result)
            continue

        pids = [str(i.get("id")) for i in info_list if i.get("id")]
        offers = [str(i.get("offer_id")) for i in info_list if i.get("offer_id")]
        skus = _positive_skus(info_list)
        # 价格/库存/评级是独立只读请求：批内有限并发（最多 3），线程内只发 HTTP，
        # DB 写入仍在主线程串行，保持每店顺序处理与失败隔离。
        with ThreadPoolExecutor(
            max_workers=_SUBCALL_WORKERS, thread_name_prefix="online-sync-sub"
        ) as pool:
            price_future = pool.submit(_fetch_price_rows, client_id, api_key, offers)
            stock_future = pool.submit(_fetch_stock_rows, client_id, api_key, pids, offers)
            rating_future = pool.submit(_fetch_rating_rows, client_id, api_key, skus)
            price_by_offer, price_err = price_future.result()
            stock_rows, stock_err = stock_future.result()
            rating_by_sku, rating_err = rating_future.result()

        price_by_offer = price_by_offer or {}
        if price_err is not None:
            result["subErrors"]["prices"] += 1
            _record_error(result, f"店铺「{store_name}」价格明细获取失败：{price_err}")

        stocks_by_pid: dict[str, list[dict[str, Any]]] = {}
        if stock_err is not None:
            result["subErrors"]["stocks"] += 1
            _record_error(result, f"店铺「{store_name}」库存获取失败：{stock_err}")
        elif stock_rows:
            try:
                stocks_by_pid = _stocks_by_type(stock_rows, get_warehouses())
            except Exception as exc:
                result["subErrors"]["stocks"] += 1
                _record_error(result, f"店铺「{store_name}」库存获取失败：{_exc_msg(exc)}")

        rating_by_sku = rating_by_sku or {}
        if rating_err is not None:
            result["subErrors"]["ratings"] += 1
            _record_error(result, f"店铺「{store_name}」内容评分拉取失败：{rating_err}")

        returned_ids = {str(i.get("id")) for i in info_list if isinstance(i, dict) and i.get("id") is not None}
        batch_pids = [pid for pid in returned_ids if pid]
        existing_pids: set[str] = set()
        if batch_pids:
            store_filter = [OnlineProduct.store_id == store_pk] if store_pk is not None else []
            existing_pids = {
                str(value)
                for value in session.scalars(
                    select(OnlineProduct.ozon_product_id).where(
                        *store_filter, OnlineProduct.ozon_product_id.in_(batch_pids)
                    )
                )
            }
            if store_pk is not None:
                existing_pids |= {
                    str(value)
                    for value in session.scalars(
                        select(OnlineProduct.ozon_product_id).where(
                            OnlineProduct.store_id.is_(None),
                            OnlineProduct.ozon_product_id.in_(batch_pids),
                        )
                    )
                }

        b_inserted = b_updated = b_failed = 0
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
                pid_key = str(local_data.get("ozon_product_id") or "")
                price_row = price_by_offer.get(str(ozon_info.get("offer_id") or ""))
                if price_row:
                    try:
                        local_data["price_detail"] = service.price_detail_payload(price_row, "")
                    except Exception as exc:
                        result["subErrors"]["prices"] += 1
                        _record_error(
                            result,
                            f"店铺「{store_name}」价格明细写入失败（{ozon_info.get('offer_id')}）：{_exc_msg(exc)}",
                        )
                service.upsert(session, local_data)
                if pid_key in existing_pids:
                    b_updated += 1
                else:
                    b_inserted += 1
                    existing_pids.add(pid_key)
            except Exception as exc:
                b_failed += 1
                _record_error(
                    result,
                    f"店铺「{store_name}」商品写入失败（product_id={ozon_info.get('id')}）：{_exc_msg(exc)}",
                )
        returned_ids = {str(i.get("id")) for i in info_list if isinstance(i, dict) and i.get("id") is not None}
        missing = [pid for pid in batch if str(pid) not in returned_ids]
        if missing:
            b_failed += len(missing)
            _record_error(result, f"店铺「{store_name}」有 {len(missing)} 件商品详情未返回")

        inserted += b_inserted
        updated += b_updated
        failed += b_failed
        synced += b_inserted + b_updated
        if job is not None:
            job.inserted = int(job.inserted or 0) + b_inserted
            job.updated = int(job.updated or 0) + b_updated
            job.failed = int(job.failed or 0) + b_failed
            job.processed = int(job.processed or 0) + len(batch)
            if store_result is not None:
                store_result["inserted"] = int(store_result.get("inserted") or 0) + b_inserted
                store_result["updated"] = int(store_result.get("updated") or 0) + b_updated
                store_result["failed"] = int(store_result.get("failed") or 0) + b_failed
                store_result["synced"] = int(store_result.get("synced") or 0) + b_inserted + b_updated
            _persist_job(session, job, result)

    orphan_deleted = 0
    # 选中同步绝不清理孤儿；全量同步若本轮有商品/批次失败，也不运行孤儿清理，避免部分结果误删。
    if not cancelled and not is_selected and failed == 0 and not status_filter and not visibility_filter:
        try:
            valid_ozon_ids = [str(pid) for pid in product_ids if pid]
            orphan_deleted = service.cleanup_orphans(session, valid_ozon_ids, store_id=store_pk)
        except Exception as exc:
            result["subErrors"]["cleanup"] += 1
            _record_error(result, f"店铺「{store_name}」清理残留商品失败：{_exc_msg(exc)}")
        if job is not None:
            job.orphan_deleted = int(job.orphan_deleted or 0) + orphan_deleted
            if store_result is not None:
                store_result["orphanDeleted"] = orphan_deleted
            _persist_job(session, job, result)

    return {
        "total": total,
        "synced": synced,
        "inserted": inserted,
        "updated": updated,
        "failed": failed,
        "orphanDeleted": orphan_deleted,
        "cancelled": cancelled,
    }


def _run_products(session: Session, job: OnlineSyncJob) -> None:
    request = _job_request(job)
    selected_ids = _selected_ids_from_request(request) if isinstance(request.get("ids"), list) else None
    result = _new_result(request if selected_ids is not None else None)
    targets: list[Store] = []
    if selected_ids is not None:
        # 选中同步：按本地商品所属店铺分组，只回读选中商品，不做全量列表/孤儿清理。
        rows_by_id = {
            row.id: row
            for row in session.scalars(
                select(OnlineProduct).where(OnlineProduct.id.in_(selected_ids))
            )
        }
        groups: dict[int, list[tuple[int, OnlineProduct]]] = {}
        invalid_ids: list[int] = []
        for pk in selected_ids:
            row = rows_by_id.get(pk)
            if row is None or row.store_id in (None, ""):
                invalid_ids.append(pk)
                continue
            try:
                store_pk = int(row.store_id)
            except (TypeError, ValueError):
                invalid_ids.append(pk)
                continue
            groups.setdefault(store_pk, []).append((pk, row))

        job.total = 0
        job.processed = 0
        job.failed = 0
        _persist_job(session, job, result)
        if invalid_ids:
            job.total = int(job.total or 0) + len(invalid_ids)
            job.failed = int(job.failed or 0) + len(invalid_ids)
            job.processed = int(job.processed or 0) + len(invalid_ids)
            for pk in invalid_ids[:20]:
                _record_error(result, f"选中商品不存在、已删除或未关联店铺（ID={pk}）")
            if len(invalid_ids) > 20:
                _record_error(result, f"另有 {len(invalid_ids) - 20} 件选中商品无效或未关联店铺")
            _persist_job(session, job, result)

        for store_pk, group in groups.items():
            if _stop_if_cancelled(session, job, result):
                return
            store = session.get(Store, store_pk)
            group_count = len(group)
            if not store:
                msg = f"选中商品所属店铺不存在或已删除（storeId={store_pk}）"
                result["storeErrors"].append(msg)
                _record_error(result, msg)
                job.total = int(job.total or 0) + group_count
                job.failed = int(job.failed or 0) + group_count
                job.processed = int(job.processed or 0) + group_count
                _persist_job(session, job, result)
                continue
            reason = ""
            ok, reason = _credential_ok(session, store)
            if not ok:
                credential_status, _ = store_service.store_credential_status(session, store)
                result["skippedStores"].append(
                    {
                        "storeId": store.id,
                        "ozonStoreId": store.store_id,
                        "alias": store.alias or store.store_id,
                        "credentialStatus": credential_status,
                        "reason": reason,
                    }
                )
                msg = f"店铺「{store.alias or store.store_id}」无法同步：{reason}"
                result["storeErrors"].append(msg)
                _record_error(result, msg)
                job.total = int(job.total or 0) + group_count
                job.failed = int(job.failed or 0) + group_count
                job.processed = int(job.processed or 0) + group_count
                _persist_job(session, job, result)
                continue
            client_id, api_key, store_name, resolved_pk = _credentials_for_store(session, store)
            if not client_id or not api_key:
                msg = f"店铺「{store.alias or store.store_id}」无法同步：{reason or '缺少 API 凭证'}"
                result["storeErrors"].append(msg)
                _record_error(result, msg)
                job.total = int(job.total or 0) + group_count
                job.failed = int(job.failed or 0) + group_count
                job.processed = int(job.processed or 0) + group_count
                _persist_job(session, job, result)
                continue

            store_result: dict[str, Any] = {
                "storeId": resolved_pk,
                "store": store_name,
                "total": 0,
                "inserted": 0,
                "updated": 0,
                "failed": 0,
                "orphanDeleted": 0,
            }
            result["stores"].append(store_result)
            valid_pids: list[str] = []
            invalid_rows = 0
            for pk, row in group:
                pid = str(row.ozon_product_id or row.product_id or "").strip()
                if pid:
                    valid_pids.append(pid)
                else:
                    invalid_rows += 1
                    _record_error(result, f"选中商品缺少 Ozon 商品 ID（ID={pk}），无法同步")
            if invalid_rows:
                job.total = int(job.total or 0) + invalid_rows
                job.failed = int(job.failed or 0) + invalid_rows
                job.processed = int(job.processed or 0) + invalid_rows
                store_result["failed"] = int(store_result.get("failed") or 0) + invalid_rows
                _persist_job(session, job, result)
            if not valid_pids:
                continue
            try:
                outcome = _sync_store_products(
                    session,
                    store_pk=resolved_pk,
                    store_name=store_name,
                    client_id=client_id,
                    api_key=api_key,
                    selected_product_ids=valid_pids,
                    job=job,
                    result=result,
                    store_result=store_result,
                )
            except Exception as exc:
                msg = f"店铺「{store_name}」同步选中商品失败：{_exc_msg(exc)}"
                result["storeErrors"].append(msg)
                _record_error(result, msg)
                _persist_job(session, job, result)
                continue
            if outcome.get("cancelled"):
                return
        targets = []
    else:
        if job.store_id:
            store = session.get(Store, job.store_id)
            if not store:
                msg = f"店铺不存在或已删除（storeId={job.store_id}）"
                result["storeErrors"].append(msg)
                _finish_job(session, job, "failed", result, extra_errors=[msg])
                return
            ok, reason = _credential_ok(session, store)
            if not ok:
                credential_status, _ = store_service.store_credential_status(session, store)
                result["skippedStores"].append(
                    {
                        "storeId": store.id,
                        "ozonStoreId": store.store_id,
                        "alias": store.alias or store.store_id,
                        "credentialStatus": credential_status,
                        "reason": reason,
                    }
                )
                _finish_job(
                    session, job, "failed", result,
                    extra_errors=[f"店铺「{store.alias or store.store_id}」无法同步：{reason}"],
                )
                return
            targets = [store]
        else:
            targets = list(store_service.list_syncable_stores(session))
            target_ids = {store.id for store in targets}
            for store in store_service.find_all(session):
                if store.id in target_ids:
                    continue
                credential_status, reason = store_service.store_credential_status(session, store)
                result["skippedStores"].append(
                    {
                        "storeId": store.id,
                        "ozonStoreId": store.store_id,
                        "alias": store.alias or store.store_id,
                        "credentialStatus": credential_status,
                        "reason": reason,
                    }
                )
            if not targets:
                if result["skippedStores"]:
                    detail = "；".join(
                        f"{item['alias']}：{item['reason']}" for item in result["skippedStores"]
                    )
                    msg = f"没有可同步的店铺：{detail}"
                else:
                    msg = "未找到可用店铺凭证：请确认已在店铺管理添加店铺并填写 Client ID 与 API Key"
                _finish_job(session, job, "failed", result, extra_errors=[msg])
                return

        job.total = 0
        _persist_job(session, job, result)

        for store in targets:
            client_id, api_key, store_name, store_pk = _credentials_for_store(session, store)
            if not client_id or not api_key:
                ok, reason = _credential_ok(session, store)
                msg = f"店铺「{store.alias or store.store_id}」无法同步：{reason or '缺少 API 凭证'}"
                result["storeErrors"].append(msg)
                _record_error(result, msg)
                _persist_job(session, job, result)
                continue
            store_result = {
                "storeId": store_pk,
                "store": store_name,
                "total": 0,
                "inserted": 0,
                "updated": 0,
                "failed": 0,
                "orphanDeleted": 0,
            }
            result["stores"].append(store_result)
            try:
                outcome = _sync_store_products(
                    session,
                    store_pk=store_pk,
                    store_name=store_name,
                    client_id=client_id,
                    api_key=api_key,
                    job=job,
                    result=result,
                    store_result=store_result,
                )
            except Exception as exc:
                msg = f"店铺「{store_name}」拉取商品列表失败：{_exc_msg(exc)}"
                result["storeErrors"].append(msg)
                _record_error(result, msg)
                _persist_job(session, job, result)
                continue
            if outcome.get("cancelled"):
                return

    skipped = result.get("skippedStores") or []
    extra: list[str] = []
    if targets and skipped:
        for item in skipped:
            extra.append(f"跳过店铺「{item['alias']}」：{item['reason']}")
    has_sub_errors = any(int(value or 0) > 0 for value in (result.get("subErrors") or {}).values())
    total = int(job.total or 0)
    inserted = int(job.inserted or 0)
    updated = int(job.updated or 0)
    failed = int(job.failed or 0)
    if total > 0 and failed >= total and inserted + updated == 0:
        status = "failed"
    elif total == 0:
        if result["storeErrors"]:
            status = "failed"
        elif skipped or has_sub_errors:
            status = "partial"
        else:
            status = "succeeded"
    elif failed > 0 or result["storeErrors"] or skipped or has_sub_errors:
        status = "partial"
    else:
        status = "succeeded"
    _finish_job(session, job, status, result, extra_errors=extra)


# ===== ratings 同步（任务与旧 /sync-content-scores 共用） =====


def _sync_ratings_products(
    session: Session,
    products: list[dict[str, Any]],
    resolver: Callable[[Any], tuple[bool, str, str | None, str | None, str]],
    *,
    job: OnlineSyncJob | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from ..content_optimizer import score_sync

    result = result if result is not None else _new_result()
    updated = unrated = failed = 0
    by_store: dict[Any, list[dict[str, Any]]] = {}
    for product in products:
        by_store.setdefault(product.get("storeId"), []).append(product)

    for store_key, group in by_store.items():
        if job is not None and _stop_if_cancelled(session, job, result):
            return {"updated": updated, "unrated": unrated, "failed": failed, "cancelled": True}
        ok, reason, client_id, api_key, store_name = resolver(store_key)
        if not ok or not client_id or not api_key:
            cnt = len(group)
            failed += cnt
            label = store_name or str(store_key) or "未关联店铺"
            result["storeErrors"].append(
                {"storeId": store_key, "store": label, "reason": reason or "缺少 API 凭证", "count": cnt}
            )
            _record_error(
                result,
                f"店铺「{label}」无法同步评级：{reason or '缺少 API 凭证'}（{cnt} 件）",
            )
            if job is not None:
                job.failed = int(job.failed or 0) + cnt
                job.processed = int(job.processed or 0) + cnt
                _persist_job(session, job, result)
            continue

        for start in range(0, len(group), BATCH_SIZE):
            if job is not None and _stop_if_cancelled(session, job, result):
                return {"updated": updated, "unrated": unrated, "failed": failed, "cancelled": True}
            batch = group[start : start + BATCH_SIZE]
            pids = [p.get("ozonProductId") or p.get("productId") for p in batch]
            try:
                info_rows = ozon_client.get_product_info_list(
                    pids, client_id=client_id, api_key=api_key
                )
            except Exception as exc:
                cnt = len(batch)
                failed += cnt
                _record_error(
                    result,
                    f"店铺「{store_name}」第 {start + 1}-{start + cnt} 批商品详情获取失败：{_exc_msg(exc)}",
                )
                if job is not None:
                    job.failed = int(job.failed or 0) + cnt
                    job.processed = int(job.processed or 0) + cnt
                    _persist_job(session, job, result)
                continue

            info_by_id = {
                str(row.get("id")): row
                for row in (info_rows or [])
                if isinstance(row, dict) and row.get("id") is not None
            }
            sku_list: list[Any] = []
            seen_skus: set[str] = set()
            for product in batch:
                pid = str(product.get("ozonProductId") or product.get("productId") or "")
                info = info_by_id.get(pid) or {}
                sku = info.get("sku")
                if sku not in (None, "") and str(sku) not in seen_skus:
                    seen_skus.add(str(sku))
                    sku_list.append(sku)

            rating_by_sku: dict[str, dict[str, Any]] = {}
            if sku_list:
                try:
                    ratings = ozon_client.get_product_content_ratings(
                        sku_list, client_id=client_id, api_key=api_key
                    )
                    rating_by_sku = {
                        str(row.get("sku")): row
                        for row in (ratings or [])
                        if isinstance(row, dict) and row.get("sku") not in (None, "")
                    }
                except Exception as exc:
                    cnt = len(batch)
                    failed += cnt
                    _record_error(
                        result,
                        f"店铺「{store_name}」第 {start + 1}-{start + cnt} 批内容评级获取失败：{_exc_msg(exc)}",
                    )
                    if job is not None:
                        job.failed = int(job.failed or 0) + cnt
                        job.processed = int(job.processed or 0) + cnt
                        _persist_job(session, job, result)
                    continue

            b_updated = b_unrated = b_failed = 0
            for product in batch:
                try:
                    pid = str(product.get("ozonProductId") or product.get("productId") or "")
                    info = info_by_id.get(pid) or {}
                    sku = info.get("sku")
                    rating_row = rating_by_sku.get(str(sku)) if sku not in (None, "") else None
                    score = (rating_row or {}).get("rating")
                    if score is None:
                        b_unrated += 1
                        continue
                    payload = service.content_rating_payload(
                        sku, score, (rating_row or {}).get("groups")
                    )
                    ozon_product_id = product.get("ozonProductId") or product.get("productId")
                    service.upsert(
                        session,
                        {
                            "ozon_product_id": ozon_product_id,
                            "content_score": float(payload["rating"]),
                            "content_groups": payload,
                            "last_synced_at": payload["syncedAt"],
                        },
                    )
                    # Settle the latest pending projection for this product so list/ring and
                    # official cache never diverge after a score sync.
                    score_sync.settle_latest_with_payload(
                        session,
                        store_id=product.get("storeId"),
                        ozon_product_id=ozon_product_id,
                        offer_id=product.get("ozonOfferId"),
                        rating_payload=payload,
                        official=float(payload["rating"]),
                        manual=True,
                    )
                    b_updated += 1
                except Exception as exc:
                    b_failed += 1
                    _record_error(
                        result,
                        f"店铺「{store_name}」评级写入失败（product_id="
                        f"{product.get('ozonProductId') or product.get('productId')}）：{_exc_msg(exc)}",
                    )
            updated += b_updated
            unrated += b_unrated
            failed += b_failed
            if job is not None:
                job.updated = int(job.updated or 0) + b_updated
                job.unrated = int(job.unrated or 0) + b_unrated
                job.failed = int(job.failed or 0) + b_failed
                job.processed = int(job.processed or 0) + len(batch)
                _persist_job(session, job, result)

    return {"updated": updated, "unrated": unrated, "failed": failed, "cancelled": False}


def _load_products(session: Session, store_id: int | None = None) -> list[dict[str, Any]]:
    stmt = select(OnlineProduct).order_by(OnlineProduct.id.asc())
    if store_id is not None:
        stmt = stmt.where(OnlineProduct.store_id == store_id)
    rows = list(session.scalars(stmt))
    return [service.row_dict(row) for row in rows]


def _run_ratings(session: Session, job: OnlineSyncJob) -> None:
    request = _job_request(job)
    selected_ids = _selected_ids_from_request(request) if isinstance(request.get("ids"), list) else None
    result = _new_result(request if selected_ids is not None else None)
    products = _load_products(session, job.store_id)
    if selected_ids is not None:
        # 勾选后同步内容评级只处理选中商品，避免误触全量。
        wanted = set(selected_ids)
        products = [product for product in products if product.get("id") in wanted]
    job.total = len(products)
    job.processed = 0
    _persist_job(session, job, result)
    if not products:
        _finish_job(session, job, "succeeded", result)
        return

    def resolver(store_key: Any) -> tuple[bool, str, str | None, str | None, str]:
        store = None
        if store_key not in (None, ""):
            store = _resolve_store(session, store_key)
        name = (store.alias or store.store_id) if store else str(store_key or "")
        if not store:
            return False, "商品未关联店铺或店铺已删除，无法获取店铺凭证", None, None, name
        ok, reason = _credential_ok(session, store)
        if not ok:
            return False, reason, None, None, name
        client_id, api_key, store_name, _ = _credentials_for_store(session, store)
        return True, "", client_id, api_key, store_name or name

    outcome = _sync_ratings_products(session, products, resolver, job=job, result=result)
    if outcome.get("cancelled"):
        return
    total = int(job.total or 0)
    updated = int(job.updated or 0)
    failed = int(job.failed or 0)
    has_store_errors = bool(result.get("storeErrors"))
    if total > 0 and failed >= total and updated == 0:
        status = "failed"
    elif failed > 0 or has_store_errors:
        status = "partial"
    else:
        status = "succeeded"
    _finish_job(session, job, status, result)


# ===== 后台线程 / 创建 / 取消 / 启动核对 =====


def _run_job(job_id: str, factory: sessionmaker, kind: str, store_id: int | None = None) -> None:
    with factory() as db:
        job = db.get(OnlineSyncJob, job_id)
        if not job:
            return
        job.status = "running"
        job.started_at = _now()
        job.updated_at = job.started_at
        job.error = ""
        db.commit()
        try:
            if kind == "products":
                _run_products(db, job)
            elif kind == "ratings":
                _run_ratings(db, job)
            else:
                raise ValueError(f"不支持的同步任务类型: {kind}")
        except Exception as exc:  # noqa: BLE001 - 任务异常必须落终态
            try:
                db.rollback()
            except Exception:
                pass
            job = db.get(OnlineSyncJob, job_id)
            if not job:
                return
            message = f"任务执行异常：{_exc_msg(exc)}"
            previous = job.error or ""
            job.status = "failed"
            job.error = f"{previous}；{message}" if previous else message
            job.finished_at = _now()
            job.updated_at = job.finished_at
            db.commit()


def _start_worker(job_id: str, factory: sessionmaker, kind: str, store_id: int | None) -> None:
    thread = threading.Thread(
        target=_run_job,
        args=(job_id, factory, kind, store_id),
        daemon=True,
        name=f"online-sync-{kind}-{job_id[:8]}",
    )
    thread.start()


def create_job(
    session: Session,
    kind: str,
    store_id_ref: Any = None,
    *,
    ids: list[int] | None = None,
    factory: sessionmaker | None = None,
) -> tuple[OnlineSyncJob, bool]:
    """创建后台任务；同 kind 存在 queued/running 任务时幂等返回现有任务。

    传 ``ids``（本地 ``online_products.id`` 列表）时只同步所选商品：严格校验
    非空、存在、已关联店铺、不跨指定 storeId 店铺；``None``/不传保持原全量或
    单店全量语义。
    """
    if kind not in KINDS:
        raise ValueError("kind 必须为 products 或 ratings")
    target_pk: int | None = None
    if store_id_ref not in (None, ""):
        store = _resolve_store(session, store_id_ref)
        if not store:
            raise LookupError(f"店铺不存在：{store_id_ref}")
        target_pk = store.id

    selected_ids: list[int] | None = None
    if ids is not None:
        if not isinstance(ids, (list, tuple)):
            raise SyncJobValidationError("ids 必须为商品 ID 列表")
        if not ids:
            raise SyncJobValidationError("请先勾选需要同步的商品（ids 不能为空）")
        if len(ids) > 5000:
            raise SyncJobValidationError("单次最多同步 5000 件选中商品，请分批操作")
        normalized: list[int] = []
        seen: set[int] = set()
        for raw in ids:
            if isinstance(raw, bool):
                raise SyncJobValidationError("商品 ID 必须为正整数")
            try:
                pk = int(raw)
            except (TypeError, ValueError):
                raise SyncJobValidationError(f"无效的商品 ID：{raw}") from None
            if pk <= 0:
                raise SyncJobValidationError(f"无效的商品 ID：{raw}")
            if pk in seen:
                continue
            seen.add(pk)
            normalized.append(pk)
        rows = list(
            session.scalars(select(OnlineProduct).where(OnlineProduct.id.in_(normalized)))
        )
        rows_by_id = {row.id: row for row in rows}
        missing = [pk for pk in normalized if pk not in rows_by_id]
        if missing:
            sample = "、".join(str(pk) for pk in missing[:5])
            raise SyncJobValidationError(f"选中商品不存在或已删除：ID {sample}")
        for pk in normalized:
            row = rows_by_id[pk]
            if row.store_id in (None, ""):
                raise SyncJobValidationError(f"选中商品（ID={pk}）未关联店铺，无法同步")
            try:
                row_store_pk = int(row.store_id)
            except (TypeError, ValueError):
                raise SyncJobValidationError(f"选中商品（ID={pk}）店铺归属无效") from None
            if target_pk is not None and row_store_pk != target_pk:
                raise SyncJobValidationError("选中商品不属于指定店铺，已拒绝跨店同步")
        store_ids = {int(rows_by_id[pk].store_id) for pk in normalized}
        existing_store_ids = set(
            session.scalars(select(Store.id).where(Store.id.in_(store_ids)))
        )
        missing_stores = sorted(store_ids - existing_store_ids)
        if missing_stores:
            sample = "、".join(str(pk) for pk in missing_stores[:5])
            raise SyncJobValidationError(f"选中商品所属店铺不存在或已删除：店铺 ID {sample}")
        selected_ids = normalized

    request_payload = {"ids": selected_ids} if selected_ids is not None else None

    with _create_lock:
        existing = session.scalar(
            select(OnlineSyncJob)
            .where(OnlineSyncJob.kind == kind, OnlineSyncJob.status.in_(ACTIVE_STATUSES))
            .order_by(OnlineSyncJob.created_at.desc(), OnlineSyncJob.id.desc())
            .limit(1)
        )
        if existing:
            return existing, True
        job = OnlineSyncJob(
            id=uuid.uuid4().hex,
            kind=kind,
            store_id=target_pk,
            status="queued",
            total=0,
            processed=0,
            inserted=0,
            updated=0,
            unrated=0,
            failed=0,
            orphan_deleted=0,
            error="",
            result_json={"request": request_payload} if request_payload else None,
            cancel_requested=False,
            created_at=_now(),
            updated_at=_now(),
        )
        session.add(job)
        session.commit()
        session.refresh(job)
        # 结束读事务，避免后台线程/测试内存库与请求会话同时持有事务。
        session.commit()
        actual_factory = factory or sessionmaker(bind=session.get_bind(), expire_on_commit=False)
        try:
            _start_worker(job.id, actual_factory, kind, target_pk)
        except Exception as exc:  # noqa: BLE001 - 线程启动失败必须落 failed
            job.status = "failed"
            job.error = f"后台任务线程启动失败：{_exc_msg(exc)}"
            job.finished_at = _now()
            job.updated_at = job.finished_at
            session.commit()
            return job, False
        session.refresh(job)
        return job, False


def request_cancel(session: Session, job_id: str) -> OnlineSyncJob | None:
    job = session.get(OnlineSyncJob, job_id)
    if not job:
        return None
    if job.status not in ACTIVE_STATUSES:
        return job
    job.cancel_requested = True
    job.updated_at = _now()
    session.commit()
    session.refresh(job)
    return job


def mark_interrupted(factory: sessionmaker) -> int:
    """把上一次进程遗留的 queued/running 任务如实标记为 interrupted，不自动重发。"""
    changed = 0
    with factory() as db:
        jobs = list(
            db.scalars(
                select(OnlineSyncJob).where(OnlineSyncJob.status.in_(ACTIVE_STATUSES))
            )
        )
        now = _now()
        for job in jobs:
            message = "服务重启时任务未完成，已标记为中断；请重新点击同步"
            previous = job.error or ""
            job.status = "interrupted"
            job.error = f"{previous}；{message}" if previous else message
            job.finished_at = now
            job.updated_at = now
            changed += 1
        db.commit()
    return changed


# ===== 旧同步接口兼容实现 =====


def _record_status_run(
    session: Session,
    *,
    store_pk: int | None,
    trigger: str,
    total: int,
    synced: int,
    failed: int,
    started_at: datetime,
) -> None:
    """记录在线商品同步运行审计（p28 OnlineStatusSyncRun）。"""
    if failed == 0:
        run_status = "ok"
    elif synced:
        run_status = "partial"
    else:
        run_status = "failed"
    try:
        session.add(
            OnlineStatusSyncRun(
                store_id=store_pk,
                trigger=trigger,
                status=run_status,
                requested=int(total or 0),
                succeeded=int(synced or 0),
                failed=int(failed or 0),
                skipped=0,
                error_message="" if failed == 0 else f"{failed} 件商品同步失败",
                started_at=started_at,
                finished_at=_now(),
            )
        )
        session.flush()
    except Exception:
        pass


def sync_products_legacy(
    session: Session,
    store_id: Any = None,
    status_filter: str | None = None,
    limit: int | None = None,
    visibility_filter: str | None = None,
) -> dict[str, Any]:
    """兼容旧同步接口：传入 storeId 单店同步；否则遍历全部可同步店铺并逐店隔离。

    单店响应维持旧字段（无 storeResults）；多店响应返回旧聚合字段兼容字段
    storeResults / skippedStores（中文原因）。
    """
    if store_id not in (None, ""):
        store = _resolve_store(session, store_id)
        if not store:
            raise LookupError(f"店铺不存在：{store_id}")
        ok, reason = _credential_ok(session, store)
        if not ok:
            raise LookupError(f"店铺「{store.alias or store.store_id}」无法同步：{reason}")
        client_id, api_key, store_name, store_pk = _credentials_for_store(session, store)
        if not client_id or not api_key:
            raise LookupError(
                "未找到可用店铺凭证：请确认已在店铺管理添加店铺并填写 Client ID 与 API Key"
            )
        started_at = _now()
        result = _new_result()
        outcome = _sync_store_products(
            session,
            store_pk=store_pk,
            store_name=store_name,
            client_id=client_id,
            api_key=api_key,
            status_filter=status_filter,
            visibility_filter=visibility_filter,
            merge_archived=True,
            limit=limit,
            job=None,
            result=result,
        )
        _record_status_run(
            session, store_pk=store_pk, trigger="full", total=outcome["total"],
            synced=outcome["synced"], failed=outcome["failed"], started_at=started_at,
        )
        return {
            "total": outcome["total"],
            "synced": outcome["synced"],
            "inserted": outcome["inserted"],
            "updated": outcome["updated"],
            "failed": outcome["failed"],
            "orphanDeleted": outcome["orphanDeleted"],
            "storeId": store_id,
            "storeName": store_name,
        }

    stores = store_service.find_all(session)
    ck_statuses = store_service.ck_status_by_client_ids(
        session, [store.client_id or store.store_id or "" for store in stores]
    )
    store_results: list[dict[str, Any]] = []
    skipped_stores: list[dict[str, Any]] = []
    aggregate = {"total": 0, "synced": 0, "inserted": 0, "updated": 0, "failed": 0, "orphanDeleted": 0}

    for store in stores:
        alias = store.alias or store.store_id or ""
        ck = ck_statuses.get((store.client_id or "").strip(), "已失效")
        credential_status, reason = store_service.store_credential_status(
            session, store, ck_status=ck
        )
        if credential_status != "ok":
            skipped_stores.append({
                "storeId": store.id,
                "ozonStoreId": store.store_id,
                "alias": alias,
                "credentialStatus": credential_status,
                "reason": reason,
            })
            continue
        store_pk = store.id
        ozon_store_id = store.store_id
        client_id = str(store.client_id or store.store_id or "").strip()
        api_key = service._decrypt(store.api_key)
        try:
            store_started_at = _now()
            result = _sync_store_products(
                session,
                store_pk=store_pk,
                store_name=alias,
                client_id=client_id,
                api_key=api_key or "",
                status_filter=status_filter,
                visibility_filter=visibility_filter,
                merge_archived=True,
                limit=limit,
                job=None,
                result=_new_result(),
            )
            _record_status_run(
                session, store_pk=store_pk, trigger="full", total=result["total"],
                synced=result["synced"], failed=result["failed"], started_at=store_started_at,
            )
            # 逐店提交：保证已成功店铺落库，同时让下一店失败回滚不影响前面结果。
            session.commit()
            store_results.append({
                "storeId": store_pk,
                "ozonStoreId": ozon_store_id,
                "alias": alias,
                "ok": True,
                "total": result["total"],
                "synced": result["synced"],
                "inserted": result["inserted"],
                "updated": result["updated"],
                "failed": result["failed"],
                "orphanDeleted": result["orphanDeleted"],
                "error": "",
            })
            for key in aggregate:
                aggregate[key] += int(result.get(key) or 0)
        except Exception as exc:  # noqa: BLE001 - 单店失败隔离，不阻断其它店铺
            session.rollback()
            if isinstance(exc, OzonAPIError):
                status_part = f"Ozon 返回 {exc.status_code} " if exc.status_code else ""
                message = f"同步失败：{status_part}{exc.message}".strip()
            else:
                message = f"同步失败：{exc}"
            store_results.append({
                "storeId": store_pk,
                "ozonStoreId": ozon_store_id,
                "alias": alias,
                "ok": False,
                "total": 0,
                "synced": 0,
                "inserted": 0,
                "updated": 0,
                "failed": 0,
                "orphanDeleted": 0,
                "error": message[:300],
            })

    return {
        **aggregate,
        "storeId": None,
        "storeName": "",
        "storeResults": store_results,
        "skippedStores": skipped_stores,
    }


def sync_ratings_legacy(session: Session) -> dict[str, int]:
    products = _load_products(session)
    result = _new_result()

    def resolver(store_key: Any) -> tuple[bool, str, str | None, str | None, str]:
        client_id, api_key, store_name, _ = service.get_store_info(session, store_key)
        if not client_id or not api_key:
            return False, "未授权：缺少可用店铺凭证（Client ID / API Key）", None, None, store_name
        return True, "", client_id, api_key, store_name

    outcome = _sync_ratings_products(session, products, resolver, job=None, result=result)
    return {
        "total": len(products),
        "updated": outcome["updated"],
        "unrated": outcome["unrated"],
        "failed": outcome["failed"],
    }
