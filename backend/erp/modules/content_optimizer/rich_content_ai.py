"""富内容（rich content，属性 11254）AI 生成器与草稿文档工具。

统一布局函数来自 ``rich_content.service.build_paired_rich_content``：
V03 数字版本 0.3，默认 raShowcase/chess 每图配俄语 title/text，可切换
raShowcase/roll + raTextBlock 回退布局；不再输出旧版 raImageList。
所有输出经 normalize → sanitize → Draft7 schema → JSON 往返 → 业务校验。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from ..catalog.normalize import normalize_rich_version
from ..rich_content import service as rich_service
from ..rich_content.service import RichContentError, build_paired_rich_content

MIN_BLOCKS = 1
MAX_BLOCKS = 4


def _canonical_digest(parsed: Any, raw: str) -> str:
    if parsed is None:
        payload = raw
    else:
        try:
            payload = json.dumps(parsed, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            payload = raw
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def inspect_rich_content(info: dict[str, Any] | None, attrs: list[dict[str, Any]] | None,
                         description: dict[str, Any] | None) -> dict[str, Any]:
    """Classify the live 11254 value: missing / valid V02–V03 / corrupt or legacy.

    Only a parseable, schema-valid V02/V03 document counts as ``valid``; anything
    present but empty/corrupt/old-format is reported with a reason and remains
    locked by default (explicit overwrite confirmation required).
    """
    info = info or {}
    description = description or {}
    present = False
    raw: Any = None
    for row in attrs or []:
        if not isinstance(row, dict) or str(row.get("id") or row.get("attribute_id") or "") != "11254":
            continue
        present = True
        for value in row.get("values") or []:
            if isinstance(value, dict):
                candidate = value.get("value")
                if isinstance(candidate, (str, dict)):
                    raw = candidate
                    break
        break
    if raw is None:
        for key in ("rich_content_json", "rich_content"):
            candidate = description.get(key)
            if isinstance(candidate, (str, dict)) and str(candidate).strip():
                present = True
                raw = candidate
                break
    if not present and raw is None:
        # Older payloads only carry info.rich_content; absent everywhere means missing.
        candidate = info.get("rich_content")
        if isinstance(candidate, (str, dict)) and str(candidate).strip():
            present = True
            raw = candidate
    if not present and raw is None:
        return {"exists": False, "valid": False, "status": "missing", "reason": "线上没有 11254 富内容。",
                "raw": None, "document": None, "digest": ""}
    raw_text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    if len(raw_text) > 250_000:
        return {"exists": True, "valid": False, "status": "corrupt", "reason": "线上 11254 富内容超过大小上限，无法解析。",
                "raw": raw_text[:250_000], "document": None, "digest": _canonical_digest(None, raw_text)}
    if not raw_text.strip() or raw_text.strip().lower() in {"null", "none", "{}", "[]"}:
        return {"exists": True, "valid": False, "status": "empty", "reason": "线上 11254 富内容为空。",
                "raw": raw_text, "document": None, "digest": _canonical_digest(None, raw_text)}
    try:
        parsed = json.loads(raw_text) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        return {"exists": True, "valid": False, "status": "corrupt", "reason": "线上 11254 富内容不是合法 JSON，无法解析。",
                "raw": raw_text, "document": None, "digest": _canonical_digest(None, raw_text)}
    if not isinstance(parsed, dict) or not isinstance(parsed.get("content"), list) or not parsed.get("content"):
        return {"exists": True, "valid": False, "status": "corrupt", "reason": "线上 11254 富内容缺少有效的 content 数组。",
                "raw": raw_text, "document": parsed, "digest": _canonical_digest(parsed, raw_text)}
    digest = _canonical_digest(parsed, raw_text)
    version_raw = parsed.get("version")
    if isinstance(version_raw, str):
        return {"exists": True, "valid": False, "status": "legacy_string_version",
                "reason": f"线上 11254 使用旧字符串版本号 {version_raw!r}，需显式确认后重写。",
                "raw": raw_text, "document": parsed, "digest": digest, "legacy": True}
    parsed = {**parsed, "version": normalize_rich_version(version_raw if version_raw is not None else 0.3)}
    try:
        rich_service.validate_rich_schema(parsed)
    except RichContentError as exc:
        legacy = "raImageList" in raw_text
        return {"exists": True, "valid": False,
                "status": "legacy_unsupported_widget" if legacy else "invalid_schema",
                "reason": ("线上 11254 含旧版 raImageList 或不受支持的组件，无法按 V03 校验。"
                           if legacy else f"线上富内容无法通过 Ozon Schema 校验：{exc}"),
                "raw": raw_text, "document": parsed, "digest": digest, "legacy": legacy}
    return {"exists": True, "valid": True, "status": "valid", "reason": "线上已有有效富内容。",
            "raw": raw_text, "document": parsed, "digest": digest}


def build_rich_content(blocks: list[dict[str, Any]] | None, images: list[str] | None) -> dict[str, Any] | None:
    """Backward-compatible builder delegating to the single paired layout function."""
    if not blocks:
        return None
    try:
        layout = "chess" if images and len(blocks) <= len(images) else ("roll" if images else "text")
        return build_paired_rich_content(blocks, images or [], meta={"layout": layout})
    except RichContentError:
        return None


def _basis(title: str, description: str, attrs: list[dict[str, Any]]) -> dict[str, str]:
    basis: dict[str, str] = {}
    if title.strip():
        basis["title"] = title.strip()[:400]
    if description.strip():
        basis["description"] = description.strip()[:4000]
    for row in attrs or []:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("id") or row.get("attribute_id") or row.get("name")
        value = row.get("value")
        if isinstance(raw_id, (int, str)) and isinstance(value, str) and value.strip():
            basis[str(raw_id)] = value.strip()[:400]
            basis[f"attr:{raw_id}"] = value.strip()[:400]
    return basis


def ai_generate_rich_content(title: str, description: str,
                             attrs: list[dict[str, Any]],
                             images: list[str] | None = None,
                             layout: str | None = None) -> dict[str, Any] | None:
    """LLM 生成俄语图文草稿；失败返回 None（不阻断），成功返回校验后的 V03 文档。"""
    attrs_text = "; ".join(
        str(a.get("value")) for a in attrs[:15] if isinstance(a, dict) and a.get("value")
    )
    prompt = (
        f"商品标题：{title}\n关键属性：{attrs_text}\n原描述：{description[:600]}\n"
        "要求：按实际送达图片逐张生成俄语图文块；每块返回 "
        '{"image_id":"p1","title":"简短标题","text":"1-2句俄语正文","fact_ids":["title"]}，'
        "全部放在 {\"rich_blocks\":[...],\"omitted\":[]} 中，只输出 JSON。"
    )
    payload = {
        "outputs": {"rich_blocks": {"minBlocks": MIN_BLOCKS, "maxBlocks": MAX_BLOCKS,
                                    "format": "paired_v1" if images else "text_only"}},
        "sources": {"title": title, "description": description[:4000]},
        "product_info": {"title": title, "attached_images": [{"image_id": f"p{i + 1}", "index": i + 1}
                                                              for i in range(min(4, len(images or [])))]},
    }
    from ...shared import ai_service
    try:
        if hasattr(ai_service, "_reset_meta"):
            ai_service._reset_meta()
        raw = ai_service.generate(
            "product_optimization",
            json.dumps({**payload, "request": prompt}, ensure_ascii=False),
            {"purpose": "text", "language": "ru", "image_urls": images or [],
             "output_protocol": "paired_v1" if images else None, "max_tokens": 2200 if images else 1200},
        )
    except (RuntimeError, ValueError) as exc:
        print(f"[content_optimizer] 富内容 AI 失败: {exc}")
        return None
    meta = ai_service.consume_generation_meta() if hasattr(ai_service, "consume_generation_meta") else {}
    delivered = meta.get("delivered_images") or []
    basis = _basis(title, description, attrs)
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(data, list):
            raw_blocks = data
        elif isinstance(data, dict):
            raw_blocks = data.get("rich_blocks")
        else:
            return None
        if not isinstance(raw_blocks, list) or not raw_blocks:
            return None
        if images and delivered:
            if not any(isinstance(row, dict) and row.get("image_id") for row in raw_blocks):
                for index, row in enumerate(raw_blocks):
                    if isinstance(row, dict) and index < len(delivered):
                        row["image_id"] = delivered[index]["image_id"]
            from . import product_context

            parsed = product_context.parse_paired_rich_blocks(raw_blocks, delivered, basis,
                                                              omitted=data.get("omitted") if isinstance(data, dict) else None)
            document = build_paired_rich_content(parsed["blocks"], delivered,
                                                 meta={"layout": layout or "chess"})
        elif images and not meta:
            # Unit-test mock without generation metadata: map files 1:1 in order.
            manifest = [{"image_id": f"p{i + 1}", "index": i + 1, "originalUrl": url, "url": url}
                        for i, url in enumerate(images[:4])]
            if not any(isinstance(row, dict) and row.get("image_id") for row in raw_blocks):
                for index, row in enumerate(raw_blocks):
                    if isinstance(row, dict) and index < len(manifest):
                        row["image_id"] = manifest[index]["image_id"]
            from . import product_context

            parsed = product_context.parse_paired_rich_blocks(raw_blocks, manifest, basis,
                                                              omitted=data.get("omitted") if isinstance(data, dict) else None)
            document = build_paired_rich_content(parsed["blocks"], manifest,
                                                 meta={"layout": layout or "chess"})
        else:
            # No images actually delivered: degrade to text and reject image-bound blocks.
            from . import product_context

            blocks = product_context.parse_text_rich_blocks(raw_blocks, basis)
            document = build_paired_rich_content(blocks, [], meta={"layout": "text"})
        return document
    except (ValueError, RichContentError, KeyError) as exc:
        print(f"[content_optimizer] 富内容校验失败: {exc}")
        return None


def sync_rich_content(attrs: list[dict[str, Any]],
                      rich: dict[str, Any]) -> list[dict[str, Any]]:
    """把富内容 JSON 落到 11254 属性（存在则替换，缺失则追加）。"""
    payload = json.dumps(rich, ensure_ascii=False)
    for attr in attrs:
        if isinstance(attr, dict) and str(attr.get("id")) == "11254":
            attr["values"] = [{"value": payload}]
            return attrs
    return attrs + [{"id": "11254", "values": [{"value": payload}]}]


__all__ = [
    "ai_generate_rich_content", "build_paired_rich_content", "build_rich_content",
    "inspect_rich_content", "sync_rich_content",
]
