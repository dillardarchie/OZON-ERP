"""类目域 API（Phase A：数据层 + 查询/映射管理）。

Phase B 待迁（依赖 Ozon API 共享客户端）：
树拉取 /api/categories、匹配 /match /ai-match、
属性与字典值的在线拉取和后台同步、/sync* 触发接口。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ...core.database import get_session
from ...shared.ozon_client import OzonAPIError
from . import matcher, service, sync as category_sync

router = APIRouter(prefix="/api/categories", tags=["categories"])

# 与旧版一致：这些通用属性已作为 item 顶层字段提交，不再下发给前端
COMMON_ATTR_IDS = {4180}
COMMON_ATTR_EXACT_NAMES = {
    "名称", "название", "название товара", "name", "title", "标题",
    "描述", "описание", "description",
    "增值税", "ндс", "vat",
}


def _filter_common_attrs(attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for attr in attrs:
        name = str(attr.get("name") or "").strip().lower()
        attr_id = attr.get("id") or attr.get("attribute_id")
        if attr_id in COMMON_ATTR_IDS or name in COMMON_ATTR_EXACT_NAMES:
            continue
        result.append(attr)
    return result


def _sorted_attrs(attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        attrs,
        key=lambda x: (0 if x.get("is_required") else 1, x.get("group_name") or "", x.get("name") or ""),
    )


# 品牌等大字典走在线搜索，不做全量字典同步（Ozon 侧数万项）
DICT_SYNC_SKIP_ATTR_IDS = {85}
DICT_SYNC_SKIP_NAME_KEYWORDS = ("品牌", "бренд", "brand")


def _should_skip_dict_sync(attr: dict[str, Any]) -> bool:
    attr_id = attr.get("id") or attr.get("attribute_id")
    if attr_id in DICT_SYNC_SKIP_ATTR_IDS:
        return True
    name = str(attr.get("name") or "").lower()
    return any(keyword in name for keyword in DICT_SYNC_SKIP_NAME_KEYWORDS)


def _trigger_missing_dictionary_sync(
    session: Session,
    description_category_id: int,
    type_id: int,
    attrs: list[dict[str, Any]],
) -> list[int]:
    """为当前类目上下文本地缺失的字典属性提交后台同步（按需，非全库）。

    覆盖多选（材料/原产国）、颜色（aspect）与普通 select；已有精确上下文值的
    字典跳过，进行中的同步由 submit_attr_values_sync_job 内部去重。
    """
    candidates: list[tuple[int, int]] = []
    seen_attrs: set[int] = set()
    for attr in attrs:
        dictionary_id = int(attr.get("dictionary_id") or 0)
        attr_id = attr.get("id") or attr.get("attribute_id")
        if dictionary_id <= 0 or not attr_id:
            continue
        try:
            attr_id = int(attr_id)
        except (TypeError, ValueError):
            continue
        if attr_id in seen_attrs or _should_skip_dict_sync(attr):
            continue
        seen_attrs.add(attr_id)
        candidates.append((attr_id, dictionary_id))
    if not candidates:
        return []

    cached = service.dictionary_ids_with_values(
        session,
        {dictionary_id for _, dictionary_id in candidates},
        type_id=type_id,
        description_category_id=description_category_id,
    )
    pending: list[int] = []
    for attr_id, dictionary_id in candidates:
        if dictionary_id in cached:
            continue
        sync_key = f"{description_category_id}_{type_id}_{attr_id}"
        if category_sync.is_attr_values_syncing(sync_key):
            continue
        try:
            category_sync.submit_attr_values_sync_job(
                sync_key, description_category_id, type_id, attr_id, dictionary_id, False
            )
        except Exception as exc:  # noqa: BLE001 - 同步提交失败不影响属性模板返回
            print(f"[属性同步] 提交失败 {sync_key}: {exc}")
            continue
        pending.append(attr_id)
    return pending


@router.get("", summary="Ozon 双语类目树（本地库优先，空库回退 Ozon API）")
def get_category_tree(
    refresh: str = "0", session: Session = Depends(get_session)
) -> dict[str, Any]:
    # 老前端「刷新」按钮传 refresh=1 强制重拉（collect.js:5527 Api.getCategories(true)）
    use_cache = refresh not in ("1", "true", "True")
    try:
        tree = category_sync.get_category_tree_bilingual(session, use_cache=use_cache)
    except OzonAPIError as exc:
        raise HTTPException(status_code=exc.status_code or 500, detail=exc.message) from exc
    return {"tree": tree, "total": len(tree)}


@router.get("/tree", summary="本地类目库树（已同步数据）")
def local_tree(session: Session = Depends(get_session)) -> dict[str, Any]:
    return {"tree": service.get_tree(session)}


@router.post("/sync", summary="触发类目树同步（后台 jobs 执行）")
def trigger_sync(body: dict[str, Any] | None = None, session: Session = Depends(get_session)):
    if category_sync.is_syncing():
        return {"started": False, "is_syncing": True, "message": "已有同步任务正在运行"}
    force = bool((body or {}).get("force", False))
    if not force:
        need, reason = category_sync.should_sync(session)
        if not need:
            return {"started": False, "reason": reason, "message": "数据已最新，无需同步"}
    return category_sync.submit_sync_job(force=force)


@router.post("/sync/run", summary="同步执行类目树同步（阻塞）")
def run_sync(body: dict[str, Any] | None = None, session: Session = Depends(get_session)):
    if category_sync.is_syncing():
        raise HTTPException(status_code=409, detail="已有同步任务正在运行，请稍后")
    force = bool((body or {}).get("force", False))
    result = category_sync.sync_category_tree(session, force=force)
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("message", "同步失败"))
    return result


class MatchRequest(BaseModel):
    category: str = ""
    categoryPath: str = ""
    platform: str = "ozon"
    title: str = ""
    description: str = ""
    productId: str = ""
    images: list[str] = []


def _product_match_context(session: Session, product_id: str) -> dict[str, Any]:
    """按 productId 补齐完整商品字段（标题/描述/平台/主图/类目路径）。"""
    key = str(product_id or "").strip()
    if not key:
        return {}
    try:
        from ..catalog import service as catalog_service

        product = catalog_service.find_by_id(session, key)
    except Exception:  # noqa: BLE001 - 读取失败时回退请求体参数
        product = None
    if not product:
        return {}
    images = product.get("images") or []
    if not isinstance(images, list):
        images = []
    return {
        "category": str(product.get("categoryPath") or product.get("category") or "").strip(),
        "platform": str(product.get("platform") or "").strip(),
        "title": str(product.get("title") or "").strip(),
        "description": str(product.get("description") or "").strip(),
        "images": [str(url) for url in images if str(url or "").strip()][:4],
        "brand": str(product.get("brand") or "").strip(),
        "trustedCategory": str(product.get("categoryTrusted") or "").strip(),
    }


def _resolved_match_inputs(body: MatchRequest, session: Session) -> dict[str, Any]:
    ctx = _product_match_context(session, body.productId)
    category = (
        str(body.category or "").strip()
        or str(body.categoryPath or "").strip()
        or ctx.get("category", "")
    )
    platform = str(body.platform or "").strip() or ctx.get("platform", "") or "ozon"
    title = str(body.title or "").strip() or ctx.get("title", "")
    description = str(body.description or "").strip() or ctx.get("description", "")
    images = [str(url).strip() for url in (body.images or []) if str(url or "").strip()]
    if not images:
        images = list(ctx.get("images") or [])
    return {
        "category": category,
        "platform": platform,
        "title": title,
        "description": description,
        "images": images,
        "brand": ctx.get("brand", ""),
        "trusted_category": ctx.get("trustedCategory", ""),
    }


def _validated_match_response(
    session: Session, source_category: str, platform: str, result: dict[str, Any]
) -> dict[str, Any]:
    """业务层接受 + 双 ID 校验，通过后才写缓存；未通过返回 matched=false。"""
    result = dict(result or {})
    if not result.get("matched"):
        return result
    desc_id = result.get("description_category_id")
    type_id = result.get("type_id")
    validation = service.validate_category_pair(session, desc_id, type_id)
    pair_ok = validation.get("valid") or validation.get("code") == "category_db_empty"
    accepted = matcher.is_accepted_match(result, platform) and pair_ok
    if not accepted:
        reason = "类目 ID 对未通过本地类目库校验" if not pair_ok else (result.get("reason") or "类目匹配置信度不足")
        return {
            "matched": False,
            "confidence": result.get("confidence", "low"),
            "candidates": result.get("candidates") or [
                {
                    "description_category_id": desc_id,
                    "type_id": type_id,
                    "label": validation.get("label") or result.get("label", ""),
                }
            ],
            "reason": reason,
            "error_code": "invalid_candidate" if not pair_ok else "low_confidence",
            "needs_review": True,
            "_source": result.get("_source", "no_match"),
        }
    if validation.get("valid") and validation.get("label"):
        result["label"] = validation["label"]
    matcher.cache_accepted_result(session, source_category, platform, result)
    return result


@router.post("/match", summary="自动匹配 Ozon 类目（本地优先 + AI 兜底）")
def match_category_endpoint(body: MatchRequest, session: Session = Depends(get_session)) -> dict[str, Any]:
    # 老版采集编辑器在未填来源类目时也会调用本接口做兜底匹配（按标题推断），
    # 因此不再 400 拒绝：无来源类目时交给 matcher 走标题/关键词/AI。
    inputs = _resolved_match_inputs(body, session)
    result = matcher.match_category(
        session,
        source_category=inputs["category"],
        source_platform=inputs["platform"],
        title=inputs["title"],
        description=inputs["description"],
        use_ai=True,
        images=inputs["images"],
        trusted_category=inputs["trusted_category"],
        brand=inputs["brand"],
    )
    return _validated_match_response(
        session, inputs["category"], inputs["platform"], result
    )


@router.post("/ai-match", summary="强制 AI 重新匹配类目（共用清洗/候选/校验/AI 通道）")
def ai_match_category_endpoint(body: MatchRequest, session: Session = Depends(get_session)) -> dict[str, Any]:
    inputs = _resolved_match_inputs(body, session)
    try:
        tree = category_sync.get_category_tree_bilingual(session, use_cache=True)
    except OzonAPIError as exc:
        return {
            "matched": False,
            "candidates": [],
            "reason": f"加载类目树失败: {exc.message}",
            "error_code": "no_candidate",
            "retryable": True,
        }
    from .ai_matcher import ai_match_category

    result = ai_match_category(
        session,
        source_category=inputs["category"],
        title=inputs["title"],
        description=inputs["description"],
        tree=tree,
        images=inputs["images"],
        platform=inputs["platform"],
    )
    return _validated_match_response(
        session, inputs["category"], inputs["platform"], result
    )


@router.get("/search", summary="关键词搜索类目")
def search(
    keyword: str = "",
    limit: int = Query(default=20, le=100),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    keyword = keyword.strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="缺少 keyword 参数")
    rows = service.search_categories(session, keyword, limit=limit)
    return {"list": rows, "total": len(rows)}


@router.get("/attributes", summary="类目属性列表（本地库优先，缺失时从 Ozon API 拉取入库）")
def get_attributes(
    description_category_id: int | None = None,
    type_id: int | None = None,
    refresh: str = "0",
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    if not description_category_id or not type_id:
        raise HTTPException(status_code=400, detail="缺少 description_category_id 或 type_id 参数")
    force = refresh == "1"
    if not force:
        attrs = service.get_attributes_with_dict(session, description_category_id, type_id)
        if attrs:
            pending = _trigger_missing_dictionary_sync(
                session, description_category_id, type_id, attrs
            )
            payload: dict[str, Any] = {
                "list": _sorted_attrs(_filter_common_attrs(attrs)),
                "total": len(attrs),
            }
            if pending:
                payload["dict_syncing"] = pending
            return payload

    result = category_sync.sync_single_category_attributes(
        session, description_category_id, type_id, force=force
    )
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("message", "拉取属性失败"))
    attrs = service.get_attributes_with_dict(session, description_category_id, type_id)
    pending = _trigger_missing_dictionary_sync(session, description_category_id, type_id, attrs)
    payload = {
        "list": _sorted_attrs(_filter_common_attrs(attrs)),
        "total": len(attrs),
        "message": result.get("message"),
    }
    if pending:
        payload["dict_syncing"] = pending
    return payload


@router.get("/attribute-values", summary="属性字典值（本地库优先，缺失时后台 jobs 同步）")
def get_attribute_values(
    description_category_id: int | None = None,
    type_id: int | None = None,
    attribute_id: int | None = None,
    refresh: str = "0",
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    if not all([description_category_id, type_id, attribute_id]):
        raise HTTPException(status_code=400, detail="缺少必要参数")
    force = refresh == "1"

    attr = service.find_attribute(session, description_category_id, type_id, attribute_id)
    dictionary_id = (attr.dictionary_id or 0) if attr else 0

    if dictionary_id and not force:
        exact_values = service.find_dict_values(
            session,
            dictionary_id,
            type_id=type_id,
            description_category_id=description_category_id,
            allow_shared_fallback=False,
        )
        if exact_values:
            return {"list": exact_values, "total": len(exact_values), "syncing": False}
        # 精确上下文缺失但同 L2 其它 type 可能已有共享值：先回退返回，
        # 同时后台补同步当前上下文，既不阻塞 UI 也避免反复回退 Ozon API。
        shared_values = service.find_dict_values(
            session, dictionary_id, type_id=type_id, description_category_id=description_category_id
        )
        sync_key = f"{description_category_id}_{type_id}_{attribute_id}"
        category_sync.submit_attr_values_sync_job(
            sync_key, description_category_id, type_id, attribute_id, dictionary_id, force
        )
        if shared_values:
            return {
                "list": shared_values,
                "total": len(shared_values),
                "syncing": False,
                "shared_fallback": True,
            }
        return {"list": [], "total": 0, "syncing": True, "message": "字典值同步中，请稍后重试"}

    if dictionary_id:
        sync_key = f"{description_category_id}_{type_id}_{attribute_id}"
        category_sync.submit_attr_values_sync_job(
            sync_key, description_category_id, type_id, attribute_id, dictionary_id, force
        )
        return {"list": [], "total": 0, "syncing": True, "message": "字典值同步中，请稍后重试"}

    raise HTTPException(status_code=404, detail="该属性无字典（自由输入）或属性库未同步")


@router.get("/attribute-values/search", summary="在线搜索属性字典值（品牌等大字典）")
def search_attribute_values(
    description_category_id: int | None = None,
    type_id: int | None = None,
    attribute_id: int | None = None,
    query: str = "",
    lang: str = "ZH_HANS",
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    if not all([description_category_id, type_id, attribute_id]):
        raise HTTPException(status_code=400, detail="缺少必要参数")
    from ...shared import ozon_client

    try:
        full = ozon_client.get_attribute_values_full(
            description_category_id=description_category_id,
            type_id=type_id,
            attribute_id=attribute_id,
            language=lang,
        )
    except OzonAPIError as exc:
        raise HTTPException(status_code=exc.status_code or 500, detail=exc.message) from exc

    all_values = full.get("result", []) or []
    keyword = query.strip().lower()
    if not keyword:
        return {"list": all_values[:50], "total": len(all_values)}
    matched = [
        v for v in all_values
        if keyword in (v.get("value") or "").lower() or keyword in (v.get("info") or "").lower()
    ]
    return {"list": matched[:50], "total": len(matched)}


@router.post("/attribute-values/batch", summary="批量读取属性字典值（缺失项后台 jobs 同步）")
def batch_attribute_values(
    body: dict[str, Any], session: Session = Depends(get_session)
) -> dict[str, Any]:
    description_category_id = body.get("description_category_id")
    type_id = body.get("type_id")
    attribute_ids = body.get("attribute_ids") or []
    if not description_category_id or not type_id or not attribute_ids:
        raise HTTPException(status_code=400, detail="缺少必要参数")

    attrs = service.find_attributes_by_ids(session, description_category_id, type_id, attribute_ids)
    attrs_by_id = {int(attr.attribute_id): attr for attr in attrs}
    dictionary_ids = {
        int(attr.dictionary_id) for attr in attrs if int(attr.dictionary_id or 0) > 0
    }
    cached_by_dictionary = service.find_dict_values_by_ids(
        session, dictionary_ids, type_id=type_id, description_category_id=description_category_id
    )
    # 精确上下文缺失时，同 L2 其它 type 的共享字典值可先回退展示
    shared_by_dictionary: dict[int, list[dict[str, Any]]] = {}
    for dictionary_id in dictionary_ids - set(cached_by_dictionary):
        rows = service.find_dict_values(
            session, dictionary_id, type_id=type_id, description_category_id=description_category_id
        )
        if rows:
            shared_by_dictionary[dictionary_id] = rows

    results: dict[str, list[dict[str, Any]]] = {}
    pending: list[str] = []
    for raw_attr_id in attribute_ids:
        attr_id = int(raw_attr_id)
        attr = attrs_by_id.get(attr_id)
        dictionary_id = int(attr.dictionary_id or 0) if attr else 0
        cached = cached_by_dictionary.get(dictionary_id, []) if dictionary_id else []
        if dictionary_id and cached:
            results[str(attr_id)] = cached
        elif dictionary_id:
            sync_key = f"{description_category_id}_{type_id}_{attr_id}"
            category_sync.submit_attr_values_sync_job(
                sync_key, description_category_id, type_id, attr_id, dictionary_id, False
            )
            shared = shared_by_dictionary.get(dictionary_id) or []
            results[str(attr_id)] = shared
            if not shared:
                pending.append(str(attr_id))
        else:
            results[str(attr_id)] = []

    return {
        "values": results,
        "syncing": bool(pending),
        "pending": pending,
        "message": f"批量读取 {len(attribute_ids)} 个属性"
        + (f"，{len(pending)} 个正在同步" if pending else ""),
    }


@router.post("/attributes/sync/single", summary="同步单个类目的属性（阻塞）")
def attr_sync_single(body: dict[str, Any], session: Session = Depends(get_session)):
    desc_cat_id = body.get("description_category_id")
    type_id = body.get("type_id")
    force = bool(body.get("force", False))
    if not desc_cat_id or not type_id:
        raise HTTPException(status_code=400, detail="缺少 description_category_id 或 type_id")
    result = category_sync.sync_single_category_attributes(session, desc_cat_id, type_id, force=force)
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("message", "同步失败"))
    return result


# ===== 类目映射管理 =====


@router.get("/mappings", summary="动态映射列表 + 统计")
def list_mappings(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, le=200),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    entries = service.list_mappings(session, limit=500, offset=0)
    start = (page - 1) * page_size
    return {
        "entries": entries[start : start + page_size],
        "total": len(entries),
        "page": page,
        "page_size": page_size,
        "stats": service.mapping_stats(session),
    }


class MappingCreate(BaseModel):
    source_category: str = ""
    title: str = ""
    source_platform: str = "1688"
    description_category_id: int
    type_id: int
    label: str = ""
    confidence: str = "high"


@router.post("/mappings", summary="手动添加映射")
def add_mapping(body: MappingCreate, session: Session = Depends(get_session)) -> dict[str, Any]:
    pair = category_sync.validate_category_pair(
        session, body.description_category_id, body.type_id
    )
    if not pair.get("valid"):
        raise HTTPException(status_code=400, detail=pair.get("reason") or "Ozon category pair is invalid")
    label = body.label or pair.get("label", "")
    key = service.add_manual_mapping(
        session,
        body.source_category,
        body.title,
        body.description_category_id,
        body.type_id,
        label,
        body.confidence,
    )
    return {"key": key, "label": label}


@router.delete("/mappings", summary="删除一条映射")
def delete_mapping(body: dict[str, Any], session: Session = Depends(get_session)) -> dict[str, str]:
    deleted = service.delete_mapping(
        session, str(body.get("source_category") or ""), str(body.get("title") or "")
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到对应映射")
    return {"message": "映射删除成功"}


@router.post("/mappings/clear", summary="清空动态映射")
def clear_mappings(session: Session = Depends(get_session)) -> dict[str, str]:
    service.clear_mappings(session)
    return {"message": "已清空所有动态映射"}


@router.get("/mappings/stats", summary="动态映射统计")
def mapping_stats(session: Session = Depends(get_session)) -> dict[str, Any]:
    return service.mapping_stats(session)


@router.get("/mappings/promote-candidates", summary="可提升为通用映射的高命中候选")
def promote_candidates(
    min_hits: int = Query(default=5, ge=1),
    limit: int = Query(default=50, le=200),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    general = service.general_mappings_info()
    existing = {
        (m.get("description_category_id"), m.get("type_id"))
        for m in general.get("general_mappings") or []
    }
    candidates = service.promote_candidates(session, existing, min_hits=min_hits, limit=limit)
    return {
        "candidates": candidates,
        "total": len(candidates),
        "min_hits": min_hits,
        "existing_general_count": len(existing),
    }


@router.get("/mappings/general", summary="通用映射表信息")
def general_mappings() -> dict[str, Any]:
    return service.general_mappings_info()


# ===== 同步状态（只读；触发类接口待 Phase B Ozon API 客户端迁入） =====


@router.get("/sync/status", summary="类目库同步状态")
def sync_status(session: Session = Depends(get_session)) -> dict[str, Any]:
    return category_sync.get_sync_status(session)


@router.get("/sync/history", summary="同步历史")
def sync_history(
    limit: int = Query(default=10, le=50),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    rows = service.sync_log_recent(session, limit=limit)
    return {"list": rows, "total": len(rows)}


@router.post("/attributes/sync", summary="全量同步类目属性（后台 jobs）")
def attr_sync_all() -> dict[str, Any]:
    """首次部署时全量同步所有 L3 类目属性。老版对应 /api/categories/attributes/sync。"""
    return category_sync.submit_all_attributes_sync_job()


@router.get("/attributes/sync/status", summary="属性库同步状态")
def attr_sync_status(session: Session = Depends(get_session)) -> dict[str, Any]:
    progress = service.attr_progress_get(session)
    # 同时给出前端友好的 {done,total}，前端进度条不依赖内部列名
    if progress:
        progress = {
            **progress,
            "done": int(progress.get("synced_count") or 0),
            "total": int(progress.get("total_type_ids") or 0),
        }
    return {
        "is_syncing": service.attr_progress_is_running(session),
        "attr_count": service.attribute_count(session),
        "synced_type_count": service.attribute_type_count(session),
        "dict_value_count": service.dict_value_count(session),
        "progress": progress,
    }
