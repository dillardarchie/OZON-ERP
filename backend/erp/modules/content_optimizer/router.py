"""Content optimization APIs: preflight, single product, durable batch and history."""
from __future__ import annotations

import shutil
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ...core.database import get_session
from ...shared.ozon_client import OzonAPIError
from ..online_products import attribute_edits, service as op_service
from . import attribute_review, autofill, batch, media_plan, service

router = APIRouter(tags=["content-optimizer"])


class CheckBody(BaseModel):
    previewAttributes: bool = False
    ids: list[int] = Field(default_factory=list)
    skus: list[str] = Field(default_factory=list)


class OptimizeBody(BaseModel):
    id: int
    flags: dict[str, Any] = Field(default_factory=dict)


# 批量上限：ids/skus/filter 解析后的商品数上限。超过直接 400 拒绝，不静默截断，
# 前端按批（≤上限）串行调用 startBatch 并统一轮询（方案 v2 M7）。
MAX_BATCH_ITEMS = 1000


class BatchFilter(BaseModel):
    """按筛选条件全选：字段名与在线商品列表 GET 参数同名同义。"""

    status: str | None = None
    group: str | None = None
    rating: str | None = None
    store: str | None = None
    storeId: str | None = None
    keyword: str | None = None


class BatchBody(BaseModel):
    ids: list[int] = Field(default_factory=list)
    skus: list[str] = Field(default_factory=list)
    flags: dict[str, Any] = Field(default_factory=dict)
    # 与 ids/skus 并存：三者同时传时按 ids+skus ∪ filter 解析后去重。
    filter: BatchFilter | None = None


def _probe_local_capabilities() -> tuple[dict[str, Any], dict[str, str]]:
    """探测本地图片/视频能力，让就绪状态反映真实依赖，而不是硬编码值。"""
    states: dict[str, Any] = {}
    details: dict[str, str] = {}
    try:
        from ...capabilities.image_generation.port import image_generation_port
        health = image_generation_port.probe()
        states["image_generation"], details["image_generation"] = health.state, health.detail or ""
    except Exception as exc:  # pragma: no cover - 依赖缺失路径
        states["image_generation"], details["image_generation"] = "unavailable", f"{type(exc).__name__}: {exc}"
    try:
        from ...capabilities.image_process.port import image_process_port
        health = image_process_port.probe()
        states["image_processing"], details["image_processing"] = health.state, health.detail or ""
    except Exception as exc:  # pragma: no cover - 依赖缺失路径
        states["image_processing"], details["image_processing"] = "unavailable", f"{type(exc).__name__}: {exc}"
    ffmpeg = shutil.which("ffmpeg")
    states["video"] = "ready" if ffmpeg else "unavailable"
    details["video"] = ffmpeg or "未找到 ffmpeg 可执行文件。"
    return states, details


def _resolve_items(session: Session, ids: list[int], skus: list[str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if ids:
        for item_id in dict.fromkeys(ids):
            item = op_service.find_by_id(session, item_id)
            if item:
                items.append(item)
    if skus:
        products, _ = op_service.find_all(session, page=1, page_size=100000)
        wanted = {str(s) for s in skus}
        items.extend(p for p in products if str(p.get("sku") or "") in wanted)
    unique: dict[int, dict[str, Any]] = {}
    for item in items:
        unique[int(item["id"])] = item
    return list(unique.values())


def _resolve_filter_items(session: Session, flt: BatchFilter | None) -> list[dict[str, Any]]:
    """filter → 商品集合：分页拉取（500/页）而不是一次全表，直到取满 total 或上限。

    超过 MAX_BATCH_ITEMS 时抛 ValueError 由调用方转 400——明确拒绝，不静默截断。
    """
    if flt is None:
        return []
    filters = {
        k: v for k, v in (
            ("status", flt.status), ("group", flt.group), ("rating", flt.rating),
            ("store", flt.store), ("storeId", flt.storeId),
        ) if v not in (None, "")
    }
    keyword = flt.keyword or ""
    page, page_size = 1, 500
    collected: list[dict[str, Any]] = []
    while True:
        rows, total = op_service.find_all(
            session, filters=filters, page=page, page_size=page_size, keyword=keyword,
        )
        collected.extend(rows)
        if len(collected) > MAX_BATCH_ITEMS:
            raise ValueError(f"筛选结果超过单次批量上限 {MAX_BATCH_ITEMS} 条，请缩小筛选范围或前端自动分批（每批 ≤{MAX_BATCH_ITEMS}）。")
        if not rows or len(collected) >= total:
            break
        page += 1
    return collected


def _resolve_batch_items(
    session: Session, body: BatchBody,
) -> list[dict[str, Any]]:
    """ids + skus + filter 并集去重；超上限直接报错（绝不悄悄截断）。"""
    items = _resolve_items(session, body.ids, body.skus)
    seen = {int(item["id"]) for item in items}
    for item in _resolve_filter_items(session, body.filter):
        if int(item["id"]) not in seen:
            seen.add(int(item["id"]))
            items.append(item)
    if len(items) > MAX_BATCH_ITEMS:
        raise ValueError(f"单次批量上限 {MAX_BATCH_ITEMS} 条，请缩小范围或前端自动分批（每批 ≤{MAX_BATCH_ITEMS}）。")
    return items


def _readiness_checks(session: Session, items: list[dict[str, Any]], flags: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    normalized = service.normalize_flags(flags)
    selected = any(normalized[key] for key in service.VALID_FLAGS if key != "skipOptimized")
    checks.append({"key": "selection", "label": "优化内容已选择", "ok": selected,
                   "required": True, "message": "至少勾选一个优化项目。" if not selected else "已选择优化项目。"})
    tables_ok = batch.has_database_tables(session)
    checks.append({"key": "optimizer_tables", "label": "优化记录数据库表", "ok": tables_ok,
                   "required": True, "message": "表已就绪。" if tables_ok else "优化记录或进度表结构未就绪；请先运行 GeekOzon Alembic 迁移。"})
    ids = [int(item.get("id") or 0) for item in items]
    checks.append({"key": "products", "label": "所选在线商品", "ok": bool(items), "required": True,
                   "message": f"已解析 {len(items)} 个商品。" if items else "未找到有效在线商品。"})
    needs_ozon = bool(items and selected)
    stores_ok = True
    store_messages: list[str] = []
    if needs_ozon:
        for item in items:
            try:
                client_id, api_key, _, _ = op_service.get_store_info(session, item.get("storeId"))
                if not client_id or not api_key:
                    stores_ok = False
                    store_messages.append(f"{item.get('sku') or item.get('id')}: 店铺未配置 Ozon Client ID/API Key")
            except Exception as exc:
                stores_ok = False
                store_messages.append(f"{item.get('sku') or item.get('id')}: {type(exc).__name__}")
    checks.append({"key": "ozon_store", "label": "Ozon 店铺凭证", "ok": stores_ok,
                   "required": needs_ozon, "message": "; ".join(store_messages) if store_messages else "所选商品对应店铺已配置 Ozon API 凭证。"})
    purpose_summary: dict[str, Any] = {}
    try:
        from ...shared.ai_config import get_purposes_summary
        purpose_summary = get_purposes_summary()
    except Exception as exc:
        purpose_summary = {}
        checks.append({"key": "ai_config", "label": "AI 用途配置", "ok": False, "required": False,
                       "message": f"读取模型用途配置失败：{type(exc).__name__}"})
    needs_text = any(normalized[k] for k in ("optimizeTitle", "optimizeDescription", "optimizeRichContent"))
    text_cfg = purpose_summary.get("text") or {}
    text_ok = bool(text_cfg.get("enabled") and text_cfg.get("has_key") and text_cfg.get("model"))
    checks.append({"key": "text_model", "label": "文案生成模型", "ok": text_ok,
                   "required": needs_text and not normalized["optimizeAttributes"] and not any(normalized[k] for k in ("optimizeImages", "completeImageSet", "generateVideo")), "message": f"{text_cfg.get('resolved_provider') or '未配置'} / {text_cfg.get('model') or '未配置'}" if text_ok else "未配置可用的文本模型或 API Key。"})
    vision_cfg = purpose_summary.get("vision") or {}
    vision_ok = bool(vision_cfg.get("enabled") and vision_cfg.get("has_key") and vision_cfg.get("model"))
    checks.append({"key": "vision_model", "label": "商品读图（可选）", "ok": vision_ok, "required": False,
                   "message": "已指定读图模型，有可用 Ozon 原图时一并分析。" if vision_ok else "未指定读图模型，使用商品文本和属性资料；无需生图模型。"})
    local_states, local_details = _probe_local_capabilities()
    capabilities: dict[str, Any] = {"text": text_cfg, "vision": vision_cfg, **local_states}
    basic = bool(normalized["optimizeAttributes"] or (needs_text and text_ok))
    retouch = normalized["optimizeImages"]
    ai_set = normalized["completeImageSet"]
    video = normalized["generateVideo"]
    if retouch or ai_set or video:
        from ..media import images as images_service
        hosting_ok = images_service.has_public_hosting()
        capabilities["media_hosting"] = "ready" if hosting_ok else "unconfigured"
        checks.append({"key": "media_hosting", "label": "Ozon 可访问的素材直链", "ok": hosting_ok,
                       "required": not basic,
                       "message": "已配置公网素材托管；以实际回读为准。" if hosting_ok else
                       "缺少素材托管：请配置七牛云或公开可访问的 IMAGE_BASE_URL。补图和视频将不可用。"})
        proc_ok = local_states["image_processing"] == "ready"
        image_ok = local_states["image_generation"] == "ready"
        video_ok = local_states["video"] == "ready"
        template_ok = True
        if retouch:
            try:
                _, template = media_plan.template_options(session, normalized.get("retouchTemplateId", 0))
            except ValueError as exc:
                template, template_ok = str(exc), False
            checks.append({"key": "retouch_template", "label": "补图模板（4–7 张）", "ok": template_ok,
                           "required": True, "message": template})
        executable = hosting_ok and ((proc_ok and (retouch or (ai_set and image_ok))) or (video and video_ok))
        if retouch or ai_set:
            checks.append({"key": "image_processing", "label": "本地图片处理", "ok": proc_ok,
                           "required": not basic and not (video and video_ok),
                           "message": local_details["image_processing"] or "本地图片处理。"})
        if ai_set:
            checks.append({"key": "image_generation", "label": "少图套图：生图模型", "ok": image_ok,
                           "required": not basic and not (retouch and proc_ok) and not (video and video_ok),
                           "message": "已配置生图用途；使用同款原图调用图片编辑接口，未发起付费探测。" if image_ok
                           else "未配置生图用途，仅影响 1–3 张套图。"})
        if video:
            checks.append({"key": "ffmpeg", "label": "幻灯片视频依赖", "ok": video_ok,
                           "required": not basic and not (proc_ok and (retouch or (ai_set and image_ok))),
                           "message": local_details["video"]})
        if not basic and not executable and all(check["ok"] for check in checks if check["required"]):
            checks.append({"key": "executable_mode", "label": "所选项目至少一项可运行", "ok": False,
                           "required": True, "message": "所选项目的依赖未就绪。"})
    ready = all(check["ok"] for check in checks if check["required"])
    return checks, {"ready": ready, "checks": checks, "capabilities": capabilities, "resolvedIds": ids}


@router.get("/api/content-optimizer/readiness", summary="内容优化依赖就绪情况")
def readiness(session: Session = Depends(get_session)) -> dict[str, Any]:
    checks, result = _readiness_checks(session, [], {})
    # Standalone readiness reports infrastructure/configuration but does not require a product selection.
    result["ready"] = all(check["ok"] for check in checks if check["required"] and check["key"] != "selection" and check["key"] != "products")
    result["checks"] = [check for check in checks if check["key"] not in ("selection", "products", "ozon_store")]
    return result


@router.post("/api/content-optimizer/preflight", summary="启动前检查（不消耗 AI）")
def preflight(body: BatchBody, session: Session = Depends(get_session)) -> dict[str, Any]:
    if not body.ids and not body.skus and body.filter is None:
        checks, result = _readiness_checks(session, [], body.flags)
        return result
    try:
        items = _resolve_batch_items(session, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    checks, result = _readiness_checks(session, items, body.flags)
    # 仅当调用方显式传了 ids/skus 时才做“全部命中”校验；filter 结果本来就是库内集合。
    requested = len(set(body.ids)) + len(set(body.skus))
    if requested and len(items) < requested:
        result["checks"].append({"key": "all_products_found", "label": "商品选择有效", "ok": False,
                                 "required": True, "message": "部分所选商品已不存在，请刷新列表后重试。"})
        result["ready"] = False
    return result


@router.post("/api/content-optimizer/check", summary="评分体检（零 AI 成本）")
def check(body: CheckBody, session: Session = Depends(get_session)) -> dict[str, Any]:
    if not body.ids and not body.skus:
        raise HTTPException(400, "ids 或 skus 至少传一个")
    items = _resolve_items(session, body.ids, body.skus)
    if not items:
        raise HTTPException(404, "未找到指定商品")
    if body.previewAttributes and len(items) > 5:
        raise HTTPException(400, "一次最多预览 5 件商品的属性补全。")
    return {"items": service.check_batch(session, items, preview_attributes=body.previewAttributes)}


@router.post("/api/content-optimizer/optimize-one", summary="单商品优化（体检→AI→回写）")
def optimize_one(body: OptimizeBody, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = op_service.find_by_id(session, body.id)
    if not item:
        raise HTTPException(404, "在线商品不存在")
    result = service.optimize_one(session, item, body.flags)
    session.commit()
    return result


@router.post("/api/content-optimizer/batch", summary="批量优化（持久化后台编排）")
def start_batch(body: BatchBody, session: Session = Depends(get_session)) -> dict[str, Any]:
    if not body.ids and not body.skus and body.filter is None:
        raise HTTPException(400, "ids、skus 或 filter 至少传一个")
    try:
        items = _resolve_batch_items(session, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not items:
        raise HTTPException(404, "未找到指定商品")
    checks, result = _readiness_checks(session, items, body.flags)
    if not result["ready"]:
        raise HTTPException(409, detail={"message": "优化前置条件未就绪", "checks": checks})
    from sqlalchemy.orm import sessionmaker as _sessionmaker
    factory = _sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    return batch.start_batch(factory, items, body.flags)


class AiImageSetBody(BaseModel):
    """编辑器「AI 一键生成套图」：单商品 id，或后端内部复用的 ids/skus。"""

    id: int | None = None
    ids: list[int] = Field(default_factory=list)
    skus: list[str] = Field(default_factory=list)
    templateId: int = 0


def _default_watermark_template_id(session: Session) -> int:
    from ..media.models import WatermarkTemplate

    row = (
        session.query(WatermarkTemplate)
        .order_by(WatermarkTemplate.is_default.desc(), WatermarkTemplate.id.asc())
        .first()
    )
    return int(row.id) if row else 0


@router.post("/api/content-optimizer/ai-image-set", summary="AI 一键生成套图（单商品/批量）")
def ai_image_set(body: AiImageSetBody, session: Session = Depends(get_session)) -> dict[str, Any]:
    # 与 /batch 同口径：id/ids/skus(filter 后置兼容)；统一走 _resolve_batch_items 保证上限/去重一致。
    ids = list(body.ids)
    if body.id is not None:
        ids.append(body.id)
    _batch_body = BatchBody(ids=ids, skus=list(body.skus))  # type: ignore[arg-type]
    if not ids and not body.skus:
        raise HTTPException(400, "id、ids 或 skus 至少传一个")
    try:
        items = _resolve_batch_items(session, _batch_body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not items:
        raise HTTPException(404, "未找到指定商品")
    template_id = body.templateId or _default_watermark_template_id(session)
    flags: dict[str, Any] = {"optimizeImages": True, "completeImageSet": True}
    if template_id:
        flags["retouchTemplateId"] = template_id
    checks, result = _readiness_checks(session, items, flags)
    if not result["ready"]:
        raise HTTPException(409, detail={"message": "套图生成前置条件未就绪", "checks": checks})
    from sqlalchemy.orm import sessionmaker as _sessionmaker
    factory = _sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    started = batch.start_batch(factory, items, flags)
    started["templateId"] = template_id
    return started


@router.get("/api/content-optimizer/batch/progress/{group_id}", summary="批量进度")
def batch_progress(group_id: str, session: Session = Depends(get_session)) -> dict[str, Any]:
    state = batch.progress(group_id, session)
    if not state:
        raise HTTPException(404, "任务组不存在")
    return state


@router.post("/api/content-optimizer/batch/cancel/{group_id}", summary="取消批量任务")
def batch_cancel(group_id: str, session: Session = Depends(get_session)) -> dict[str, Any]:
    if not batch.cancel(group_id, session):
        raise HTTPException(404, "任务组不存在或已结束")
    return {"message": "已请求取消（当前商品完成后停止）"}


@router.get("/api/content-optimizer/history", summary="优化历史")
def history(skus: str = "", limit: int = 200, session: Session = Depends(get_session)) -> dict[str, Any]:
    sku_list = [s.strip() for s in skus.split(",") if s.strip()] if skus else None
    return {"items": service.list_history(session, sku_list, limit)}


@router.post("/api/content-optimizer/history/{record_id}/refresh", summary="查询 Ozon 任务与内容评级（不重提商品）")
def refresh_history(record_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        row = service.refresh_history_record(session, record_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OzonAPIError as exc:
        raise HTTPException(502, "Ozon 查询暂未成功，请稍后刷新。") from exc
    if row is None:
        raise HTTPException(404, "优化记录不存在")
    return row


@router.get("/api/content-optimizer/history/{record_id}/attribute-review/{field_id}", summary="核对待补属性与当前线上值")
def preview_attribute_review(record_id: int, field_id: int, response: Response,
                             session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return attribute_review.preview(session, record_id, field_id)
    except attribute_edits.AttributeEditError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except OzonAPIError as exc:
        raise HTTPException(502, "读取 Ozon 线上属性失败，请稍后重试。") from exc


@router.post("/api/content-optimizer/history/{record_id}/attribute-review/{field_id}", summary="人工确认补填一项缺失属性")
def confirm_attribute_review(record_id: int, field_id: int, body: attribute_review.Confirmation,
                             session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return attribute_review.confirm(session, record_id, field_id, body)
    except attribute_edits.AttributeEditError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except OzonAPIError as exc:
        raise HTTPException(502, "Ozon 暂未返回所需属性数据，请重新读取。") from exc


class MaterialAttribute(BaseModel):
    name: str
    values: list[str] = Field(default_factory=list)


class MaterialsBody(BaseModel):
    """卖家资料包：文案与「属性名: 值」事实，全部可选。"""
    title: str = ""
    description: str = ""
    notes: str = ""
    attributes: list[MaterialAttribute] = Field(default_factory=list)


class AutofillBody(BaseModel):
    id: int
    materials: MaterialsBody
    dryRun: bool = False


class AutofillBatchItem(BaseModel):
    id: int
    materials: MaterialsBody
    dryRun: bool = False


class AutofillBatchBody(BaseModel):
    items: list[AutofillBatchItem] = Field(default_factory=list)


def _material_dict(body: MaterialsBody) -> dict[str, Any]:
    return {
        "title": body.title,
        "description": body.description,
        "notes": body.notes,
        "attributes": [{"name": row.name, "values": row.values} for row in body.attributes],
    }


def _find_item(session: Session, item_id: int) -> dict[str, Any]:
    item = op_service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(404, "在线商品不存在")
    return item


@router.post("/api/content-optimizer/autofill/preview", summary="资料包预演：哪些属性会被自动填写")
def autofill_preview(body: AutofillBody, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = _find_item(session, body.id)
    try:
        return autofill.preview(session, item, _material_dict(body.materials))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OzonAPIError as exc:
        raise HTTPException(502, "读取 Ozon 商品或类目失败，请稍后重试。") from exc


@router.post("/api/content-optimizer/autofill/apply", summary="按资料包自动填写并提交属性")
def autofill_apply(body: AutofillBody, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = _find_item(session, body.id)
    try:
        return autofill.apply_one(session, item, _material_dict(body.materials), dry_run=body.dryRun)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OzonAPIError as exc:
        raise HTTPException(502, "Ozon 写入未确认，请到优化历史刷新回读。") from exc


@router.post("/api/content-optimizer/autofill/batch",
             summary=f"批量自动填写（单次最多 {autofill.MAX_BATCH} 个商品）")
def autofill_batch(body: AutofillBatchBody, session: Session = Depends(get_session)) -> dict[str, Any]:
    if not body.items:
        raise HTTPException(400, "至少传一个商品。")
    if len(body.items) > autofill.MAX_BATCH:
        raise HTTPException(400, f"一次最多 {autofill.MAX_BATCH} 个商品，请分批提交。")
    entries = [{"item": _find_item(session, row.id), "materials": _material_dict(row.materials),
                "dryRun": row.dryRun} for row in body.items]
    return {"items": autofill.apply_many(session, entries)}


# ---------------------------------------------------------------- 评分内核（scoring）
from .scoring.router import router as scoring_router  # noqa: E402

router.include_router(scoring_router)


# ---------------------------------------------------------------- draft workflow (append-only)
class DraftCreateBody(BaseModel):
    """Generate a reviewable rich-content draft without touching the live card."""

    id: int | None = None
    itemId: int | None = None
    actions: list[str] | dict[str, Any] = Field(default_factory=lambda: ["rich_content"])
    imageIds: list[Any] = Field(default_factory=list)
    budget: dict[str, Any] | None = None
    requestId: str = ""
    overwriteExisting: bool = False
    baseDraftId: int | None = None
    layout: str | None = None


class DraftConfirmBody(BaseModel):
    """Confirm an exact draft version; requestId makes the single import idempotent."""

    version: int
    contentHash: str
    requestId: str
    overwriteExisting: bool = False
    reviewedBy: str = ""


@router.post("/api/content-optimizer/drafts", summary="生成富内容草稿（不写线上 11254）")
def create_rich_draft(body: DraftCreateBody, session: Session = Depends(get_session)) -> dict[str, Any]:
    item_id = body.id if body.id is not None else body.itemId
    if item_id is None:
        raise HTTPException(422, "缺少在线商品 id。")
    if body.budget is not None:
        if not isinstance(body.budget, dict):
            raise HTTPException(422, "budget 格式不正确。")
        for key in ("maxImages", "maxCalls"):
            value = body.budget.get(key)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                raise HTTPException(422, f"预算 {key} 至少为 1。")
        max_images = body.budget.get("maxImages")
        if isinstance(max_images, int) and len(body.imageIds) > max_images:
            raise HTTPException(422, "所选图片数超过本次预算 maxImages。")
    try:
        return service.create_rich_draft(
            session, int(item_id), body.actions, image_ids=body.imageIds,
            request_id=body.requestId, overwrite_existing=body.overwriteExisting,
            base_draft_id=body.baseDraftId, layout=body.layout,
        )
    except service.DraftError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except OzonAPIError as exc:
        raise HTTPException(502, exc.message) from exc


@router.get("/api/content-optimizer/drafts/{draft_id}", summary="读取草稿预览、差异与校验结果")
def get_rich_draft(draft_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return service.get_draft_detail(session, draft_id)
    except service.DraftError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except OzonAPIError as exc:
        raise HTTPException(502, exc.message) from exc


@router.post("/api/content-optimizer/drafts/{draft_id}/confirm",
             summary="人工确认草稿并单次提交 11254（版本+哈希+requestId 幂等）")
def confirm_rich_draft(draft_id: int, body: DraftConfirmBody,
                       session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return service.confirm_draft(
            session, draft_id, version=body.version, content_hash=body.contentHash,
            request_id=body.requestId, overwrite_existing=body.overwriteExisting,
            reviewed_by=body.reviewedBy,
        )
    except service.DraftError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except OzonAPIError as exc:
        raise HTTPException(502, exc.message) from exc
