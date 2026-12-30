"""商品池（catalog）数据服务：
- Product ORM <-> 旧前端 JSON 字段映射；
- 采集入库的去重、非破坏式合并、类目匹配；
- 收藏与选品规则。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..category import matcher as category_matcher
from ..category import service as category_service
from ..category import textnorm as category_textnorm
from . import attribute_status as attribute_status_module
from ...shared.platform_sku import restore_offer_provenance
from . import normalize
from . import tags as tag_rules
from .models import (
    CatalogCategorySyncJob,
    CatalogCategorySyncJobItem,
    Product,
    ProductFavorite,
    SelectionRule,
)

DB_TO_FRONTEND = {
    "old_price": "oldPrice", "price_range": "priceRange", "currency_code": "currencyCode",
    "original_url": "originalUrl", "product_id": "productId", "category_id": "categoryId",
    "publish_status": "publishStatus", "publish_task_id": "publishTaskId", "ozon_product_id": "ozonProductId",
    "ai_description": "aiDescription", "source_id": "sourceId", "source_name": "sourceName",
    "source_link": "sourceLink", "source_price": "sourcePrice", "description_category_id": "descriptionCategoryId",
    "type_id": "typeId", "category_match": "categoryMatch", "store_id": "storeId",
    "claimed_at": "claimedAt", "weight_value": "weightValue", "weight_unit": "weightUnit",
    "vat_rate": "vatRate", "merge_code": "mergeCode", "package_mode": "packageMode",
    "points_for_reviews": "pointsForReviews", "content_type": "contentType", "rich_content": "richContent",
    "content_evidence": "contentEvidence", "scanner_version": "scannerVersion",
    "variant_detail_coverage": "variantDetailCoverage", "cover_video_url": "coverVideoUrl",
    "detail_images": "detailImages", "video_list": "videoList", "sku_list": "skuList",
    "sku_attrs": "skuAttrs", "source_links": "sourceLinks", "created_at": "createdAt", "updated_at": "updatedAt",
    "grp": "group", "cleaned": "_cleaned",
}
FRONTEND_TO_DB = {value: key for key, value in DB_TO_FRONTEND.items()}

JSON_FIELDS = {
    "seller", "category_match", "dimensions", "content_evidence", "variant_detail_coverage",
    "images", "detail_images", "videos", "video_list", "sku_list", "variants", "skus",
    "attributes", "sku_attrs", "source_links", "barcodes", "extra",
}
KNOWN_COLUMNS = {column.name for column in Product.__table__.columns}

PRODUCT_DEFAULTS: dict[str, Any] = {
    "status": "unpublished", "publishStatus": None, "publishTaskId": None, "ozonProductId": None,
    "aiDescription": None, "title": "", "price": 0, "priceRange": "", "originalUrl": "",
    "platform": "ozon", "productId": "", "description": "", "category": "", "categoryId": "",
    "brand": "", "images": [], "detailImages": [], "skuList": [], "variants": [], "skus": [],
    "attributes": [], "seller": None, "weight": "", "group": "未分组", "store": "", "storeId": None,
    "assignee": "", "sourcePrice": None, "sourceId": "", "sourceLink": "", "sourceName": "",
    "domesticFreight": None, "internationalFreight": None,
    "note": "", "claimedAt": None, "skuAttrs": [], "descriptionCategoryId": None, "typeId": None,
    "categoryMatch": None, "weightValue": None, "weightUnit": "g", "dimensions": {}, "vatRate": "",
    "offerId": "", "barcodes": [], "videos": [], "videoList": [], "coverVideoUrl": "", "sourceLinks": [],
}

ALLOWED_UPDATE_FIELDS = {
    "title", "price", "priceRange", "oldPrice", "description", "brand", "barcode", "currencyCode", "currency", "vatRate", "mergeCode", "offerId", "model_id", "modelId", "publishMode", "publish_mode", "status", "publishStatus", "publishTaskId", "ozonProductId", "aiDescription", "originalUrl", "platform", "productId", "sourceId", "sourceName", "sourceLink", "sourcePrice", "domesticFreight", "internationalFreight", "seller", "sourceLinks", "category", "categoryPath", "categoryName", "categoryId", "sourceCategoryId", "descriptionCategoryId", "typeId", "categoryMatch", "images", "detailImages", "videos", "coverVideoUrl", "videoList", "skuList", "skuAttrs", "skus", "variants", "attributes", "characteristics", "barcodes", "weight", "weightValue", "weightUnit", "dimensions", "width", "height", "length", "packageMode", "pointsForReviews", "group", "store", "storeId", "assignee", "note", "claimedAt", "richContent", "contentType", "contentEvidence", "scannerVersion", "variantDetailCoverage", "tags", "hashtags", "tagList", "entrySource", "_cleaned",
}
BATCH_FIELDS = {"status", "group", "store", "storeId", "assignee", "note"}


def _now() -> datetime:
    return datetime.now()


def _product_to_dict(row: Product) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for column in Product.__table__.columns:
        key = column.name
        value = getattr(row, key)
        data[DB_TO_FRONTEND.get(key, key)] = value
    data.update(row.extra or {})
    return data


def _set_product_fields(row: Product, data: dict[str, Any], *, include_unknown: bool = True) -> None:
    extras = dict(row.extra or {})
    for front_key, value in data.items():
        db_key = FRONTEND_TO_DB.get(front_key, front_key)
        if db_key in KNOWN_COLUMNS and db_key not in {"id", "created_at", "updated_at", "extra"}:
            setattr(row, db_key, value)
        elif include_unknown and front_key not in {"id", "createdAt", "updatedAt"}:
            extras[front_key] = value
    row.extra = extras


def _new_id() -> str:
    return f"id_{uuid.uuid4().hex[:10]}"


def create_product(session: Session, data: dict[str, Any]) -> dict[str, Any]:
    payload = {**PRODUCT_DEFAULTS, **data}
    product_id = str(payload.pop("id", "") or _new_id())
    row = Product(id=product_id)
    _set_product_fields(row, payload)
    session.add(row)
    session.flush()
    return _product_to_dict(row)


def find_by_id(session: Session, product_id: str, *, for_update=False) -> dict[str, Any] | None:
    # Publishing locks the product before taking the store's offer lock.
    row = session.get(Product, str(product_id), with_for_update=for_update, populate_existing=for_update)
    return _product_to_dict(row) if row else None


def _row_by_id(session: Session, product_id: str) -> Product | None:
    return session.get(Product, str(product_id))


def find_by_original_url(session: Session, url: str) -> dict[str, Any] | None:
    if not url:
        return None
    base = url.split("?")[0].split("#")[0].rstrip("/")
    rows = session.scalars(select(Product).where(Product.original_url != "")).all()
    for row in rows:
        saved = row.original_url or ""
        if saved == url or saved.split("?")[0].split("#")[0].rstrip("/") == base:
            return _product_to_dict(row)
    return None


def find_by_sku(session: Session, sku: str) -> dict[str, Any] | None:
    if not sku:
        return None
    rows = session.scalars(select(Product).where((Product.sku == sku) | (Product.product_id == sku))).all()
    if rows:
        return _product_to_dict(rows[0])
    # JSON SKU rows are not safely portable between PG/SQLite for containment queries; bounded scan keeps semantics.
    for row in session.scalars(select(Product)).all():
        for entry in row.sku_list or []:
            if isinstance(entry, dict) and (entry.get("sku") == sku or entry.get("skuId") == sku):
                return _product_to_dict(row)
    return None


def _product_list_stmt(status: str, group: str, keyword: str):
    stmt = select(Product)
    if status:
        stmt = stmt.where(Product.status == status)
    if group:
        stmt = stmt.where(Product.grp == group)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(
            (Product.title.ilike(like)) | (Product.source_id.ilike(like)) | (Product.source_name.ilike(like)) |
            (Product.assignee.ilike(like)) | (Product.category.ilike(like)) | (Product.note.ilike(like))
        )
    return stmt


def attach_attribute_status(
    session: Session,
    product: dict[str, Any],
    evaluator: attribute_status_module.AttributeStatusEvaluator | None = None,
) -> dict[str, Any]:
    """给商品字典附加只读派生的 attributeStatus/Label/Reasons（不写库）。"""
    evaluator = evaluator or attribute_status_module.AttributeStatusEvaluator(session)
    return attribute_status_module.attach_attribute_status(product, evaluator)


def _attach_selection_freight(session: Session, items: list[dict[str, Any]]) -> None:
    """只读补齐采集箱商品的国内/国际运费（CNY）。

    历史智选导入商品只落了货源价，未把智选资产上的运费快照写入 extra；
    读取时按竞品 SKU 经 selection 服务端口批量补齐（仅补缺失值，已有快照优先）。
    读取失败（如模块未启用/表不存在）不影响列表与详情返回。
    """
    pending = [
        item for item in items
        if item.get("domesticFreight") in (None, "") or item.get("internationalFreight") in (None, "")
    ]
    skus = [str(item.get("sku") or "").strip() for item in pending]
    if not any(skus):
        return
    try:
        from ..selection import service as selection_service
        freight_by_sku = selection_service.catalog_freight_by_skus(session, skus)
    except Exception:  # noqa: BLE001 - 运费补全属于非关键只读增强
        return
    for item in items:
        snapshot = freight_by_sku.get(str(item.get("sku") or "").strip())
        if not snapshot:
            continue
        if item.get("domesticFreight") in (None, "") and snapshot.get("domesticFreight") is not None:
            item["domesticFreight"] = snapshot["domesticFreight"]
        if item.get("internationalFreight") in (None, "") and snapshot.get("internationalFreight") is not None:
            item["internationalFreight"] = snapshot["internationalFreight"]


_DISPLAY_STATE_LABELS = {
    "matched": "已匹配",
    "manual": "手动选择",
    "needs_review": "待确认",
    "pending": "待匹配",
    "syncing": "同步中",
    "failed": "匹配失败",
}


def _syncing_product_ids(session: Session) -> set[str]:
    """当前活动类目同步任务里 pending/running 的商品集合。"""
    try:
        active = session.scalar(
            select(CatalogCategorySyncJob)
            .where(CatalogCategorySyncJob.status.in_(("pending", "running")))
            .order_by(CatalogCategorySyncJob.created_at.desc())
            .limit(1)
        )
        if not active:
            return set()
        return {
            str(pid)
            for pid in session.scalars(
                select(CatalogCategorySyncJobItem.product_id).where(
                    CatalogCategorySyncJobItem.job_id == active.id,
                    CatalogCategorySyncJobItem.status.in_(("pending", "running")),
                )
            ).all()
            if pid
        }
    except Exception:  # noqa: BLE001 - 旧库未迁移时展示照常
        return set()


def category_display_fields(
    session: Session, product: dict[str, Any], syncing_ids: set[str] | None = None
) -> dict[str, Any]:
    """P0-4 统一中文显示字段（只读派生，不修改旧字段）。

    优先级：
    ① 有效 (description_category_id, type_id) + 有效中文标签 → 中文路径；
    ② 有效 ID 对 → category_label.resolve 中文路径；
    ③ 来源类目含中文 → 原中文来源路径；
    ④ 其余不展示俄文/品牌，返回「待匹配/未分类」并附原因/原始证据提示。
    """
    match = product.get("categoryMatch") if isinstance(product.get("categoryMatch"), dict) else {}
    manual_locked = bool(match.get("manualLocked")) or str(match.get("matchedBy") or "").strip().lower() in (
        "manual", "manual_selection"
    )
    pid = str(product.get("id") or "")
    desc_id = product.get("descriptionCategoryId")
    type_id = product.get("typeId")
    validation = None
    if desc_id not in (None, "") and type_id not in (None, ""):
        try:
            validation = category_service.validate_category_pair(session, desc_id, type_id)
        except Exception:  # noqa: BLE001
            validation = None

    display = ""
    source = "fallback"
    state = ""
    if validation and validation.get("valid"):
        label = str(validation.get("label") or "").strip()
        if not label or not category_textnorm.has_cjk(label):
            try:
                from ..online_products import category_label

                resolved = category_label.resolve(session, desc_id, type_id)
                if resolved and category_textnorm.has_cjk(resolved):
                    label = resolved
            except Exception:  # noqa: BLE001
                pass
        if label:
            display = label
            source = "category_label"
            if manual_locked:
                state = "manual"
            elif match.get("matched") is False or match.get("needsReview"):
                state = "needs_review"
            else:
                state = "matched"

    if not display:
        zh_source = category_textnorm.chinese_source_display(
            product.get("categoryPath"),
            product.get("categoryTrusted"),
            product.get("assetCategory"),
            product.get("category"),
            product.get("categorySourceRaw"),
        )
        sync_state = str(match.get("syncState") or "")
        error_code = str(match.get("errorCode") or "")
        candidates = match.get("candidates") if isinstance(match.get("candidates"), list) else []
        explicit_failure_codes = {
            "rate_limited", "network", "timeout", "not_configured", "no_candidate",
            "invalid_candidate", "parse_error", "ai_error", "internal_error",
            "ai_budget_exceeded",
        }
        if pid and syncing_ids is not None and pid in syncing_ids:
            state = "syncing"
        elif sync_state == "running":
            state = "syncing"
        elif manual_locked:
            state = "manual"
        elif bool(match.get("needsReview")) or sync_state == "needs_review" or error_code == "low_confidence":
            state = "needs_review"
        elif sync_state == "failed" or error_code in explicit_failure_codes:
            state = "failed"
        elif match.get("matched") is True and (not validation or not validation.get("valid")):
            # 声称匹配但 ID 对无效 → 视为匹配失败，等待重新匹配
            state = "failed"
        elif candidates and match.get("matched") is False and error_code in ("ambiguous", "low_confidence"):
            state = "needs_review"
        else:
            state = "pending"
        if zh_source:
            display = zh_source
            source = "source_zh"
        else:
            display = "未分类" if state == "manual" else "待匹配"
        # 状态字段优先保留参数 syncing 的覆盖（页面进入后自动入队时）
        if pid and syncing_ids and pid in syncing_ids and not manual_locked:
            state = "syncing"

    hint_parts: list[str] = []
    reason = str(match.get("reason") or match.get("lastError") or "").strip()
    if reason:
        hint_parts.append(reason)
    elif state == "syncing":
        hint_parts.append("类目同步中，完成后自动刷新")
    elif state == "pending":
        hint_parts.append("等待类目自动同步")
    elif state == "locked":
        hint_parts.append("手动商品不自动匹配")
    raw_evidence = str(
        product.get("categorySourceRaw")
        or product.get("categoryPathRaw")
        or match.get("sourceCategory")
        or ""
    ).strip()
    if raw_evidence and raw_evidence not in display:
        hint_parts.append(f"原始类目: {raw_evidence[:180]}")
    if state in ("failed", "needs_review") and match.get("errorCode"):
        hint_parts.append(f"原因码: {match.get('errorCode')}")
    return {
        "categoryDisplay": display,
        "categoryDisplayState": state,
        "categoryDisplayStateLabel": _DISPLAY_STATE_LABELS.get(state, "待匹配"),
        "categoryDisplayHint": "；".join(hint_parts),
        "categoryDisplaySource": source,
    }


def attach_category_display(
    session: Session, product: dict[str, Any], syncing_ids: set[str] | None = None
) -> dict[str, Any]:
    try:
        if syncing_ids is None:
            syncing_ids = _syncing_product_ids(session)
        product.update(category_display_fields(session, product, syncing_ids))
    except Exception as exc:  # noqa: BLE001 - 展示派生失败不阻断读取
        print(f"[类目展示] 计算失败: {exc}")
        product.setdefault("categoryDisplay", "待匹配")
        product.setdefault("categoryDisplayState", "pending")
        product.setdefault("categoryDisplayStateLabel", "待匹配")
        product.setdefault("categoryDisplayHint", "")
        product.setdefault("categoryDisplaySource", "fallback")
    return product


def _enqueue_category_sync(session: Session, product_ids: list[str], trigger: str = "import") -> None:
    """导入/合并后幂等入队（失败不影响导入主流程）。"""
    ids = [str(pid) for pid in product_ids if str(pid or "").strip()]
    if not ids:
        return
    try:
        from . import category_sync_jobs

        category_sync_jobs.enqueue_products_in_session(session, ids, trigger=trigger)
    except Exception as exc:  # noqa: BLE001
        print(f"[类目同步] 入队失败（非致命）: {exc}")


def get_product_detail(session: Session, product_id: str) -> dict[str, Any] | None:
    product = find_by_id(session, product_id)
    if not product:
        return None
    _attach_selection_freight(session, [product])
    attach_category_display(session, product)
    evaluator = attribute_status_module.AttributeStatusEvaluator(session)
    try:
        return attribute_status_module.attach_attribute_status(product, evaluator)
    except Exception:  # noqa: BLE001 - 评估异常不应阻断详情读取
        return _attribute_status_fallback(product, evaluator)


def _attribute_status_fallback(
    product: dict[str, Any], evaluator: attribute_status_module.AttributeStatusEvaluator
) -> dict[str, Any]:
    label = (evaluator.rules.get("statuses") or {}).get("supplement", {}).get("label") or "待补充"
    return {
        **product,
        "attributeStatus": "supplement",
        "attributeStatusLabel": label,
        "attributeStatusReasons": ["属性状态评估异常，请刷新或检查规则文件"],
    }


def list_products(
    session: Session,
    *,
    status: str = "",
    group: str = "",
    keyword: str = "",
    attribute_status: str = "",
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """商品列表；attributeStatus 为只读派生值，支持按状态三层过滤并正确分页。"""
    stmt = _product_list_stmt(status, group, keyword)
    attribute_status = str(attribute_status or "").strip().lower()
    evaluator = attribute_status_module.AttributeStatusEvaluator(session)
    syncing_ids = _syncing_product_ids(session)

    def _decorate(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        decorated = []
        for item in items:
            try:
                decorated_item = attach_attribute_status(session, item, evaluator)
            except Exception:  # noqa: BLE001 - 单行评估异常降级为待补充，不阻断列表
                decorated_item = _attribute_status_fallback(item, evaluator)
            attach_category_display(session, decorated_item, syncing_ids)
            decorated.append(decorated_item)
        return decorated

    if attribute_status:
        rows = session.scalars(stmt.order_by(Product.created_at.desc())).all()
        filtered = [
            item for item in _decorate([_product_to_dict(row) for row in rows])
            if item.get("attributeStatus") == attribute_status
        ]
        start = (page - 1) * page_size
        page_items = filtered[start:start + page_size]
        _attach_selection_freight(session, page_items)
        return page_items, len(filtered)

    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = session.scalars(stmt.order_by(Product.created_at.desc()).limit(page_size).offset((page - 1) * page_size)).all()
    items = _decorate([_product_to_dict(row) for row in rows])
    _attach_selection_freight(session, items)
    return items, total


def product_stats(session: Session) -> dict[str, int]:
    result = {"unpublished": 0, "scheduled": 0, "published": 0}
    for status, count in session.execute(select(Product.status, func.count()).group_by(Product.status)).all():
        result[status] = count
    return result


def _resolve_type(session: Session, type_id: Any, description_category_id: Any = None) -> dict[str, Any]:
    try:
        normalized_type = int(type_id)
    except (TypeError, ValueError):
        return {"matched": False, "reason": "Type ID 无效", "candidates": []}
    rows = category_service.find_type_candidates(session, normalized_type)
    if not rows:
        return {"matched": False, "reason": f"Type ID {normalized_type} 不在本地 Ozon 类目库中", "candidates": []}
    candidates = []
    for row in rows:
        desc_id = int(row.get("resolved_description_category_id") or 0)
        label = " / ".join(str(name).strip() for name in [row.get("root_category_name"), row.get("parent_category_name"), row.get("category_name")] if str(name or "").strip())
        candidates.append({"description_category_id": desc_id, "type_id": normalized_type, "label": label, "type_name": row.get("category_name") or ""})
    selected = None
    try:
        wanted = int(description_category_id) if description_category_id not in (None, "") else None
    except (TypeError, ValueError):
        wanted = None
    if wanted is not None:
        selected = next((item for item in candidates if item["description_category_id"] == wanted), None)
    if selected is None and len(candidates) == 1:
        selected = candidates[0]
    if selected:
        return {**selected, "matched": True, "confidence": "high", "_source": "type_id_database", "reason": f"通过 Type ID {normalized_type} 从本地 Ozon 类目库精确匹配", "candidates": candidates}
    return {"matched": False, "confidence": "medium", "_source": "type_id_ambiguous", "reason": f"Type ID {normalized_type} 对应多个类目，需要 descriptionCategoryId 消歧", "candidates": candidates}


def _accept_category_match(result: dict[str, Any], platform: str) -> bool:
    return category_matcher.is_accepted_match(result, platform)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _build_match_audit(
    result: dict[str, Any] | None,
    *,
    source_category: str,
    cleaned_source: str,
    accepted: bool,
    validation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """统一 categoryMatch 审计结构（matchedBy/layer/model/promptVersion/matchedAt）。"""
    result = result or {}
    layer = str(result.get("layer") or result.get("_source") or "")
    confidence = str(result.get("confidence") or "low")
    candidates = result.get("candidates") or []
    if accepted:
        desc_id = result.get("description_category_id")
        type_id = result.get("type_id")
        label = (validation or {}).get("label") or result.get("label") or ""
        return {
            "matched": True,
            "confidence": confidence or "high",
            "label": label,
            "sourceCategory": source_category,
            "sourceCategoryCleaned": cleaned_source,
            "description_category_id": desc_id,
            "type_id": type_id,
            "reason": result.get("reason", ""),
            "_source": result.get("_source", layer or "local"),
            "layer": layer or result.get("_source", "local"),
            "matchedBy": layer or result.get("_source", "local"),
            "model": result.get("model", ""),
            "promptVersion": result.get("prompt_version", ""),
            "matchedAt": _now_iso(),
            "verified": True,
            "cacheVersion": category_service.CACHE_VERSION,
            "manualLocked": False,
            "needsReview": False,
            "syncState": "matched",
            "errorCode": "",
            "retryable": False,
            "candidates": candidates,
        }
    error_code = result.get("error_code") or ""
    if not error_code:
        error_code = "ambiguous" if candidates else ("needs_ai" if result.get("needs_ai") else "no_match")
    needs_review = bool(
        result.get("needs_review")
        or (layer.startswith("ai") and (error_code == "low_confidence" or candidates))
        or error_code in ("ambiguous", "low_confidence")
    )
    return {
        "matched": False,
        "confidence": confidence,
        "label": "",
        "sourceCategory": source_category,
        "sourceCategoryCleaned": cleaned_source,
        "candidates": candidates,
        "reason": result.get("reason", ""),
        "_source": result.get("_source", "no_match"),
        "layer": layer,
        "matchedBy": "",
        "model": result.get("model", ""),
        "promptVersion": result.get("prompt_version", ""),
        "matchedAt": _now_iso(),
        "verified": False,
        "manualLocked": False,
        "needsReview": needs_review,
        "syncState": "needs_review" if needs_review and layer.startswith("ai") else "pending",
        "errorCode": error_code,
        "retryable": bool(result.get("retryable", True if not needs_review else False)),
    }


def _match_category(
    session: Session,
    payload: dict[str, Any],
    source_category: str,
    *,
    use_ai: bool = False,
    honor_existing: bool = True,
) -> None:
    """采集入库/编辑匹配入口：本地层匹配 + 业务接受 + 双 ID 校验。

    自动流程默认 ``use_ai=False``（AI 由后台类目同步任务本地过滤后兜底），
    编辑页/手动接口走 ``/api/categories/match`` 可带 AI。
    """
    raw_source = str(payload.get("categorySourceRaw") or source_category or "")
    trusted = str(payload.get("categoryTrusted") or "")
    if payload.get("platform") == "manual":
        payload.setdefault(
            "categoryMatch",
            {
                "matched": False,
                "confidence": "low",
                "sourceCategory": raw_source,
                "sourceCategoryCleaned": source_category,
                "candidates": [],
                "reason": "手动创建商品，请在编辑页选择类目",
                "manualLocked": False,
                "needsReview": False,
                "syncState": "locked",
                "errorCode": "manual_product",
                "retryable": False,
            },
        )
        return
    raw_type_id = payload.get("typeId") or payload.get("type_id")
    raw_desc_id = payload.get("descriptionCategoryId")
    if honor_existing and raw_type_id:
        resolution = _resolve_type(session, raw_type_id, raw_desc_id)
        if resolution.get("matched"):
            validation = category_service.validate_category_pair(
                session, resolution.get("description_category_id"), resolution.get("type_id")
            )
            if validation.get("valid") or validation.get("code") == "category_db_empty":
                payload["descriptionCategoryId"] = resolution["description_category_id"]
                payload["typeId"] = resolution["type_id"]
                payload["categoryMatch"] = _build_match_audit(
                    {**resolution, "_source": "type_id_database", "layer": "local", "confidence": "high"},
                    source_category=raw_source,
                    cleaned_source=source_category,
                    accepted=True,
                    validation=validation,
                )
                return
        if resolution.get("candidates"):
            payload["categoryMatch"] = _build_match_audit(
                {**resolution, "_source": "type_id_ambiguous"},
                source_category=raw_source,
                cleaned_source=source_category,
                accepted=False,
            )
            return
    if not source_category:
        payload.setdefault(
            "categoryMatch",
            _build_match_audit(
                {"matched": False, "confidence": "low", "reason": "缺少产品类目信息", "_source": "no_match", "needs_ai": bool(payload.get("title"))},
                source_category=raw_source,
                cleaned_source=source_category,
                accepted=False,
            ),
        )
        return

    result = category_matcher.match_category(
        session,
        source_category,
        payload.get("platform", "ozon"),
        title=payload.get("title", ""),
        description=payload.get("description", ""),
        use_ai=use_ai,
        images=payload.get("images") if isinstance(payload.get("images"), list) else [],
        trusted_category=trusted,
        brand=str(payload.get("brand") or ""),
    )
    platform = str(payload.get("platform", "") or "")
    validation = (
        category_service.validate_category_pair(
            session, result.get("description_category_id"), result.get("type_id")
        )
        if result.get("matched")
        else None
    )
    pair_ok = bool(
        validation and (validation.get("valid") or validation.get("code") == "category_db_empty")
    )
    accepted = bool(
        result.get("matched")
        and category_matcher.is_accepted_match(result, platform)
        and pair_ok
    )
    if accepted:
        payload["descriptionCategoryId"] = result["description_category_id"]
        payload["typeId"] = result["type_id"]
        payload["categoryMatch"] = _build_match_audit(
            result,
            source_category=raw_source,
            cleaned_source=source_category,
            accepted=True,
            validation=validation,
        )
        category_matcher.cache_accepted_result(session, source_category, platform, result)
    else:
        if result.get("matched") and not pair_ok:
            result = {
                **result,
                "matched": False,
                "confidence": "low",
                "reason": "类目 ID 对未通过本地类目库校验",
                "error_code": "invalid_candidate",
                "retryable": False,
                "needs_review": False,
            }
        if result.get("matched") and not category_matcher.is_accepted_match(result, platform):
            result = {
                **result,
                "matched": False,
                "confidence": result.get("confidence", "medium"),
                "reason": result.get("reason") or "类目匹配置信度不足，需人工确认",
                "error_code": "low_confidence",
                "retryable": False,
                "needs_review": True,
                "layer": result.get("layer") or result.get("_source", ""),
            }
        # 未接受的结果不写产品类目 ID，保持为空等待人工/后台重试
        payload["categoryMatch"] = _build_match_audit(
            result,
            source_category=raw_source,
            cleaned_source=source_category,
            accepted=False,
        )


def _valid_pair_trusted(session: Session, product: dict[str, Any]) -> bool:
    desc_id = product.get("descriptionCategoryId")
    type_id = product.get("typeId")
    if desc_id in (None, "") or type_id in (None, ""):
        return False
    validation = category_service.validate_category_pair(session, desc_id, type_id)
    if not validation.get("valid") and validation.get("code") != "category_db_empty":
        return False
    match = product.get("categoryMatch") if isinstance(product.get("categoryMatch"), dict) else {}
    if match.get("manualLocked") or str(match.get("matchedBy") or "").lower() in ("manual", "manual_selection"):
        return True
    if match.get("matched") is False:
        return False
    if match.get("verified") is True and match.get("cacheVersion") == category_service.CACHE_VERSION:
        return True
    if match.get("_source") in ("exact_l3_zh", "exact_l3_ru", "exact_l3_ru_norm", "general", "type_id_database", "existing_valid"):
        return True
    return bool(match.get("matched") and match.get("_source") != "cache")


def calibrate_existing_valid_category(
    session: Session, product: dict[str, Any], *, persist: bool = True
) -> bool:
    """P0-2：有效 ID 对 + categoryMatch.matched=false/缺失 → 直接校准，不重新匹配。

    适用于 direct_publish 等历史数据；人工锁定商品不改写；无效/缺失 ID 不处理。
    """
    if not isinstance(product, dict) or is_manual_locked(product):
        return False
    desc_id = product.get("descriptionCategoryId")
    type_id = product.get("typeId")
    if desc_id in (None, "") or type_id in (None, ""):
        return False
    validation = category_service.validate_category_pair(session, desc_id, type_id)
    if not validation.get("valid"):
        if validation.get("code") != "category_db_empty":
            return False
    match = product.get("categoryMatch") if isinstance(product.get("categoryMatch"), dict) else {}
    if match.get("matched") is True and (
        match.get("verified") is True
        or str(match.get("_source") or "") in ("existing_valid", "type_id_database", "general")
    ):
        return False
    audit = {
        **match,
        "matched": True,
        "confidence": "high",
        "label": validation.get("label") or match.get("label") or "",
        "sourceCategory": match.get("sourceCategory")
        or product.get("categorySourceRaw")
        or product.get("categoryPathRaw")
        or product.get("categoryPath")
        or product.get("category")
        or "",
        "description_category_id": int(desc_id),
        "type_id": int(type_id),
        "_source": "existing_valid",
        "layer": "existing_valid",
        "matchedBy": "existing_valid",
        "verified": True,
        "cacheVersion": category_service.CACHE_VERSION,
        "matchedAt": _now_iso(),
        "manualLocked": False,
        "needsReview": False,
        "syncState": "matched",
        "errorCode": "",
        "retryable": False,
        "reason": "现有有效类目 ID 对已通过本地类目库校验，校准为已匹配",
        "candidates": [],
    }
    product["categoryMatch"] = audit
    if persist and product.get("id"):
        try:
            update_product(session, str(product["id"]), {"categoryMatch": audit}, restrict=False)
        except Exception as exc:  # noqa: BLE001 - 校准写回失败不阻断主流程
            print(f"[类目校准] 写回失败（非致命）: {exc}")
    return True


def _rematch_existing_payload(session: Session, product: dict[str, Any], source_category: str) -> None:
    """已有商品合并后：非人工锁定且类目缺失/无效/旧缓存未校验时本地重匹配。"""
    match = product.get("categoryMatch") if isinstance(product.get("categoryMatch"), dict) else {}
    if match.get("manualLocked") or str(match.get("matchedBy") or "").lower() in ("manual", "manual_selection"):
        return
    if _valid_pair_trusted(session, product):
        return
    payload = dict(product)
    payload["categorySourceRaw"] = (
        product.get("categorySourceRaw")
        or product.get("categoryPathRaw")
        or match.get("sourceCategory")
        or source_category
    )
    # 旧缓存/未验证结果触发重匹配：清掉 auto 旧值，避免旧错类目继续显示
    if match.get("_source") == "cache" and not match.get("verified"):
        payload["descriptionCategoryId"] = None
        payload["typeId"] = None
    _match_category(session, payload, source_category, use_ai=False, honor_existing=False)
    updates = {
        "descriptionCategoryId": payload.get("descriptionCategoryId"),
        "typeId": payload.get("typeId"),
        "categoryMatch": payload.get("categoryMatch"),
    }
    update_product(session, product["id"], updates, restrict=False)


def _source_links(payload: dict[str, Any]) -> None:
    if "originalUrl" not in payload:
        payload["originalUrl"] = payload.pop("sourceUrl", "") or payload.pop("url", "") or ""
    source_url = payload.pop("source_url", "") or ""
    source_remark = payload.pop("source_remark", "") or ""
    if source_url:
        if not isinstance(payload.get("sourceLinks"), list) or not payload["sourceLinks"]:
            payload["sourceLinks"] = [{"remark": source_remark or payload.get("sourceName", ""), "url": source_url}]
        payload["sourceLink"] = source_url
        if source_remark: payload["sourceName"] = source_remark
    elif (not isinstance(payload.get("sourceLinks"), list) or not payload["sourceLinks"]):
        fallback = payload.get("sourceLink") or payload.get("originalUrl") or ""
        if fallback: payload["sourceLinks"] = [{"remark": payload.get("sourceName") or "货源链接", "url": fallback}]


def _merge_existing(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    preserve = {"id", "createdAt", "status", "publishStatus", "publishTaskId", "ozonProductId"}
    user_fields = {"title", "description", "images", "detailImages", "weight", "length", "width", "height", "price", "oldPrice", "sourcePrice", "brand", "attributes", "skuAttrs", "skus", "videos", "coverVideoUrl", "sourceLinks", "tags", "hashtags", "tagList"}
    refresh = {"skuList", "variants", "category", "categoryPath", "sourceLink", "sourceName", "descriptionCategoryId", "typeId", "currency", "currencyCode", "richContent", "contentType", "scannerVersion", "variantDetailCoverage", "mergeCode", "entrySource"}
    list_fields = {"images", "detailImages", "videos", "videoList", "attributes", "skuAttrs", "skus", "rows", "sourceLinks"}
    dimension_fields = {"weight", "weightValue", "weightUnit", "dimensions", "width", "height", "length"}
    is_selection_import = incoming.get("scanVersion") == "selection-asset"

    for key, value in incoming.items():
        if key in preserve: continue
        if key in list_fields:
            if key == "attributes":
                merged[key] = normalize.merge_attributes_with_rich_content(merged.get(key), value)
            elif key == "images" and is_selection_import and len(value or []) > len(merged.get(key) or []):
                merged[key] = value
                merged["detailImages"] = value[1:] if len(value or []) > 1 else []
            elif key == "sourceLinks" and is_selection_import and value:
                # 智选商品导入：优先使用最新的 1688 货源链接列表
                merged[key] = value
            else:
                merged[key] = normalize.merge_product_field(key, merged.get(key), value)
        elif key in refresh:
            if not normalize.is_empty_value(value): merged[key] = value
        elif key in user_fields:
            if is_selection_import and key in dimension_fields:
                # 重量/尺寸属于质检物流数据：导入采集箱时只补空值，不覆盖已有的
                # 人工或质检结果；dimensions 允许逐字段补齐，找不到的字段保持空。
                if key == "dimensions" and isinstance(value, dict):
                    current_dimensions = merged.get(key) if isinstance(merged.get(key), dict) else {}
                    merged[key] = {
                        **current_dimensions,
                        **{name: item for name, item in value.items()
                           if normalize.is_empty_value(current_dimensions.get(name)) and not normalize.is_empty_value(item)},
                    }
                elif normalize.is_empty_value(merged.get(key)) and not normalize.is_empty_value(value):
                    merged[key] = value
            elif is_selection_import and key in ("price", "oldPrice", "sourcePrice", "domesticFreight", "internationalFreight", "sourceId", "sourceName", "sourceLink", "description", "richContent", "videos", "coverVideoUrl", "videoList", "tags", "hashtags", "tagList", "mergeCode"):
                if not normalize.is_empty_value(value): merged[key] = value
            elif normalize.is_empty_value(merged.get(key)) and not normalize.is_empty_value(value):
                merged[key] = value
        elif normalize.is_empty_value(merged.get(key)) and not normalize.is_empty_value(value):
            merged[key] = value
    # 标签统一真源：非空新标签（如重新导入的补全结果）覆盖旧值/手工编辑，
    # 并同步 attributes[23171]；无业务标签时保留旧 23171 供旧商品发布回退。
    incoming_tags = None
    for field in ("hashtags", "tags", "tagList"):
        normalized = tag_rules.normalize_tags(incoming.get(field))
        if normalized:
            incoming_tags = normalized
            break
    existing_tags = tag_rules.canonical_tags(existing)
    if incoming_tags and (is_selection_import or not existing_tags):
        tag_rules.sync_product_tags(merged, incoming_tags)
    else:
        merged_tags = tag_rules.canonical_tags(merged)
        if merged_tags:
            tag_rules.sync_product_tags(merged, merged_tags)
    if isinstance(merged.get("skus"), list) and merged["skus"]:
        merged["skuList"] = json.loads(json.dumps(merged["skus"], ensure_ascii=False)); merged["variants"] = json.loads(json.dumps(merged["skus"], ensure_ascii=False))
    return merged


def collect_product(session: Session, data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    if not data: raise ValueError("请求体不能为空")
    payload = normalize.clean_marketplace_product(dict(data))
    if not payload.get("title"): raise ValueError("商品标题不能为空")
    source_category = normalize.normalize_source_category(payload)
    normalize.sync_rich_content_attribute(payload); normalize.classify_ozon_content(payload); normalize.normalize_publish_fields(payload)
    _source_links(payload)
    existing = find_by_original_url(session, payload.get("originalUrl", ""))
    if not existing:
        main_sku = payload.get("sku", "")
        if main_sku: existing = find_by_sku(session, main_sku)
    if not existing:
        first = next((x for x in (payload.get("skuList") or []) if isinstance(x, dict)), {})
        if first.get("sku") or first.get("skuId"): existing = find_by_sku(session, first.get("sku") or first.get("skuId"))
    if existing:
        merged = _merge_existing(existing, payload)
        normalize.sync_rich_content_attribute(merged); normalize.classify_ozon_content(merged); normalize.normalize_publish_fields(merged)
        updated = update_product(session, existing["id"], merged, restrict=False)
        current = find_by_id(session, existing["id"]) or updated or merged
        # P0-1：合并已有商品后，若类目缺失/无效/旧缓存未校验则本地重匹配并触发同步
        try:
            _rematch_existing_payload(session, current, source_category)
            _enqueue_category_sync(session, [existing["id"]], "import")
            current = find_by_id(session, existing["id"]) or current
        except Exception as exc:  # noqa: BLE001 - 类目后处理失败不影响导入
            print(f"[类目匹配] 合并后类目处理失败（非致命）: {exc}")
        return updated or merged if not current else current, True
    payload.setdefault("originalUrl", ""); payload.setdefault("platform", "ozon"); payload.setdefault("images", []); payload.setdefault("detailImages", []); payload.setdefault("skuList", []); payload.setdefault("skuAttrs", []); payload.setdefault("variants", []); payload.setdefault("skus", []); payload.setdefault("attributes", []); payload.setdefault("category", ""); payload.setdefault("brand", ""); payload.setdefault("seller", None)
    _match_category(session, payload, source_category)
    normalize.normalize_publish_fields(payload)
    created = create_product(session, payload)
    _enqueue_category_sync(session, [created["id"]], "import")
    return created, False


def _apply_manual_category_update(
    session: Session, row: Product, candidate: dict[str, Any], data: dict[str, Any]
) -> None:
    """编辑保存时校验类目 ID 对，并识别前端人工选择/确认（写入人工锁定）。

    - 同时提供 descriptionCategoryId/typeId 时必须通过本地类目库双 ID 校验；
    - categoryMatch.manualLocked / matchedBy=manual 或用户实际改动了类目 ID：
      写入人工锁 + 审计字段，后续自动同步不覆盖；
    - 保留原 sourceCategory 证据，label 使用本地类目库中文路径。
    """
    match_in = candidate.get("categoryMatch") if isinstance(candidate.get("categoryMatch"), dict) else {}
    match_in = dict(match_in)
    desc_id = candidate.get("descriptionCategoryId")
    type_id = candidate.get("typeId")
    ids_in_data = "descriptionCategoryId" in data or "typeId" in data or "description_category_id" in data or "type_id" in data
    match_in_data = "categoryMatch" in data or "category_match" in data
    if not ids_in_data and not match_in_data:
        return

    manual_flag = bool(match_in.get("manualLocked")) or str(match_in.get("matchedBy") or "").strip().lower() in (
        "manual", "manual_selection"
    )
    row_desc = row.description_category_id
    row_type = row.type_id
    ids_changed = False
    if ids_in_data:
        try:
            ids_changed = (
                (int(desc_id) if desc_id not in (None, "") else None) != (int(row_desc) if row_desc not in (None, "") else None)
                or (int(type_id) if type_id not in (None, "") else None) != (int(row_type) if row_type not in (None, "") else None)
            )
        except (TypeError, ValueError):
            ids_changed = str(desc_id) != str(row_desc) or str(type_id) != str(row_type)

    validation = None
    if desc_id not in (None, "") and type_id not in (None, ""):
        validation = category_service.validate_category_pair(session, desc_id, type_id)
        if not validation.get("valid") and validation.get("code") != "category_db_empty":
            raise ValueError(f"类目无效：{validation.get('reason') or '类目 ID 对不存在'}")
    elif manual_flag or ids_changed:
        # 清空类目（用户主动清除）允许，但会解除有效匹配
        if desc_id in (None, "") and type_id in (None, "") and (manual_flag or ids_changed):
            candidate["categoryMatch"] = {
                **match_in,
                "matched": False,
                "confidence": "low",
                "label": "",
                "description_category_id": None,
                "type_id": None,
                "verified": False,
                "manualLocked": False,
                "needsReview": False,
                "syncState": "pending",
                "errorCode": "no_match",
                "retryable": True,
                "reason": "已清空类目，等待重新匹配",
            }
        return

    if not (manual_flag or ids_changed):
        return
    if validation is None:
        return
    label = str(validation.get("label") or match_in.get("label") or "")
    source_evidence = (
        match_in.get("sourceCategory")
        or candidate.get("categorySourceRaw")
        or candidate.get("categoryPathRaw")
        or candidate.get("categoryPath")
        or candidate.get("category")
        or ""
    )
    candidate["descriptionCategoryId"] = int(desc_id)
    candidate["typeId"] = int(type_id)
    candidate["categoryMatch"] = {
        **match_in,
        "matched": True,
        "confidence": "high",
        "label": label,
        "sourceCategory": source_evidence,
        "sourceCategoryCleaned": match_in.get("sourceCategoryCleaned") or candidate.get("categoryPath") or "",
        "description_category_id": int(desc_id),
        "type_id": int(type_id),
        "reason": str(match_in.get("reason") or "人工选择/确认类目"),
        "_source": "manual",
        "layer": "manual",
        "matchedBy": "manual",
        "matchedAt": _now_iso(),
        "verified": True,
        "cacheVersion": category_service.CACHE_VERSION,
        "manualLocked": True,
        "needsReview": False,
        "syncState": "manual",
        "errorCode": "",
        "retryable": False,
        "candidates": [],
    }


def update_product(session: Session, product_id: str, updates: dict[str, Any], *, restrict: bool = True) -> dict[str, Any] | None:
    row = _row_by_id(session, product_id)
    if not row: return None
    data = {k: v for k, v in updates.items() if not restrict or k in ALLOWED_UPDATE_FIELDS}
    if not data: return _product_to_dict(row)
    candidate = _product_to_dict(row)
    if restrict and isinstance(data.get("skus"), list):
        restore_offer_provenance(candidate.get("skus"), data["skus"])
    candidate.update(data)
    if restrict:
        _apply_manual_category_update(session, row, candidate, data)
    # 标签字段（hashtags 为主 / tags 镜像 / tagList 兼容）任一出现都走统一同步：
    # 规范化词条列表并替换 attributes[23171]（空列表则移除旧 23171）。
    tag_raw = None
    has_tag_update = False
    for key in ("hashtags", "tags", "tagList"):
        if key in data and data.get(key) is not None:
            tag_raw = data.get(key)
            has_tag_update = True
            break
    if has_tag_update:
        tag_rules.sync_product_tags(candidate, tag_raw if tag_raw is not None else [])
    # Ozon 的普通描述与属性 11254（Rich Content）互斥：用户明确切回普通描述时
    # 必须先移除历史富内容，不能再被旧 attributes 反向恢复。
    explicit_plain = data.get("contentType") == "plain_description"
    explicit_empty_rich = "richContent" in data and not normalize.rich_content_to_json(data.get("richContent"))
    if explicit_plain or (explicit_empty_rich and str(data.get("description") or "").strip()):
        candidate["richContent"] = ""
        candidate["attributes"] = [attr for attr in (candidate.get("attributes") or []) if not normalize.is_rich_content_attr(attr)]
    normalize.sync_rich_content_attribute(candidate)
    normalize.classify_ozon_content(candidate)
    # A status write must survive even when the publication error is an invalid legacy offer.
    normalize.normalize_publish_fields(candidate, normalize_offers=bool({"skus", "skuList", "variants"} & data.keys()))
    _set_product_fields(row, candidate)
    row.updated_at = _now(); session.flush()
    return _product_to_dict(row)


def delete_product(session: Session, product_id: str) -> bool:
    row = _row_by_id(session, product_id)
    if not row: return False
    session.delete(row); session.flush(); return True


def batch_update_products(session: Session, ids: list[str], updates: dict[str, Any]) -> int:
    allowed = {k: v for k, v in updates.items() if k in BATCH_FIELDS}
    count = 0
    for product_id in ids:
        if update_product(session, product_id, allowed): count += 1
    return count


def batch_delete_products(session: Session, ids: list[str]) -> int:
    count = 0
    for product_id in ids:
        if delete_product(session, product_id): count += 1
    return count

# ===== 收藏 =====
def favorite_dict(row: ProductFavorite) -> dict[str, Any]:
    return {"id": row.id, "sku": row.sku, "title": row.title, "coverImage": row.cover_image, "priceInfo": row.price_info or {}, "ruleIds": row.rule_ids or [], "autoFavorite": bool(row.auto_favorite), "createdAt": row.created_at, "updatedAt": row.updated_at}

def toggle_favorite(session: Session, sku: str, product_info: dict[str, Any], status: bool | None) -> dict[str, Any]:
    sku = str(sku or "").strip()
    if not sku: raise ValueError("sku 不能为空")
    row = session.scalar(select(ProductFavorite).where(ProductFavorite.sku == sku))
    if status is None: status = row is None
    if status:
        if row is None: row = ProductFavorite(sku=sku); session.add(row)
        row.title = str(product_info.get("title") or "").strip(); row.cover_image = str(product_info.get("coverImage") or "").strip()
        price_info = product_info.get("priceInfo", {}); row.price_info = price_info if isinstance(price_info, (dict, list)) else {}
        rule_ids = product_info.get("ruleIds", []); row.rule_ids = rule_ids if isinstance(rule_ids, list) else []
        row.auto_favorite = 1 if product_info.get("autoFavorite") else 0; row.updated_at = _now(); session.flush()
        return {"sku": sku, "favorited": True}
    if row: session.delete(row); session.flush()
    return {"sku": sku, "favorited": False}

def favorite_skus(session: Session) -> list[str]: return list(session.scalars(select(ProductFavorite.sku).order_by(ProductFavorite.created_at.desc())))
def list_favorites(session: Session, keyword: str = "", auto_favorite: str = "", page: int = 1, page_size: int = 10) -> tuple[list[dict[str, Any]], int]:
    stmt = select(ProductFavorite)
    if keyword:
        like=f"%{keyword}%"; stmt=stmt.where((ProductFavorite.sku.ilike(like)) | (ProductFavorite.title.ilike(like)))
    if auto_favorite in ("0", "1"): stmt=stmt.where(ProductFavorite.auto_favorite == int(auto_favorite))
    total=int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows=session.scalars(stmt.order_by(ProductFavorite.created_at.desc()).limit(page_size).offset((page-1)*page_size)).all()
    return [favorite_dict(r) for r in rows], total

def delete_favorite(session: Session, sku: str) -> bool:
    row=session.scalar(select(ProductFavorite).where(ProductFavorite.sku==sku))
    if not row: return False
    session.delete(row); session.flush(); return True

# ===== 选品规则 =====
def rule_dict(row: SelectionRule) -> dict[str, Any]:
    return {"id":row.id,"name":row.name,"label":row.label,"priority":row.priority,"cardColor":row.card_color,"isAutoFavorite":bool(row.is_auto_favorite),"isOpen":bool(row.is_open),"conditions":row.conditions or [],"createdAt":row.created_at,"updatedAt":row.updated_at}
def list_rules(session: Session, keyword: str="", is_open: str="", auto_favorite: str="") -> list[dict[str, Any]]:
    stmt=select(SelectionRule)
    if keyword:
        like=f"%{keyword}%"; stmt=stmt.where((SelectionRule.name.ilike(like)) | (SelectionRule.label.ilike(like)))
    if is_open in ("0","1"): stmt=stmt.where(SelectionRule.is_open==int(is_open))
    if auto_favorite in ("0","1"): stmt=stmt.where(SelectionRule.is_auto_favorite==int(auto_favorite))
    return [rule_dict(x) for x in session.scalars(stmt.order_by(SelectionRule.priority.desc(),SelectionRule.id.asc())).all()]
def create_rule(session: Session, data: dict[str, Any]) -> dict[str, Any]:
    name=str(data.get("name") or "").strip()
    if not name: raise ValueError("规则名称不能为空")
    if session.scalar(select(SelectionRule).where(SelectionRule.name==name)): raise ValueError(f"规则名称 {name} 已存在")
    conditions=data.get("conditions",[])
    if not isinstance(conditions,(list,dict)): raise ValueError("conditions 必须为数组或对象")
    row=SelectionRule(name=name,label=str(data.get("label") or "").strip() or name,priority=int(data.get("priority") or 0),card_color=str(data.get("cardColor") or "").strip(),is_auto_favorite=1 if data.get("isAutoFavorite") else 0,is_open=1 if data.get("isOpen") else 0,conditions=conditions)
    session.add(row);session.flush();return rule_dict(row)
def update_rule(session: Session, rule_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
    row=session.get(SelectionRule,rule_id)
    if not row:return None
    if "name" in data and str(data["name"] or "").strip() and str(data["name"]).strip()!=row.name:
        name=str(data["name"]).strip()
        if session.scalar(select(SelectionRule).where(SelectionRule.name==name,SelectionRule.id!=rule_id)): raise ValueError(f"规则名称 {name} 已存在")
        row.name=name
    maps={"label":"label","priority":"priority","cardColor":"card_color","isAutoFavorite":"is_auto_favorite","isOpen":"is_open","conditions":"conditions"}
    for front,db in maps.items():
        if front not in data:continue
        value=data[front]
        if front=="conditions" and not isinstance(value,(list,dict)):raise ValueError("conditions 必须为数组或对象")
        if front in {"isAutoFavorite","isOpen"}:value=1 if value else 0
        if front=="priority":value=int(value)
        setattr(row,db,value)
    row.updated_at=_now();session.flush();return rule_dict(row)
def delete_rule(session: Session, rule_id: int) -> bool:
    row=session.get(SelectionRule,rule_id)
    if not row:return False
    session.delete(row);session.flush();return True
def toggle_rule(session: Session, rule_id: int, is_open: bool | None) -> dict[str, Any] | None:
    row=session.get(SelectionRule,rule_id)
    if not row:return None
    row.is_open=(1 if is_open else 0) if is_open is not None else (0 if row.is_open else 1);row.updated_at=_now();session.flush();return rule_dict(row)
