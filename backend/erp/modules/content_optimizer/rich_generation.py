"""Shared pure rich-content generation pipeline.

Used by both the online optimizer draft flow and the catalog (collect box) AI
enrichment flow.  The caller owns persistence, existing-document locking and
response shaping; this module only selects original images, delivers them to
the model, builds the paired/text request, calls the configured AI service,
parses/validates the reply and builds the Ozon V03 document.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from . import media_plan, product_context, rich_content_ai

RICH_FLAG_KEYS = (
    "optimizeTitle", "optimizeDescription", "optimizeAttributes", "optimizeRichContent",
    "optimizeImages", "completeImageSet", "generateVideo", "skipOptimized",
)


class RichGenerationError(ValueError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def normalized_rich_flags(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = raw or {}
    flags: dict[str, Any] = {key: bool(raw.get(key)) for key in RICH_FLAG_KEYS}
    flags["optimizeRichContent"] = True
    if (flags["optimizeImages"] or flags["completeImageSet"]) and raw.get("retouchTemplateId"):
        flags["retouchTemplateId"] = raw.get("retouchTemplateId")
    return flags


def model_meta(meta: dict[str, Any] | None, model_status: dict[str, Any] | None, purpose: str,
               delivered: list[dict[str, Any]], degrade_reason: str = "",
               fallback_calls: int = 0) -> dict[str, Any]:
    meta = dict(meta or {})
    cfg = (model_status or {}).get(purpose) or {}
    return {
        "provider": str(meta.get("provider") or cfg.get("resolved_provider") or cfg.get("provider") or ""),
        "model": str(meta.get("model") or cfg.get("model") or ""),
        "protocol": str(meta.get("protocol") or cfg.get("api_protocol") or ""),
        "usage": meta.get("usage") if isinstance(meta.get("usage"), dict) else {},
        "maxTokens": meta.get("max_tokens"),
        "promptVersion": str(meta.get("prompt_version") or ("paired_v1" if delivered else "text_only")),
        "actualImageCount": len(delivered or []),
        "degradeReason": str(meta.get("degrade_reason") or degrade_reason or ""),
        "fallbackCalls": int(fallback_calls or 0),
    }


def _default_call_ai(content_type: str, text: str, params: dict[str, Any] | None = None) -> str:
    from ...shared import ai_service

    return ai_service.generate(content_type, text, {"purpose": "text", **(params or {})})


def generate_rich_material(*, data: dict[str, Any], gallery: list[str] | None = None,
                           source: dict[str, Any] | None = None,
                           model_status: dict[str, Any] | None = None,
                           layout: str | None = None,
                           flags: dict[str, Any] | None = None,
                           image_filters: list[Any] | None = None,
                           allow_text_only: bool = False,
                           select_images: Callable[..., dict[str, Any]] | None = None,
                           call_ai: Callable[..., str] | None = None,
                           url_validator: Callable[[str], bool] | None = None,
                           extra_warnings: list[str] | None = None,
                           text_only: bool = False,
                           max_images: int = 4,
                           prompt_hint: str = "") -> dict[str, Any]:
    """Select images → deliver → call AI → parse/validate → build V03 document.

    ``allow_text_only`` lets a caller degrade to a text-only document when no
    usable original image exists (the online draft flow keeps the strict
    behaviour and raises instead).  ``url_validator`` is forwarded to image
    delivery so collector callers can enforce their own public-URL policy.

    ``text_only=True`` skips image selection/delivery entirely and never calls
    the vision model (used by the pure-text template); ``max_images`` (1–8) caps
    selected/delivered images and paired blocks; ``prompt_hint`` is injected as
    a subordinate style hint that cannot override V03/Russian/safety rules.
    """
    from ...shared import ai_service
    from ..rich_content.service import RichContentError

    snapshot = data["attr_info"]
    info = data["info"]
    if gallery is None:
        gallery = media_plan.gallery_urls(snapshot, info)
    all_attrs = list(data.get("attrs") or []) + media_plan.complex_fields(snapshot)
    model_status = model_status or {}
    max_images = max(1, min(int(max_images or 4), 8))
    max_blocks = 4 if text_only else max_images
    style_hint = " ".join(str(prompt_hint or "").split())[:300]
    if text_only:
        selection: dict[str, Any] = {
            "selected": [], "skipped": [], "targetCount": 0, "validCount": 0,
            "manualReview": False, "needsManualReview": False, "notes": [],
            "imageSource": "none", "fallbackNote": "",
        }
        selected: list[dict[str, Any]] = []
    else:
        selector = select_images or product_context.select_original_images
        selection = selector(info, all_attrs, list(gallery or []), max_images=max_images)
        selected = list(selection["selected"])
    if image_filters and not text_only:
        wanted = [str(value).strip() for value in image_filters if str(value).strip()]
        if wanted:
            by_key: dict[str, dict[str, Any]] = {}
            for row in selected:
                by_key[row["url"]] = row
                by_key[row["image_id"]] = row
                by_key[row["id"]] = row
                by_key[str(row["index"])] = row
            filtered: list[dict[str, Any]] = []
            bad: list[str] = []
            for key in wanted:
                row = by_key.get(key)
                if row is None:
                    bad.append(key)
                elif row not in filtered:
                    filtered.append(row)
            if bad:
                raise RichGenerationError("imageIds 不属于当前 SKU 的有效原图集合：" + ", ".join(bad[:3]), 422)
            selected = filtered
            selection = {**selection, "selected": selected, "validCount": len(selected),
                         "manualReview": 1 <= len(selected) <= 2}
    if not selected and not allow_text_only:
        note = (selection.get("notes") or ["缺少可用商品原图，请补充清晰原图后再生成图文。"])[0]
        raise RichGenerationError(note, 422)
    delivered: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    degrade_reason = ""
    if text_only:
        pass
    elif selected and product_context.configured(model_status.get("vision")):
        delivery_kwargs: dict[str, Any] = {
            "limit": max_images, "max_limit": max_images,
            "allow_remote_fallback": False, "use_thumbnails": True,
        }
        if url_validator is not None:
            delivery_kwargs["url_validator"] = url_validator
        delivery = ai_service.deliver_images([row["url"] for row in selected], **delivery_kwargs)
        delivered = list(delivery["delivered"])
        parts = list(delivery["parts"])
        excluded = list(delivery["excluded"])
        if not delivered:
            degrade_reason = "image_delivery_failed"
    elif selected:
        degrade_reason = "vision_not_configured"
    else:
        degrade_reason = "no_original_images"
    purpose = "vision" if delivered else "text"
    if not product_context.configured(model_status.get(purpose)):
        raise RichGenerationError("未配置可用的文本模型（或读图模型），无法生成富内容草稿。", 422)
    source = source or {}
    basis = product_context.fact_basis(data, source)
    active_flags = normalized_rich_flags(flags)
    outputs = {"rich_blocks": {"minBlocks": 1, "maxBlocks": max_blocks}}

    def build_request(active_delivered: list[dict[str, Any]]) -> dict[str, Any]:
        request_outputs = {
            "rich_blocks": {
                **outputs["rich_blocks"],
                "format": "paired_v1" if active_delivered else "text_only",
            },
        }
        request = product_context.request(data, source, {}, active_flags, request_outputs, list(gallery or []))
        request["outputs"] = request_outputs
        request["fact_basis"] = basis
        if style_hint:
            request["style_hint"] = style_hint
        request["product_info"]["vision_image_count"] = len(active_delivered)
        request["product_info"]["attached_images"] = [
            {"image_id": row.get("image_id"), "index": row.get("index")} for row in active_delivered
        ]
        return request

    ai_call = call_ai or _default_call_ai
    current_delivered = list(delivered)
    current_parts = list(parts)
    used_meta: dict[str, Any] = {}
    reply: dict[str, Any] = {}
    fallback_calls = 0
    for attempt in range(2):
        request = build_request(current_delivered)
        params: dict[str, Any] = {
            "purpose": purpose if attempt == 0 else "text", "language": "ru",
            "max_tokens": 2200 if (current_delivered and attempt == 0) else 1400,
        }
        if current_delivered and attempt == 0:
            params.update({
                "image_urls": [row["originalUrl"] for row in current_delivered],
                "image_parts": current_parts, "delivered_images": current_delivered,
                "excluded_images": excluded, "output_protocol": "paired_v1",
            })
        try:
            if hasattr(ai_service, "_reset_meta"):
                ai_service._reset_meta()
            raw_text = ai_call("product_optimization", json.dumps(request, ensure_ascii=False), params)
        except (RuntimeError, OSError, ValueError) as exc:
            if attempt == 0 and current_delivered and product_context.configured(model_status.get("text")):
                # Read-image model unavailable/erroring (e.g. model_not_found/503):
                # degrade to a text-only V03 draft with the configured text model.
                fallback_calls = 1
                degrade_reason = "vision_call_failed_text_fallback"
                current_delivered = []
                current_parts = []
                purpose = "text"
                continue
            raise RichGenerationError(f"富内容模型调用失败：{exc}", 502) from exc
        if hasattr(ai_service, "consume_generation_meta"):
            meta = ai_service.consume_generation_meta()
            if isinstance(meta, dict) and meta:
                used_meta.update(meta)
        try:
            reply = product_context.parse(raw_text)
        except ValueError as exc:
            if attempt == 0 and current_delivered:
                if not product_context.configured(model_status.get("text")):
                    raise RichGenerationError("读图模型返回无效 JSON，且未配置文本降级模型。", 502) from exc
                fallback_calls = 1
                degrade_reason = "vision_parse_failed_text_fallback"
                current_delivered = []
                current_parts = []
                purpose = "text"
                continue
            raise RichGenerationError(f"富内容模型未返回有效 JSON：{exc}", 502) from exc
        break
    delivered = current_delivered
    parts = current_parts
    try:
        if delivered:
            parsed = product_context.parse_paired_rich_blocks(
                reply.get("rich_blocks"), delivered, basis, omitted=reply.get("omitted"),
                max_blocks=max_blocks)
            blocks, omitted = parsed["blocks"], parsed["omitted"]
            requested_layout = str(layout or "").strip().lower()
            layout_use = requested_layout if requested_layout in ("chess", "roll") else "chess"
        else:
            blocks = product_context.parse_text_rich_blocks(
                reply.get("rich_blocks"), basis, max_blocks=max_blocks)
            omitted = []
            layout_use = "text"
        document = rich_content_ai.build_paired_rich_content(
            blocks, delivered, meta={"layout": layout_use, "maxBlocks": max_blocks})
    except (ValueError, RichContentError) as exc:
        raise RichGenerationError(f"富内容校验未通过：{exc}", 422) from exc
    meta_final = model_meta(used_meta, model_status, purpose, delivered, degrade_reason, fallback_calls)
    validation_warnings = list(selection.get("notes") or [])
    validation_warnings.extend(str(item) for item in (extra_warnings or []) if str(item).strip())
    if degrade_reason:
        validation_warnings.append(f"视觉降级：{degrade_reason}")
    if any(not block.get("image_id") for block in blocks) and delivered:
        validation_warnings.append("部分已送达图片被模型省略，未进入图文块。")
    selected = list(selection.get("selected") or [])
    return {
        "document": document, "blocks": blocks, "omitted": omitted,
        "delivered": delivered, "excluded": excluded, "selection": selection,
        "layout": layout_use, "model": meta_final, "warnings": validation_warnings,
        "degradeReason": degrade_reason, "fallbackCalls": fallback_calls,
        "purpose": purpose, "gallery": list(gallery or []), "basis": basis,
        "templateMode": "text_only" if text_only else "image_text",
    }
