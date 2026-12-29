"""在线商品服务。

自旧 models/online_product.py 平移：Ozon 详情 → 本地字段转换（from_ozon_info，
兼容 v2/v3 响应）、字段名映射（grp/original_price ↔ group/originalPrice）、
分页筛选、upsert 去重、孤儿清理，全部语义保留。

跨模块依赖说明：店铺名/凭据来自 store 模块（读依赖，已文档化）；
Ozon HTTP 调用走 erp.shared.ozon_client。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from ...shared import ozon_client
from ...shared.ozon_client import OzonAPIError, map_ozon_status_to_frontend
from ..store import service as store_service
from . import category_label, status_issues
from .models import OnlineProduct, OnlineStatusSyncRun

# DB 列名 → 前端字段名（仅列名不同的字段）
_DB_TO_FRONTEND = {
    "grp": "group",
    "original_price": "originalPrice",
    "source_id": "sourceId",
    "product_id": "productId",
    "merge_no": "mergeNo",
    "sku_id": "skuId",
    "platform_sku": "platformSku",
    "source_link": "sourceLink",
    "source_name": "sourceName",
    "store_id": "storeId",
    "ozon_product_id": "ozonProductId",
    "ozon_offer_id": "ozonOfferId",
    "ozon_status": "ozonStatus",
    "last_synced_at": "lastSyncedAt",
    "status_checked_at": "statusCheckedAt",
    "status_snapshot": "statusSnapshot",
    "issues_json": "issues",
    "issue_level": "issueLevel",
    "issue_count": "issueCount",
    "status_sync_error": "statusSyncError",
    "content_score": "contentScore",
    "content_groups": "contentGroups",
    "price_detail": "priceDetail",
    "stocks_json": "stocks",
    "created_at": "createdAt",
    "updated_at": "updatedAt",
}
_FRONTEND_TO_DB = {v: k for k, v in _DB_TO_FRONTEND.items()}

# 只读状态字段不进入 EDITABLE_FIELDS，防止手改快照/问题/同步时间。
EDITABLE_FIELDS = {
    "group", "rating", "status", "price", "originalPrice", "stock",
    "note", "publisher", "category", "stocks", "priceDetail",
}
BATCH_EDITABLE_FIELDS = {"group", "rating", "status", "note", "publisher"}

STATUS_ORDER = [
    "onsale", "ready", "reviewing", "error", "rejected", "offline", "archived", "not_updated",
]
STATUS_LABELS = status_issues.STATUS_LABELS

# 列表排序白名单：前端参数名（sortBy）→ ORM 列。含任务约定的 total_stock /
# content_rating 与方案 v2 的 stock / content_score 两种命名，全部指向同一列。
SORT_COLUMNS = {
    "stock": OnlineProduct.stock,
    "total_stock": OnlineProduct.stock,
    "total_fbs_stock": OnlineProduct.stock,
    "content_score": OnlineProduct.content_score,
    "content_rating": OnlineProduct.content_score,
    "score": OnlineProduct.content_score,
    "listed_at": OnlineProduct.created_at,
    "created_at": OnlineProduct.created_at,
    "time": OnlineProduct.time,
    "updated_at": OnlineProduct.updated_at,
}
SORT_DIRECTIONS = {"asc", "desc"}

# 概览口径：官方分低于该值且已有官方评级缓存（content_groups 非空）计为低分。
LOW_SCORE_THRESHOLD = 60.0
# 内容评分筛选桶（与前端评分三档一致）；后端全量过滤，避免只过滤当前页导致展示不全。
RATING_BUCKETS = ("low", "mid", "high", "unrated")


def _has_official_groups(groups: Any) -> bool:
    """官方评级缓存是否真实存在：dict payload 含非空 groups，或非空 list。"""
    if isinstance(groups, dict):
        inner = groups.get("groups")
        return isinstance(inner, list) and len(inner) > 0
    return isinstance(groups, list) and len(groups) > 0


class OnlineProductError(ValueError):
    """业务错误，router 层转为 HTTP 4xx。"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _status_ttl_seconds() -> int:
    from ...core import config

    return status_issues.ttl_seconds_from_env(getattr(config, "ONLINE_STATUS_TTL_SECONDS", 3600))


def row_dict(row: OnlineProduct) -> dict[str, Any]:
    data = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    item = {_DB_TO_FRONTEND.get(key, key): value for key, value in data.items()}
    status = str(item.get("status") or "")
    checked_at = item.get("statusCheckedAt")
    stale, stale_reason = status_issues.compute_stale(checked_at, ttl_seconds=_status_ttl_seconds())
    issues = item.get("issues")
    if not isinstance(issues, list):
        issues = []
    item["issues"] = issues
    item["issueLevel"] = str(item.get("issueLevel") or "")
    item["issueCount"] = int(item.get("issueCount") or 0)
    item["statusSyncError"] = str(item.get("statusSyncError") or "")
    item["statusLabel"] = STATUS_LABELS.get(status, status)
    item["statusStale"] = stale
    item["staleReason"] = stale_reason
    item["statusDetail"] = status_issues.build_status_detail(
        item.get("statusSnapshot") if isinstance(item.get("statusSnapshot"), dict) else None,
        checked_at=checked_at,
        stale=stale,
        stale_reason=stale_reason,
        sync_error=item["statusSyncError"],
        issues=issues,
        raw_status=str(item.get("ozonStatus") or ""),
        status=status,
    )
    return item


def _parse_price(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _extract_content_score(data: dict[str, Any]) -> float | None:
    for key in ("content_score", "content_rating_score", "content_rating"):
        value = data.get(key)
        if isinstance(value, dict):
            value = value.get("value") or value.get("score") or value.get("rating")
        try:
            return float(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            continue
    return None


def _normalize_mode(value: Any) -> str:
    """Ozon 模式枚举 → BCS 展示口径（rfbs→rFBS、ogl→OGL、fbs→OGL、fbp→fbp）。"""
    text = str(value or "").strip()
    low = text.lower()
    if low == "rfbs":
        return "rFBS"
    if low == "ogl":
        return "OGL"
    if low == "fbs":
        return "OGL"
    if low == "fbp":
        return "fbp"
    if low == "fbo":
        return "FBO"
    return text


def _normalize_stocks(raw_stocks: Any) -> tuple[list[dict[str, Any]], int]:
    """把 Ozon stocks 归一为 [{warehouseId,name,mode,stock}] + 总量。

    每仓库存键兼容 present/stock/count；仓库名取 name/warehouse_name 等多键；
    模式优先取 type/mode/warehouse_type/schema_type，缺失时按 is_rfbs/is_fbp 推导。
    """
    items: list[Any] = []
    if isinstance(raw_stocks, dict):
        items = raw_stocks.get("stocks") or []
    elif isinstance(raw_stocks, list):
        items = raw_stocks
    stocks: list[dict[str, Any]] = []
    total = 0
    for raw in items:
        if not isinstance(raw, dict):
            continue
        present = raw.get("present")
        if present is None:
            present = raw.get("stock")
        if present is None:
            present = raw.get("count", 0)
        try:
            count = int(present or 0)
        except (TypeError, ValueError):
            count = 0
        warehouse_id = str(raw.get("warehouse_id") or raw.get("warehouseId") or raw.get("id") or "")
        if not warehouse_id and isinstance(raw.get("warehouse_ids"), list) and raw["warehouse_ids"]:
            warehouse_id = str(raw["warehouse_ids"][0])
        raw_name = raw.get("name") or raw.get("warehouse_name") or raw.get("warehouseName") or ""
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        mode = _normalize_mode(raw.get("type") or raw.get("mode") or raw.get("warehouse_type") or raw.get("schema_type") or "")
        if not mode:
            if raw.get("is_rfbs") or raw.get("isRfbs"):
                mode = "rFBS"
            elif raw.get("is_fbp") or raw.get("isFbp"):
                mode = "fbp"
        stocks.append({"warehouseId": warehouse_id, "name": name or warehouse_id, "mode": mode, "stock": count})
        total += count
    return stocks, total


def from_ozon_info(
    ozon_info: dict[str, Any],
    store_name: str = "",
    store_id: int | None = None,
    publisher: str = "",
    session: Session | None = None,
) -> dict[str, Any]:
    """Ozon /v3/product/info 详情 → 本地字段结构（兼容 v2/v3 两种响应格式）。

    ``session`` 只用于把 description_category_id 翻成中文类目路径；不传也能工作，
    此时 category 退回 ``Ozon类目#<id>``。
    """
    raw_price = ozon_info.get("price")
    if isinstance(raw_price, dict):
        price = _parse_price(raw_price.get("price"))
        old_price = _parse_price(raw_price.get("old_price"))
        marketing_price = _parse_price(raw_price.get("marketing_price"))
    else:
        price = _parse_price(raw_price)
        old_price = _parse_price(ozon_info.get("old_price"))
        marketing_price = _parse_price(ozon_info.get("min_price"))

    normalized_stocks, total_present = _normalize_stocks(ozon_info.get("stocks", []) or [])

    sources = ozon_info.get("sources", []) or []
    sales = sum(int(s.get("count", 0) or 0) for s in sources if isinstance(s, dict))

    # 统一状态/问题解析：v3 statuses/errors/availabilities/visibility_details，
    # 并兼容旧顶层 status:active fixture（derive_status 兜底 onsale）。
    checked_at = _now()
    status_payload = status_issues.build_status_payload(ozon_info, checked_at)
    frontend_status = status_payload["status"]
    ozon_status = status_payload["ozonStatus"]

    ozon_product_id = str(ozon_info.get("id", "") or "")
    offer_id = str(ozon_info.get("offer_id", "") or "")

    primary_image = ozon_info.get("primary_image", "") or ""
    if isinstance(primary_image, list):
        primary_image = primary_image[0] if primary_image else ""
    if not primary_image:
        images = ozon_info.get("images", []) or []
        if images:
            primary_image = images[0] if isinstance(images[0], str) else (images[0].get("file_name") or "")

    category_id = ozon_info.get("description_category_id") or ozon_info.get("category_id", "")
    type_id = ozon_info.get("type_id", "")
    category_text = category_label.resolve_or_number(session, category_id, type_id)

    return {
        "sku": offer_id,
        "title": ozon_info.get("name", "") or "",
        "image": primary_image,
        "status": frontend_status,
        "price": price,
        "original_price": old_price or marketing_price,
        "sales": sales,
        "stock": total_present,
        "stocks_json": normalized_stocks,
        "category": category_text,
        "store": store_name,
        "publisher": publisher,
        "time": _now(),
        "product_id": ozon_product_id,
        "ozon_product_id": ozon_product_id,
        "ozon_offer_id": offer_id,
        "sku_id": (str(ozon_info.get("sku")) if ozon_info.get("sku") not in (None, "") else None),
        "store_id": store_id,
        "ozon_status": ozon_status,
        "status_checked_at": status_payload["statusCheckedAt"],
        "status_snapshot": status_payload["statusSnapshot"],
        "issues_json": status_payload["issues"],
        "issue_level": status_payload["issueLevel"],
        "issue_count": status_payload["issueCount"],
        "status_sync_error": "",
        "content_score": _extract_content_score(ozon_info),
        "last_synced_at": checked_at,
    }


# ===== 查询 =====


def apply_filters(
    stmt: Any,
    filters: dict[str, Any] | None = None,
    keyword: str = "",
) -> Any:
    """统一筛选谓词：列表与状态计数共用同一份语义（除 status 外的口径可控）。"""
    filters = filters or {}
    status_value = filters.get("status")
    if status_value:
        if str(status_value) == "needs_fix":
            # 页签“待修改”别名：只按 issueLevel=warning 过滤，不改变主状态。
            stmt = stmt.where(OnlineProduct.issue_level == "warning")
        else:
            stmt = stmt.where(OnlineProduct.status == filters["status"])
    if filters.get("issueLevel"):
        stmt = stmt.where(OnlineProduct.issue_level == str(filters["issueLevel"]))
    if filters.get("group"):
        stmt = stmt.where(OnlineProduct.grp == filters["group"])
    rating_value = str(filters.get("rating") or "").strip()
    if rating_value:
        if rating_value == "unrated":
            stmt = stmt.where(OnlineProduct.content_score.is_(None))
        elif rating_value == "low":
            stmt = stmt.where(OnlineProduct.content_score < 50)
        elif rating_value == "mid":
            stmt = stmt.where(OnlineProduct.content_score >= 50, OnlineProduct.content_score < 80)
        elif rating_value == "high":
            stmt = stmt.where(OnlineProduct.content_score >= 80)
        else:
            # 其余值保持旧口径：本地文本 rating 精确匹配。
            stmt = stmt.where(OnlineProduct.rating == rating_value)
    if filters.get("store"):
        stmt = stmt.where(OnlineProduct.store == filters["store"])
    store_ref = filters.get("storeId")
    if store_ref not in (None, ""):
        raw_ref = str(store_ref).strip()
        if raw_ref.lower() == "unbound":
            known_ids = store_service.store_id_select()
            stmt = stmt.where(
                (OnlineProduct.store_id.is_(None)) | (OnlineProduct.store_id.not_in(known_ids))
            )
        else:
            try:
                store_id = int(raw_ref)
            except (TypeError, ValueError):
                raise OnlineProductError("无效的店铺筛选参数 storeId") from None
            stmt = stmt.where(OnlineProduct.store_id == store_id)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(
            (OnlineProduct.title.ilike(like))
            | (OnlineProduct.sku.ilike(like))
            | (OnlineProduct.note.ilike(like))
            | (OnlineProduct.product_id.ilike(like))
            | (OnlineProduct.ozon_offer_id.ilike(like))
        )
    return stmt


def normalize_sort(sort_by: str | None, sort_dir: str | None) -> tuple[Any, str]:
    """把前端 sortBy/sortDir 归一为 (列, 方向)；非法值由 router 层先 422，这里兜底默认。"""
    column = SORT_COLUMNS.get(str(sort_by or "").strip().lower(), OnlineProduct.updated_at)
    direction = str(sort_dir or "").strip().lower() or "desc"
    if direction not in SORT_DIRECTIONS:
        direction = "desc"
    return column, direction


def _order_clause(column: Any, direction: str) -> Any:
    primary = column.asc() if direction == "asc" else column.desc()
    if column is OnlineProduct.content_score:
        # 未评分(NULL) 永远排在最后：PostgreSQL 默认 DESC NULLS FIRST 会让
        # 几千条未评分商品占满第一页，看起来像“同步后评分不见了”。
        primary = primary.nulls_last()
    if column is OnlineProduct.updated_at:
        return [primary, OnlineProduct.id.desc()]
    # 次级键保证分页稳定：同值时按 updated_at desc、id desc。
    return [primary, OnlineProduct.updated_at.desc(), OnlineProduct.id.desc()]


def find_all(
    session: Session,
    filters: dict[str, Any] | None = None,
    page: int = 1,
    page_size: int = 50,
    keyword: str = "",
    sort_by: str | None = None,
    sort_dir: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    stmt = apply_filters(select(OnlineProduct), filters, keyword)

    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    column, direction = normalize_sort(sort_by, sort_dir)
    rows = session.scalars(
        stmt.order_by(*_order_clause(column, direction)).limit(page_size).offset((page - 1) * page_size)
    ).all()
    items = [row_dict(row) for row in rows]
    return resolve_store_names(session, items), total


def resolve_store_names(session: Session, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """读取时按 store_id 批量映射当前店铺别名（一次 IN 查询），避免改名后展示过期。"""
    if not rows:
        return rows
    store_ids = {
        int(row["storeId"]) for row in rows
        if row.get("storeId") not in (None, "") and str(row.get("storeId")).lstrip("-").isdigit()
    }
    names = {store.id: (store.alias or store.store_id or "") for store in store_service.find_by_ids(session, list(store_ids))}
    for row in rows:
        raw_id = row.get("storeId")
        if raw_id in (None, ""):
            row["store"] = row.get("store") or "未关联店铺"
            continue
        try:
            pk = int(raw_id)
        except (TypeError, ValueError):
            row["store"] = row.get("store") or "未关联店铺"
            continue
        alias = names.get(pk)
        row["store"] = alias or row.get("store") or "已删除店铺"
    return rows


def list_store_options(session: Session) -> dict[str, Any]:
    """店铺表全量 + 在线商品按 store_id 的一次聚合计数（无 N+1、不调外部 Ozon）。"""
    stores = store_service.find_all(session)
    count_rows = session.execute(
        select(
            OnlineProduct.store_id,
            func.count(OnlineProduct.id),
            func.max(OnlineProduct.last_synced_at),
        )
        .where(OnlineProduct.store_id.is_not(None))
        .group_by(OnlineProduct.store_id)
    ).all()
    counts: dict[int, tuple[int, str | None]] = {}
    for store_id, product_count, last_synced_at in count_rows:
        try:
            counts[int(store_id)] = (int(product_count or 0), last_synced_at)
        except (TypeError, ValueError):
            continue
    ck_statuses = store_service.ck_status_by_client_ids(
        session, [store.client_id or store.store_id or "" for store in stores]
    )
    options: list[dict[str, Any]] = []
    for store in stores:
        ck = ck_statuses.get((store.client_id or "").strip(), "已失效")
        credential_status, reason = store_service.store_credential_status(session, store, ck_status=ck)
        product_count, last_synced_at = counts.get(store.id, (0, None))
        options.append({
            "id": store.id,
            "ozonStoreId": store.store_id,
            "alias": store.alias or store.store_id or "",
            "authType": store.auth_type,
            "authStatus": store.auth_status,
            "credentialStatus": credential_status,
            "syncable": credential_status == "ok",
            "reason": reason,
            "productCount": product_count,
            "lastSyncedAt": last_synced_at,
        })
    known_ids = store_service.store_id_select()
    unbound = int(session.scalar(
        select(func.count()).select_from(OnlineProduct).where(
            (OnlineProduct.store_id.is_(None)) | (OnlineProduct.store_id.not_in(known_ids))
        )
    ) or 0)
    return {
        "list": options,
        "totalStores": len(options),
        "syncableStores": sum(1 for option in options if option["syncable"]),
        "unboundProductCount": unbound,
    }


def find_by_id(session: Session, item_id: int) -> dict[str, Any] | None:
    try:
        pk = int(item_id)
    except (TypeError, ValueError):
        return None
    row = session.get(OnlineProduct, pk)
    return row_dict(row) if row else None


def _find_row(session: Session, item_id: int) -> OnlineProduct | None:
    try:
        pk = int(item_id)
    except (TypeError, ValueError):
        return None
    return session.get(OnlineProduct, pk)


def find_by_ozon_product_id(
    session: Session, ozon_product_id: str, store_id: int | None = None
) -> OnlineProduct | None:
    if not ozon_product_id:
        return None
    stmt = select(OnlineProduct).where(OnlineProduct.ozon_product_id == str(ozon_product_id))
    if store_id is not None:
        try:
            stmt = stmt.where(OnlineProduct.store_id == int(store_id))
        except (TypeError, ValueError):
            return None
    return session.scalar(stmt)


def describe_ozon_error(exc: Any) -> str:
    """Ozon 异常 → 中文错误摘要（不含任何凭据信息）。"""
    status = getattr(exc, "status_code", None)
    if status == 401:
        return "Ozon 凭证无效或未授权（HTTP 401），请在店铺管理检查 Client ID 与 API Key"
    if status == 403:
        return "Ozon API Key 无该接口权限（HTTP 403），请确认角色包含 ProductAPI（可用 /v1/roles 核对）"
    if status == 429:
        return "Ozon 请求被限流（HTTP 429），请稍后重试"
    message = getattr(exc, "message", None) or str(exc)
    return f"Ozon 调用失败：{message}"


def apply_status_snapshot(
    session: Session,
    row: OnlineProduct,
    ozon_info: dict[str, Any],
    checked_at: str | None = None,
) -> dict[str, Any]:
    """写入一次成功状态快照（仅状态问题只读字段，不动价格/库存/本地编辑字段）。"""
    checked = checked_at or _now()
    payload = status_issues.build_status_payload(ozon_info, checked)
    row.status = payload["status"]
    row.ozon_status = payload["ozonStatus"]
    row.status_checked_at = payload["statusCheckedAt"]
    row.status_snapshot = payload["statusSnapshot"]
    row.issues_json = payload["issues"]
    row.issue_level = payload["issueLevel"]
    row.issue_count = payload["issueCount"]
    row.status_sync_error = ""
    session.flush()
    return row_dict(row)


def record_status_sync_failure(session: Session, row: OnlineProduct, message: str) -> dict[str, Any]:
    """记录状态同步失败：保留旧快照/旧问题；从未成功同步过的行标为 not_updated。"""
    row.status_sync_error = str(message or "状态同步失败")[:2000]
    if not row.status_checked_at:
        row.status = "not_updated"
    session.flush()
    return row_dict(row)


def apply_archive_snapshot(session: Session, row: OnlineProduct, checked_at: str | None = None) -> dict[str, Any]:
    """归档成功后写入 archived 快照（归档优先，旧问题保留）。"""
    checked = checked_at or _now()
    payload = status_issues.build_archived_payload(row.status_snapshot, checked)
    row.status = "archived"
    row.ozon_status = "archived"
    row.status_checked_at = payload["statusCheckedAt"]
    row.status_snapshot = payload["statusSnapshot"]
    row.status_sync_error = ""
    session.flush()
    return row_dict(row)


def _status_buckets(session: Session, filters: dict[str, Any] | None, keyword: str) -> tuple[dict[str, int], int]:
    """按当前筛选（不含 status/issueLevel 桶本身）分组计数。

    保留旧 6 桶键，新增 error/not_updated 主状态桶与 needs_fix（issueLevel=warning）、stale 计数；
    未知状态原样保留在桶里并计入 total；total 独立计数，避免 needs_fix/stale 重叠导致重复相加。
    """
    bucket_filters = {
        k: v
        for k, v in (filters or {}).items()
        if k not in ("status", "issueLevel") and v not in (None, "")
    }
    stmt = apply_filters(select(OnlineProduct.status, func.count()), bucket_filters, keyword)
    rows = session.execute(stmt.group_by(OnlineProduct.status)).all()
    stats = {key: 0 for key in STATUS_ORDER}
    for status, cnt in rows:
        key = str(status or "")
        stats[key] = stats.get(key, 0) + int(cnt or 0)
    total_stmt = apply_filters(select(func.count()).select_from(OnlineProduct), bucket_filters, keyword)
    total = int(session.scalar(total_stmt) or 0)

    needs_fix_stmt = apply_filters(
        select(func.count()).select_from(OnlineProduct), bucket_filters, keyword
    ).where(OnlineProduct.issue_level == "warning")
    stats["needs_fix"] = int(session.scalar(needs_fix_stmt) or 0)

    cutoff = (datetime.now() - timedelta(seconds=_status_ttl_seconds())).strftime("%Y-%m-%d %H:%M:%S")
    stale_stmt = apply_filters(
        select(func.count()).select_from(OnlineProduct), bucket_filters, keyword
    ).where(
        or_(
            OnlineProduct.status_checked_at.is_(None),
            OnlineProduct.status_checked_at == "",
            OnlineProduct.status_checked_at < cutoff,
        )
    )
    stats["stale"] = int(session.scalar(stale_stmt) or 0)
    return stats, total


def get_stats(session: Session) -> dict[str, Any]:
    stats, total = _status_buckets(session, {}, "")
    return {"stats": stats, "total": total}


def get_count_by_filter(
    session: Session,
    *,
    keyword: str = "",
    group: str = "",
    store: str = "",
    store_id: str = "",
    rating: str = "",
) -> dict[str, Any]:
    """状态页签计数：除 status 外的筛选全部生效（含 keyword），status 传了也不参与分桶。

    响应：{"stats": {...六桶...}, "total": 全量筛选后总数, "filteredTotal": 同 total,
    "appliedFilters": {...实际生效的筛选...}}。不传任何筛选时与 /stats 等价。
    """
    filters = {"group": group, "store": store, "storeId": store_id, "rating": rating}
    filters = {k: v for k, v in filters.items() if v not in (None, "")}
    stats, total = _status_buckets(session, filters, keyword)
    applied = dict(filters)
    if keyword:
        applied["keyword"] = keyword
    return {
        "stats": stats,
        "total": total,
        "filteredTotal": total,
        "staleCount": stats.get("stale", 0),
        "appliedFilters": applied,
    }


def get_overview(session: Session) -> dict[str, Any]:
    """轻量概览：口径按方案 v2 M8——

    * onsale：status == 'onsale' 的行数；
    * lowScore：官方 content_score < 60 且 content_groups 非空（有官方评级缓存才算）；
    * pendingOptimize：当前有进行中批量任务组涉及的未完成商品数（pending/running 的
      item 数，跨组去重到商品 id）；优化表不存在时为 0；
    * addedThisMonth：created_at 落在本月的行数。
    """
    from datetime import datetime as _dt

    onsale = int(session.scalar(
        select(func.count()).select_from(OnlineProduct).where(OnlineProduct.status == "onsale")
    ) or 0)
    # lowScore 在 Python 侧判定“官方评级缓存真实存在”：content_groups 是含 groups
    # 的 dict  payload（真实同步形态）或非空 list；空 {} / [] / None 都是未评级缓存占位。
    low_score_rows = session.execute(
        select(OnlineProduct.content_groups).where(
            OnlineProduct.content_score.is_not(None),
            OnlineProduct.content_score < LOW_SCORE_THRESHOLD,
        )
    ).scalars().all()
    low = sum(1 for groups in low_score_rows if _has_official_groups(groups))
    now = _dt.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    added = int(session.scalar(
        select(func.count()).select_from(OnlineProduct).where(OnlineProduct.created_at >= month_start)
    ) or 0)

    pending = 0
    try:
        from ...modules.content_optimizer.models import (
            ContentOptimizeGroup as _Group,
            ContentOptimizeItem as _Item,
        )

        pending = int(session.scalar(select(func.count(func.distinct(_Item.product_id))).join(
            _Group, _Group.id == _Item.group_id
        ).where(
            _Item.status.in_(("pending", "running")),
            _Group.status.in_(("pending", "running", "cancelling")),
        )) or 0)
    except Exception:  # 优化表未迁移时概览仍可用
        pending = 0
    return {
        "onsale": onsale,
        "lowScore": low,
        "lowScoreThreshold": LOW_SCORE_THRESHOLD,
        "pendingOptimize": pending,
        "addedThisMonth": added,
    }


def count(session: Session) -> int:
    return int(session.scalar(select(func.count()).select_from(OnlineProduct)) or 0)


# ===== 写入 =====


def upsert(session: Session, data: dict[str, Any]) -> dict[str, Any]:
    """按 ozon_product_id 去重插入/更新；已存在时仅合并提供的非 None 字段。

    带 ``store_id``/``storeId`` 时优先限定同店行，避免同一 Ozon 商品 ID
    因历史脏数据/跨店误操作覆盖到其它店铺；无店铺归属的旧行仍可被接管。
    """
    ozon_pid = str(data.get("ozon_product_id") or "").strip()
    if not ozon_pid:
        ozon_pid = str(data.get("ozon_offer_id") or "").strip()

    store_hint = data.get("store_id", data.get("storeId"))
    row = None
    if ozon_pid:
        if store_hint not in (None, ""):
            try:
                store_pk = int(store_hint)
            except (TypeError, ValueError):
                store_pk = None
            if store_pk is not None:
                row = find_by_ozon_product_id(session, ozon_pid, store_id=store_pk)
                if row is None:
                    # 仅当同 ID 旧行未绑定店铺时才接管，绝不改写其它店铺的行。
                    row = session.scalar(
                        select(OnlineProduct).where(
                            OnlineProduct.ozon_product_id == ozon_pid,
                            OnlineProduct.store_id.is_(None),
                        )
                    )
        if row is None and store_hint in (None, ""):
            row = find_by_ozon_product_id(session, ozon_pid)
    if row:
        obj = row
        for key, value in data.items():
            if value is None:
                continue
            setattr(obj, _FRONTEND_TO_DB.get(key, key), value)
        obj.updated_at = datetime.now()
        session.flush()
        return row_dict(obj)

    obj = OnlineProduct()
    for key, value in data.items():
        if value is None:
            continue
        setattr(obj, _FRONTEND_TO_DB.get(key, key), value)
    session.add(obj)
    session.flush()
    return row_dict(obj)


def apply_official_rating(
    session: Session,
    *,
    store_id: Any,
    ozon_product_id: Any,
    offer_id: Any,
    sku: Any = None,
    rating_payload: dict[str, Any],
) -> int:
    """按 store_id + ozon_product_id + offer_id 精确更新在线商品官方分缓存。

    查不到或不唯一时不猜测、不串店：只返回 0，由调用方保留优化记录落定结果。
    返回实际更新的在线商品行数（0 或 1）。
    """
    product_id = str(ozon_product_id or "").strip()
    offer = str(offer_id or "").strip()
    try:
        store_pk = int(store_id)
    except (TypeError, ValueError):
        return 0
    if not product_id:
        return 0
    rows = list(session.scalars(
        select(OnlineProduct).where(
            OnlineProduct.store_id == store_pk,
            OnlineProduct.ozon_product_id == product_id,
            OnlineProduct.ozon_offer_id == offer,
        )
    ).all())
    if len(rows) != 1:
        if len(rows) > 1:
            print(f"[内容评分同步] 在线商品身份不唯一，跳过缓存更新: store={store_pk} product={product_id} offer={offer}")
        return 0
    row = rows[0]
    payload = dict(rating_payload or {})
    rating_raw = payload.get("rating")
    try:
        rating_value = float(rating_raw)
    except (TypeError, ValueError):
        return 0
    payload["rating"] = round(rating_value, 1)
    payload["syncedAt"] = payload.get("syncedAt") or _now()
    if sku is not None and payload.get("sku") in (None, ""):
        payload["sku"] = sku
    row.content_score = float(payload["rating"])
    row.content_groups = payload
    row.last_synced_at = payload["syncedAt"]
    row.updated_at = datetime.now()
    session.flush()
    try:
        from ..content_optimizer.scoring import service as scoring_service
        scoring_service.invalidate_item_cache(row.id)
    except Exception:  # noqa: BLE001 - cache invalidation is best-effort
        pass
    return 1


def update_local(session: Session, item_id: int, update_data: dict[str, Any]) -> dict[str, Any] | None:
    """更新本地字段（仅 EDITABLE_FIELDS 白名单），不推 Ozon。"""
    row = _find_row(session, item_id)
    if not row:
        return None
    for key, value in update_data.items():
        if key not in EDITABLE_FIELDS:
            continue
        setattr(row, _FRONTEND_TO_DB.get(key, key), value)
    row.updated_at = datetime.now()
    session.flush()
    return row_dict(row)


def batch_update(session: Session, ids: list[int], updates: dict[str, Any]) -> int:
    filtered = {k: v for k, v in updates.items() if k in BATCH_EDITABLE_FIELDS}
    if not ids or not filtered:
        return 0
    affected = 0
    for row in session.scalars(
        select(OnlineProduct).where(OnlineProduct.id.in_([int(i) for i in ids]))
    ):
        for key, value in filtered.items():
            setattr(row, _FRONTEND_TO_DB.get(key, key), value)
        row.updated_at = datetime.now()
        affected += 1
    session.flush()
    return affected


def delete_one(session: Session, item_id: int) -> bool:
    row = _find_row(session, item_id)
    if not row:
        return False
    session.delete(row)
    session.flush()
    return True


def batch_delete(session: Session, ids: list[int]) -> int:
    if not ids:
        return 0
    result = session.execute(
        delete(OnlineProduct).where(OnlineProduct.id.in_([int(i) for i in ids]))
    )
    return result.rowcount or 0


def cleanup_orphans(
    session: Session, valid_ozon_ids: list[str], store_id: int | None = None
) -> int:
    """删除已不在 Ozon 店铺中的本地残留（仅限同一店铺范围）。

    Ozon `/v3/product/list` 的 visibility=ALL 不返回归档商品，因此本地归档行
    永不参与孤儿清理，避免被误删。
    """
    if not valid_ozon_ids:
        if store_id:
            result = session.execute(
                delete(OnlineProduct).where(
                    OnlineProduct.store_id == store_id,
                    OnlineProduct.status != "archived",
                )
            )
            return result.rowcount or 0
        return 0

    stmt = delete(OnlineProduct).where(
        OnlineProduct.ozon_product_id != "",
        OnlineProduct.status != "archived",
        ~OnlineProduct.ozon_product_id.in_([str(x) for x in valid_ozon_ids]),
    )
    if store_id:
        stmt = stmt.where(OnlineProduct.store_id == store_id)
    result = session.execute(stmt)
    return result.rowcount or 0


# ===== 店铺信息（store 模块读依赖） =====


def get_store_info(session: Session, store_id: Any = None) -> tuple[str | None, str | None, str, int | None]:
    """返回 (client_id, api_key, store_name, store_pk)。"""
    store = None
    if store_id:
        try:
            store = store_service.find_by_id(session, int(store_id))
        except (TypeError, ValueError):
            store = None
        if not store:
            store = store_service.find_by_store_id(session, str(store_id))
    else:
        # 绑定即生效：优先 active 店铺；没有 active 时回退到任何带 api_key 的店铺，
        # 不因 auth_status 停留在 pending 而把已配置凭证的店铺当成"未配置"。
        stores = store_service.find_all(session, auth_status="active")
        if stores:
            store = stores[0]
        else:
            candidates = store_service.find_all(session)
            store = next(
                (s for s in candidates if s.api_key), None
            )
    if not store:
        return None, None, "", None
    client_id = store.client_id or store.store_id
    api_key = _decrypt(store.api_key)
    if not client_id or not api_key:
        return None, None, "", store.id
    return str(client_id), api_key, store.alias or store.store_id or "", store.id


def _decrypt(value: str | None) -> str | None:
    from ...shared.security import decrypt_secret

    return decrypt_secret(value)


# ===== 内容评级 / 价格明细规范化（BCS 式弹窗数据源） =====

CONTENT_GROUP_LABELS = {
    "media": "图片和视频",
    "text": "描述和富文本描述",
    "other_attributes": "其他属性",
}
CONTENT_GROUP_ORDER = ("media", "text", "other_attributes")


def _num(value: Any) -> float | None:
    try:
        if value in (None, "", "null"):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_content_groups(raw_groups: Any) -> list[dict[str, Any]]:
    """Ozon rating-by-sku 的 groups → 前端可渲染的三模块结构。"""
    if not isinstance(raw_groups, list):
        return []
    groups: list[dict[str, Any]] = []
    for raw in raw_groups:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or "")
        weight = _num(raw.get("weight")) or 0.0
        rating = _num(raw.get("rating")) or 0.0
        conditions = []
        for cond in raw.get("conditions") or []:
            if not isinstance(cond, dict):
                continue
            conditions.append(
                {
                    "key": cond.get("key") or "",
                    "description": cond.get("description") or "",
                    "fulfilled": bool(cond.get("fulfilled")),
                    "cost": _num(cond.get("cost")) or 0.0,
                }
            )
        improve = []
        # 兼容 Ozon 原始 improve_attributes 与本地 content_rating_payload 归一后的 improveAttributes
        raw_improve = raw.get("improve_attributes")
        if raw_improve is None:
            raw_improve = raw.get("improveAttributes")
        for attr in raw_improve or []:
            if not isinstance(attr, dict):
                continue
            improve.append(
                {
                    "id": attr.get("id"),
                    "name": attr.get("name") or "",
                }
            )
        groups.append(
            {
                "key": key,
                "name": CONTENT_GROUP_LABELS.get(key) or raw.get("name") or key,
                "rawName": raw.get("name") or "",
                "weight": weight,
                "rating": rating,
                "score": round(rating * weight / 100, 2),
                "conditions": conditions,
                "improveAttributes": improve,
                "improveAtLeast": raw.get("improve_at_least"),
            }
        )

    def _order(group: dict[str, Any]) -> int:
        key = group["key"]
        return CONTENT_GROUP_ORDER.index(key) if key in CONTENT_GROUP_ORDER else 99

    groups.sort(key=_order)
    return groups


def content_rating_payload(sku: Any, rating: Any, raw_groups: Any, synced_at: str = "") -> dict[str, Any]:
    groups = normalize_content_groups(raw_groups)
    total = _num(rating)
    if total is None and groups:
        total = round(sum(float(g["score"]) for g in groups), 2)
    return {
        "sku": sku,
        "rating": total or 0.0,
        "groups": groups,
        "syncedAt": synced_at or _now(),
    }


_PRICE_INDEX_LABELS = {
    "RED": "不利",
    "YELLOW": "一般",
    "GREEN": "有利",
    "SUPER": "超有利",
    "WITHOUT_INDEX": "暂无指数",
}


def normalize_price_index(value: Any) -> str:
    """Ozon 价格指数枚举归一：兼容 COLOR_INDEX_ 前缀与 SUPER，空/WITHOUT_INDEX 原样归一。"""
    raw = str(value or "").strip().upper()
    if raw.startswith("COLOR_INDEX_"):
        raw = raw[len("COLOR_INDEX_"):]
    if raw in ("", "NONE", "NO_INDEX"):
        return "WITHOUT_INDEX" if raw in ("NONE", "NO_INDEX") else ""
    return raw


def price_index_label(value: Any) -> str:
    return _PRICE_INDEX_LABELS.get(normalize_price_index(value), "")


def price_detail_payload(item: dict[str, Any], sale_schema: str = "") -> dict[str, Any]:
    """v5/product/info/prices 的 item → 卖家后台式价格明细。

    口径说明：
    - ``promoPrice`` 来自 ``marketing_seller_price``，是卖家活动后的**上限价**，
      不是最终结算价；保留旧字段名以兼容历史前端/缓存。
    - ``autoActionEnabled`` 来自 ``auto_action_enabled``（自动应用活动），
      **不等于**已参与 Ozon 促销活动；是否参与以 ``marketingActions`` 非空
      或活动接口解析结果为准。
    - ``priceIndexColor`` 保留 Ozon 原值；另给 ``priceIndexKey``/``priceIndexLabel``
      兼容 COLOR_INDEX_ 前缀与 SUPER。
    """
    price = item.get("price") or {}
    commissions = item.get("commissions") or {}
    marketing = item.get("marketing_actions") or {}
    if not isinstance(marketing, dict):
        marketing = {}
    indexes = item.get("price_indexes") or {}
    if not isinstance(indexes, dict):
        indexes = {}

    sale_price = _num(price.get("price")) or 0.0
    schema_key = (sale_schema or "").strip().lower()
    percent = _num(commissions.get(f"sales_percent_{schema_key}")) if schema_key else None
    if percent is None:
        for key in ("fbo", "fbs", "rfbs", "fbp"):
            candidate = _num(commissions.get(f"sales_percent_{key}"))
            if candidate is not None:
                schema_key = key
                percent = candidate
                break
    percent = percent or 0.0

    external = indexes.get("external_index_data") or {}
    ozon_index = indexes.get("ozon_index_data") or {}
    competitor_price = _num(external.get("min_price")) or 0.0
    valid_until = None
    if price.get("auto_action_enabled") or marketing.get("actions"):
        valid_until = marketing.get("current_period_to")

    marketing_actions: list[dict[str, Any]] = []
    raw_actions = marketing.get("actions")
    if isinstance(raw_actions, list):
        for action in raw_actions:
            if not isinstance(action, dict):
                continue
            marketing_actions.append(
                {
                    "title": str(action.get("title") or ""),
                    "value": action.get("value"),
                    "dateFrom": action.get("date_from") or "",
                    "dateTo": action.get("date_to") or "",
                }
            )

    raw_color = indexes.get("color_index") or ""
    normalized_color = normalize_price_index(raw_color)

    return {
        "offerId": item.get("offer_id") or "",
        "productId": item.get("product_id"),
        "currency": price.get("currency_code") or "",
        "salePrice": sale_price,
        "oldPrice": _num(price.get("old_price")) or 0.0,
        "promoPrice": _num(price.get("marketing_seller_price")) or 0.0,
        "minPrice": _num(price.get("min_price")) or 0.0,
        "minPriceValidUntil": valid_until,
        "marketingPeriodFrom": marketing.get("current_period_from") or None,
        "marketingPeriodTo": marketing.get("current_period_to") or None,
        "marketingActions": marketing_actions,
        "ozonActionsExist": bool(marketing.get("ozon_actions_exist")),
        "autoAddToOzonActionsListEnabled": bool(price.get("auto_add_to_ozon_actions_list_enabled")),
        "commissionPercent": percent,
        "commissionAmount": round(sale_price * percent / 100, 2),
        "saleSchema": schema_key.upper() if schema_key else "",
        "competitorPrice": competitor_price or None,
        "priceIndexColor": raw_color,
        "priceIndexKey": normalized_color,
        "priceIndexLabel": _PRICE_INDEX_LABELS.get(normalized_color, ""),
        "ozonIndexPrice": _num(ozon_index.get("min_price")),
        "ozonIndexCurrency": ozon_index.get("min_price_currency") or "",
        "autoActionEnabled": bool(price.get("auto_action_enabled")),
        "syncedAt": _now(),
    }


# ===== Ozon 同步辅助（仓库/分仓/价格明细/单店同步） =====


def warehouse_rows(raw: Any) -> list[dict[str, Any]]:
    """Ozon /v2/warehouse/list 兼容顶层 warehouses 与 result.warehouses 两种包裹。"""
    rows: Any = []
    if isinstance(raw, dict):
        rows = raw.get("warehouses")
        if not rows and isinstance(raw.get("result"), dict):
            rows = raw["result"].get("warehouses")
    elif isinstance(raw, list):
        rows = raw
    return [w for w in (rows or []) if isinstance(w, dict) and w.get("warehouse_id")]


def warehouse_name(wh: dict[str, Any]) -> str:
    for key in ("name", "warehouse_name", "warehouseName"):
        value = wh.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def warehouse_lookup(warehouses: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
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


def warehouse_mode(wh: dict[str, Any]) -> str:
    raw = wh.get("warehouse_type") or ""
    if raw:
        return _normalize_mode(raw)
    if wh.get("is_rfbs"):
        return "rFBS"
    if wh.get("is_fbp"):
        return "fbp"
    return ""


def stocks_by_type(session: Session, client_id: str, api_key: str, infos: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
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
        warehouses = warehouse_rows(ozon_client.list_warehouses(client_id=client_id, api_key=api_key))
    except Exception:
        warehouses = []
    lookup = warehouse_lookup(warehouses)
    by_type_key: dict[str, list[dict[str, Any]]] = {}
    for w in warehouses:
        by_type_key.setdefault(warehouse_mode(w), []).append(w)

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
        return _normalize_mode(raw_t)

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
            name = warehouse_name(wh) if wh else ""
            if not name:
                name = wid or k
            out.append({
                "warehouseId": wid,
                "name": name,
                "mode": k,
                "stock": pres,
            })
        seen_modes = {r["mode"] for r in out}
        for w in warehouses:
            m = warehouse_mode(w)
            if m and m not in seen_modes:
                out.append({
                    "warehouseId": str(w.get("warehouse_id") or ""),
                    "name": warehouse_name(w) or str(w.get("warehouse_id") or ""),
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


def sync_price_details(session: Session, client_id: str, api_key: str, infos: list[dict[str, Any]]) -> None:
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
            payload = price_detail_payload(row, "")
            upsert(session, {"ozon_product_id": str(info.get("id") or ""), "price_detail": payload})
        except Exception:
            continue


def sync_store_products(
    session: Session,
    *,
    client_id: str,
    api_key: str,
    store_name: str,
    store_pk: int | None,
    status_filter: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """同步单个店铺商品（store_pk 作用域，供单店同步与全店循环复用）。

    返回聚合计数；拉取列表失败向上抛出（由调用方逐店隔离），
    批次详情/单项 upsert 失败按现有语义计入 failed 不中断。
    """
    all_items = ozon_client.list_all_products(
        client_id=client_id, api_key=api_key, status_filter=status_filter
    )
    if limit:
        all_items = all_items[:limit]
    total = len(all_items)

    if total == 0:
        orphan_deleted = 0
        if not status_filter:
            orphan_deleted = cleanup_orphans(session, [], store_id=store_pk)
        return {
            "total": 0,
            "synced": 0,
            "inserted": 0,
            "updated": 0,
            "failed": 0,
            "orphanDeleted": orphan_deleted,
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

        sync_price_details(session, client_id, api_key, info_list)
        stocks_by_pid = stocks_by_type(session, client_id, api_key, info_list)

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
                local_data = from_ozon_info(
                    ozon_info, store_name=store_name, store_id=store_pk, session=session
                )
                existing = find_by_ozon_product_id(session, local_data.get("ozon_product_id", ""))
                upsert(session, local_data)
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
    if not status_filter:
        try:
            orphan_deleted = cleanup_orphans(session, valid_ozon_ids, store_id=store_pk)
        except Exception as exc:
            print(f"[在线商品同步] 清理残留商品失败（非致命）: {exc}")

    return {
        "total": total,
        "synced": synced,
        "inserted": inserted,
        "updated": updated,
        "failed": failed,
        "orphanDeleted": orphan_deleted,
    }


def promotion_summary_from_price_detail(detail: Any) -> dict[str, Any]:
    """从 priceDetail 缓存派生列表促销摘要（仅 marketingActions 非空才算已参与活动）。"""
    if not isinstance(detail, dict):
        return {"hasPromotion": False, "promotionCount": 0, "promotionTitles": []}
    actions = detail.get("marketingActions")
    titles: list[str] = []
    count = 0
    if isinstance(actions, list):
        for action in actions:
            if not isinstance(action, dict):
                continue
            count += 1
            title = str(action.get("title") or "").strip()
            if title:
                titles.append(title)
    return {
        "hasPromotion": count > 0,
        "promotionCount": count,
        "promotionTitles": titles,
    }
