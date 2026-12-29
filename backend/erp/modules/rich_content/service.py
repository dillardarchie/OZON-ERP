"""Rich-content domain service: assets, templates, AI drafting and translation.

The Ozon rich-content document is a JSON object ``{"content": [...], "version": 0.3}``.
Widgets are kept exactly as the official constructor emits them so the same payload
can be stored on a product and published without a second transformation.
"""
from __future__ import annotations

import copy
import json
import os
import re
import uuid
from io import BytesIO
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core import config as core_config
from ...shared import ai_service
from ..media import images as media_images
from .models import RichContentTemplate

RICH_CONTENT_DIR = core_config.BACKEND_DIR / "utils" / "RichContent"
RICH_FILES_DIR = RICH_CONTENT_DIR / "RichContent_files"
EDITOR_HTML = core_config.BACKEND_DIR / "templates" / "rich_editor.html"
BCS_EDITOR_HTML = core_config.BACKEND_DIR / "templates" / "bcs_editor.html"

BUILTIN_TEMPLATES = {"desktop": "Desktop.json", "schema": "schema.json"}
SAFE_STATIC_FILES = {
    "main.css",
    "m=el_main_css",
    "main.js",
    "bcs_editor.css",
    "bcs_editor.js",
    "roll.png",
    "billboard.png",
    "chess.png",
    "chess-reverse.png",
    "tile-xl.png",
    "tile-l.png",
    "video.png",
    "chess-tile-secondary.png",
    "images_widget-previews_text-block2.png",
    "list.png",
    "table.png",
    "640x640.png",
}
ALLOWED_IMAGE_FORMATS = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp", "GIF": "gif"}
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
MAX_WIDGETS = 120
TEXT_KEYS = {"content", "text", "title"}
SUPPORTED_LANGUAGES = {"ru", "en", "de", "zh"}


class RichContentError(ValueError):
    """A user-correctable rich-content problem."""


# ---------- built-in assets ----------


def load_builtin_template(kind: str) -> dict[str, Any]:
    filename = BUILTIN_TEMPLATES.get(kind)
    if not filename:
        raise RichContentError(f"未知模板类型：{kind}")
    path = RICH_CONTENT_DIR / filename
    if not path.exists():
        raise RichContentError(f"模板文件不存在：{filename}")
    return json.loads(path.read_text(encoding="utf-8"))


def editor_html_path() -> Path:
    if not BCS_EDITOR_HTML.exists():
        raise RichContentError("富内容编辑器模板不存在")
    return BCS_EDITOR_HTML


def classic_editor_html_path() -> Path:
    if not EDITOR_HTML.exists():
        raise RichContentError("经典富内容编辑器模板不存在")
    return EDITOR_HTML


def static_asset_path(filename: str) -> Path:
    if filename not in SAFE_STATIC_FILES:
        raise RichContentError("不允许访问该静态文件")
    path = RICH_FILES_DIR / filename
    if not path.exists():
        raise RichContentError("静态文件不存在")
    return path


# ---------- document helpers ----------


def normalize_document(payload: Any) -> dict[str, Any]:
    """Validate and normalize a rich-content document."""
    if isinstance(payload, list):
        payload = {"content": payload, "version": 0.3}
    if not isinstance(payload, dict):
        raise RichContentError("富内容必须是 JSON 对象")
    content = payload.get("content")
    if not isinstance(content, list):
        raise RichContentError("富内容缺少 content 数组")
    if len(content) > MAX_WIDGETS:
        raise RichContentError(f"模块数量超过上限（{MAX_WIDGETS}）")
    cleaned: list[dict[str, Any]] = []
    for index, widget in enumerate(content):
        if not isinstance(widget, dict) or not widget.get("widgetName"):
            raise RichContentError(f"第 {index + 1} 个模块缺少 widgetName")
        cleaned.append(widget)
    version = payload.get("version", 0.3)
    try:
        version = float(version)
    except (TypeError, ValueError):
        raise RichContentError("version 必须是数字") from None
    document = {"content": cleaned, "version": version}
    if len(json.dumps(document, ensure_ascii=False).encode("utf-8")) > MAX_DOCUMENT_BYTES:
        raise RichContentError("富内容超过 4MB 上限")
    return document


def _text_block(title: str, text: str) -> dict[str, Any]:
    return {
        "widgetName": "raTextBlock",
        "title": {
            "items": [{"type": "text", "content": title}],
            "size": "size5",
            "color": "color1",
        },
        "theme": "primary",
        "padding": "type2",
        "gapSize": "m",
        "text": {
            "size": "size2",
            "align": "left",
            "color": "color1",
            "items": [{"type": "text", "content": text}],
        },
    }


def _image_block(url: str) -> dict[str, Any]:
    return {
        "img": {
            "src": url,
            "srcMobile": url,
            "alt": "",
            "position": "to_the_edge",
            "positionMobile": "to_the_edge",
        }
    }


def build_gallery_widgets(urls: Iterable[str], title: str = "") -> list[dict[str, Any]]:
    """Turn uploaded images into valid showcase widgets (2-4 / 3 / 4 / roll)."""
    clean = [url for url in urls if isinstance(url, str) and url.strip()]
    if not clean:
        raise RichContentError("没有可用图片")
    widgets: list[dict[str, Any]] = []
    index = 0
    total = len(clean)
    while index < total:
        left = total - index
        if left >= 4:
            take, kind = 4, "tileM"
        elif left == 3:
            take, kind = 3, "tileL"
        elif left == 2:
            take, kind = 2, "tileXL"
        else:
            take, kind = 1, "roll"
        chunk = clean[index : index + take]
        widgets.append(
            {
                "widgetName": "raShowcase",
                "type": kind,
                "blocks": [_image_block(url) for url in chunk],
            }
        )
        index += take
    if title and widgets:
        widgets.insert(0, _text_block(title, ""))
    return widgets


# ---------- paired (image + Russian copy) layout ----------

RICH_SCHEMA_PATH = RICH_CONTENT_DIR / "schema.json"
_RICH_SCHEMA: dict[str, Any] | None = None
PAIRED_MAX_BLOCKS = 4
PAIRED_LAYOUTS = {"chess", "roll", "text"}


def rich_schema() -> dict[str, Any]:
    global _RICH_SCHEMA
    if _RICH_SCHEMA is None:
        if not RICH_SCHEMA_PATH.is_file():
            raise RichContentError("Ozon 富内容 schema.json 不存在")
        _RICH_SCHEMA = json.loads(RICH_SCHEMA_PATH.read_text(encoding="utf-8"))
    return _RICH_SCHEMA


def validate_rich_schema(document: Any) -> dict[str, Any]:
    """Validate a finished document with the repository's Ozon Draft7 schema."""
    try:
        from jsonschema import Draft7Validator
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise RichContentError("缺少 jsonschema 依赖，无法校验富内容文档") from exc
    validator = Draft7Validator(rich_schema())
    errors = sorted(validator.iter_errors(document), key=lambda err: list(err.path))
    if errors:
        first = errors[0]
        path = "/".join(str(part) for part in first.path)
        raise RichContentError(f"富内容未通过 Ozon Schema 校验（{path or '$'}）：{first.message[:220]}")
    return document


def _copy_field(value: str) -> dict[str, Any]:
    return {"items": [{"type": "text", "content": value}]}


def _plain_image(entry: Any, index: int) -> dict[str, Any]:
    if isinstance(entry, dict):
        url = entry.get("url") or entry.get("originalUrl") or entry.get("src") or ""
        image_id = str(entry.get("image_id") or entry.get("id") or f"p{index + 1}")
    else:
        url = str(entry or "")
        image_id = f"p{index + 1}"
    url = str(url).strip()
    if not url:
        raise RichContentError("图片地址为空")
    return {"image_id": image_id, "index": index + 1, "url": url}


def _clean_paired_blocks(blocks: Any, max_blocks: int = PAIRED_MAX_BLOCKS) -> list[dict[str, Any]]:
    if not isinstance(blocks, list) or not blocks:
        raise RichContentError("没有可用的图文块")
    if len(blocks) > max_blocks:
        raise RichContentError(f"图文块最多 {max_blocks} 块")
    cleaned: list[dict[str, Any]] = []
    for row in blocks:
        if not isinstance(row, dict):
            raise RichContentError("图文块格式不正确")
        title = " ".join(str(row.get("title") or "").split())
        text = str(row.get("text") or "").strip()
        if not title or not text:
            raise RichContentError("图文块缺少标题或正文")
        if re.search(r"[<>\x00]|https?://", title + " " + text, re.I):
            raise RichContentError("图文块包含 HTML 或外链")
        if len(title) > 120 or len(text) > 2000:
            raise RichContentError("图文块标题或正文超过长度上限")
        cleaned.append({
            **({"image_id": str(row.get("image_id"))} if row.get("image_id") not in (None, "") else {}),
            "title": title, "text": text, "reverse": bool(row.get("reverse")) if "reverse" in row else None,
            "fact_ids": list(row.get("fact_ids") or []) if isinstance(row.get("fact_ids"), list) else [],
            "role": str(row.get("role") or ""),
        })
    return cleaned


def _walk_widget_names(node: Any) -> list[str]:
    names: list[str] = []
    if isinstance(node, dict):
        if isinstance(node.get("widgetName"), str):
            names.append(node["widgetName"])
        for value in node.values():
            names.extend(_walk_widget_names(value))
    elif isinstance(node, list):
        for value in node:
            names.extend(_walk_widget_names(value))
    return names


def _validate_built_document(document: dict[str, Any], layout: str, expected_urls: list[str],
                             block_count: int, max_blocks: int = PAIRED_MAX_BLOCKS) -> None:
    if document.get("version") != 0.3 or isinstance(document.get("version"), bool):
        raise RichContentError("富内容 version 必须为数字 0.3")
    if "raImageList" in _walk_widget_names(document):
        raise RichContentError("富内容不得输出旧版 raImageList")
    content = document.get("content")
    if not isinstance(content, list) or not content:
        raise RichContentError("富内容缺少组件")
    if layout == "chess":
        if len(content) != 1 or content[0].get("widgetName") != "raShowcase" or content[0].get("type") != "chess":
            raise RichContentError("chess 布局必须为单个 raShowcase/chess 组件")
        blocks = content[0].get("blocks")
        if not isinstance(blocks, list) or not 1 <= len(blocks) <= max_blocks:
            raise RichContentError(f"chess 图文块数量需在 1–{max_blocks} 之间")
        if len(blocks) != block_count:
            raise RichContentError("chess 图文块数量与有效图片不一致")
        urls = []
        for index, block in enumerate(blocks):
            img = block.get("img") or {}
            src = img.get("src")
            if src != img.get("srcMobile"):
                raise RichContentError("图文块移动端图片地址与桌面端不一致")
            urls.append(src)
            if not isinstance(block.get("reverse"), bool) or block.get("reverse") != (index % 2 == 1):
                raise RichContentError("图文块 reverse 需按顺序交替")
            for key in ("title", "text"):
                fmt = block.get(key)
                items = fmt.get("items") if isinstance(fmt, dict) else None
                if (not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict)
                        or items[0].get("type") != "text" or not isinstance(items[0].get("content"), str)
                        or not items[0]["content"].strip()):
                    raise RichContentError(f"图文块 {key} 必须为 items 文本结构")
        if urls != expected_urls:
            raise RichContentError("图文块图片顺序与有效原图不一致")
    elif layout == "roll":
        showcase = [w for w in content if w.get("widgetName") == "raShowcase"]
        text_blocks = [w for w in content if w.get("widgetName") == "raTextBlock"]
        if len(showcase) != 1 or showcase[0].get("type") != "roll":
            raise RichContentError("roll 回退布局需要单个 raShowcase/roll 组件")
        roll_blocks = showcase[0].get("blocks") or []
        if [((block.get("img") or {}).get("src")) for block in roll_blocks] != expected_urls:
            raise RichContentError("roll 图片顺序与有效原图不一致")
        if len(text_blocks) != block_count:
            raise RichContentError("roll 回退布局的文本块数量与图文块不一致")
    else:
        text_blocks = [w for w in content if w.get("widgetName") == "raTextBlock"]
        if len(text_blocks) != block_count or len(content) != block_count:
            raise RichContentError("text 布局的文本块数量与图文块不一致")


def build_paired_rich_content(blocks: list[dict[str, Any]], images: list[Any],
                              meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Single source of truth for V03 paired rich content.

    ``chess`` is the default (one raShowcase/chess block per image with title/text
    items). ``roll`` is the explicit fallback (raShowcase/roll + raTextBlock), and
    ``text`` is the text-only degradation path. Every output goes through
    normalize -> sanitize -> Draft7 schema validation -> JSON round trip ->
    business layout validation; failures raise RichContentError.
    """
    meta = dict(meta or {})
    layout = str(meta.get("layout") or os.getenv("RICH_CONTENT_LAYOUT") or "chess").strip().lower()
    if layout in {"paired", "paired_v1"}:
        layout = "chess"
    if layout not in PAIRED_LAYOUTS:
        raise RichContentError(f"不支持的富内容布局：{layout}")
    try:
        max_blocks = int(meta.get("maxBlocks") or PAIRED_MAX_BLOCKS)
    except (TypeError, ValueError):
        max_blocks = PAIRED_MAX_BLOCKS
    max_blocks = max(1, min(max_blocks, 8))
    prepared = _clean_paired_blocks(blocks, max_blocks)
    if isinstance(images, list) and len(images) > max_blocks:
        raise RichContentError(f"图片最多 {max_blocks} 张")
    image_entries = [_plain_image(entry, index) for index, entry in enumerate(images or [])]
    if layout != "text" and not image_entries:
        raise RichContentError("没有可用的商品原图，无法生成图文布局")

    expected_urls: list[str] = []
    if layout == "text":
        for block in prepared:
            if block.get("image_id"):
                raise RichContentError("text 降级布局不允许图片图文块")
        widgets = [_text_block(b["title"], b["text"]) for b in prepared]
        block_count = len(prepared)
    elif layout == "chess":
        by_id = {entry["image_id"]: entry for entry in image_entries}
        if any(block.get("image_id") for block in prepared):
            ordered = []
            used: set[str] = set()
            for block in prepared:
                image_id = str(block.get("image_id") or "")
                if image_id not in by_id:
                    raise RichContentError(f"图文块引用了不存在的图片编号：{image_id or '空'}")
                if image_id in used:
                    raise RichContentError(f"图片编号重复：{image_id}")
                used.add(image_id)
                image = by_id[image_id]
                ordered.append({**block, "_image": image})
            ordered.sort(key=lambda row: row["_image"]["index"])
        else:
            if len(prepared) > len(image_entries):
                raise RichContentError("图文块数量超过有效图片数量")
            ordered = [{**block, "_image": image} for block, image in zip(prepared, image_entries)]
        style_blocks = []
        for index, block in enumerate(ordered):
            url = block["_image"]["url"]
            expected_urls.append(url)
            style_blocks.append({
                "img": {"src": url, "srcMobile": url, "position": "to_the_edge",
                        "positionMobile": "to_the_edge", "alt": block["title"][:120]},
                "reverse": bool(block["reverse"]) if block.get("reverse") is not None else index % 2 == 1,
                "title": _copy_field(block["title"]),
                "text": _copy_field(block["text"]),
            })
        # reverse must alternate strictly from false; handing explicit values through
        # only when they already alternate keeps the layout predictable.
        for index, block in enumerate(style_blocks):
            block["reverse"] = index % 2 == 1
        widgets = [{"widgetName": "raShowcase", "type": "chess", "blocks": style_blocks}]
        block_count = len(style_blocks)
    else:  # roll fallback
        expected_urls = [entry["url"] for entry in image_entries]
        roll_blocks = [{"img": {"src": url, "srcMobile": url, "position": "to_the_edge",
                                "positionMobile": "to_the_edge", "alt": ""}} for url in expected_urls]
        widgets = [{"widgetName": "raShowcase", "type": "roll", "blocks": roll_blocks}]
        widgets.extend(_text_block(b["title"], b["text"]) for b in prepared)
        block_count = len(prepared)

    document = {"version": 0.3, "content": widgets}
    normalized = normalize_document(document)
    from ..catalog.normalize import sanitize_rich_content

    cleaned = sanitize_rich_content(normalized)
    cleaned = normalize_document(cleaned)
    validate_rich_schema(cleaned)
    roundtrip = json.loads(json.dumps(cleaned, ensure_ascii=False))
    validate_rich_schema(roundtrip)
    _validate_built_document(roundtrip, layout, expected_urls, block_count, max_blocks)
    return roundtrip


# ---------- template storage ----------


def list_templates(session: Session) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(RichContentTemplate).order_by(RichContentTemplate.updated_at.desc())
    ).all()
    return [row.summary() for row in rows]


def get_template(session: Session, template_id: int) -> dict[str, Any]:
    row = session.get(RichContentTemplate, template_id)
    if row is None:
        raise RichContentError("模板不存在")
    return row.detail()


def save_template(
    session: Session,
    name: str,
    payload: Any,
    template_id: int | None = None,
) -> dict[str, Any]:
    name = (name or "").strip()
    if not name:
        raise RichContentError("请填写模板名称")
    if len(name) > 120:
        raise RichContentError("模板名称不能超过 120 字")
    document = normalize_document(payload)

    duplicate = session.scalar(
        select(RichContentTemplate).where(RichContentTemplate.name == name)
    )
    row: RichContentTemplate | None = None
    if template_id:
        row = session.get(RichContentTemplate, template_id)
        if row is None:
            raise RichContentError("模板不存在")
        if duplicate is not None and duplicate.id != row.id:
            raise RichContentError("同名模板已存在")
    elif duplicate is not None:
        row = duplicate
    else:
        row = RichContentTemplate(name=name)

    row.name = name
    row.content = document
    row.widget_count = len(document["content"])
    session.add(row)
    session.commit()
    session.refresh(row)
    return row.detail()


def delete_template(session: Session, template_id: int) -> None:
    row = session.get(RichContentTemplate, template_id)
    if row is None:
        raise RichContentError("模板不存在")
    session.delete(row)
    session.commit()


# ---------- uploads ----------


def save_uploaded_image(data: bytes, filename: str, base_url: str) -> dict[str, Any]:
    if not data:
        raise RichContentError("上传文件为空")
    if len(data) > core_config.MAX_IMAGE_SIZE:
        limit_mb = core_config.MAX_IMAGE_SIZE // 1024 // 1024
        raise RichContentError(f"图片大小超过限制（{limit_mb}MB）")
    try:
        from PIL import Image, UnidentifiedImageError

        with Image.open(BytesIO(data)) as image:
            image.verify()
            fmt = (image.format or "").upper()
            width, height = image.size
    except UnidentifiedImageError:
        raise RichContentError("不是有效的图片文件") from None
    except Exception as exc:  # pragma: no cover - PIL backend specific
        raise RichContentError(f"图片解析失败：{exc}") from None
    ext = ALLOWED_IMAGE_FORMATS.get(fmt)
    if not ext:
        raise RichContentError("仅支持 PNG / JPG / WEBP / GIF 图片")
    url = media_images.save_image(data, ext, base_url)
    return {
        "url": url,
        "filename": url.rsplit("/", 1)[-1],
        "width": width,
        "height": height,
        "size": len(data),
        "originalName": filename or "",
    }


# ---------- AI ----------


def _strip_code_fence(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _parse_json_object(text: str) -> dict[str, Any]:
    text = _strip_code_fence(text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise RichContentError("AI 未返回 JSON 对象")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise RichContentError(f"AI 返回的 JSON 无法解析：{exc}") from None
    if not isinstance(data, dict):
        raise RichContentError("AI 返回的不是 JSON 对象")
    return data


def _parse_json_array(text: str) -> list[Any]:
    text = _strip_code_fence(text)
    start = text.find("[")
    end = text.rfind("]")
    if start < 0 or end <= start:
        raise RichContentError("AI 未返回 JSON 数组")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise RichContentError(f"AI 返回的 JSON 无法解析：{exc}") from None
    if not isinstance(data, list):
        raise RichContentError("AI 返回的不是 JSON 数组")
    return data


def ai_generate(
    title: str,
    description: str,
    attributes: dict[str, Any] | None,
    language: str = "ru",
    image_urls: list[str] | None = None,
) -> dict[str, Any]:
    """Draft 2-5 Russian rich-text blocks for a product."""
    language = language if language in SUPPORTED_LANGUAGES else "ru"
    product_title = (title or "").strip()
    product_description = (description or "").strip()
    if not product_title and not product_description:
        raise RichContentError("请先填写商品标题或描述")
    payload = {
        "outputs": {"rich_blocks": True, "title": False, "description": False},
        "product_info": {
            "title": product_title,
            "description": product_description,
            "attributes": attributes or {},
        },
        "sources": {"product": product_description, "title": product_title},
        "known_facts": [],
        "pending_attributes": [],
    }
    if hasattr(ai_service, "_reset_meta"):
        ai_service._reset_meta()
    raw = ai_service.generate(
        "product_optimization",
        json.dumps(payload, ensure_ascii=False),
        {
            "language": language,
            "image_urls": image_urls or [],
            "outputs": payload["outputs"],
            "output_protocol": "paired_v1" if image_urls else None,
        },
    )
    data = _parse_json_object(raw)
    meta = ai_service.consume_generation_meta() if hasattr(ai_service, "consume_generation_meta") else {}
    delivered = meta.get("delivered_images") or []
    blocks = data.get("rich_blocks")
    paired_blocks: list[dict[str, Any]] = []
    if isinstance(blocks, list):
        for block in blocks[:PAIRED_MAX_BLOCKS]:
            if not isinstance(block, dict):
                continue
            block_title = str(block.get("title") or "").strip()
            block_text = str(block.get("text") or "").strip()
            if block_title and block_text:
                paired_blocks.append({**block, "title": block_title, "text": block_text})
    layout = "text"
    images_meta: list[Any] = []
    if image_urls and paired_blocks:
        # A real call only binds to the manifest that was actually delivered; a
        # monkeypatched generate in tests has no meta and falls back to the urls.
        if delivered or meta:
            images_meta = delivered[:PAIRED_MAX_BLOCKS]
        else:
            images_meta = [{"image_id": f"p{index + 1}", "url": url}
                           for index, url in enumerate(image_urls[:PAIRED_MAX_BLOCKS])]
        if images_meta:
            if not any(block.get("image_id") for block in paired_blocks):
                for index, block in enumerate(paired_blocks):
                    if index < len(images_meta):
                        block["image_id"] = str(images_meta[index].get("image_id") or f"p{index + 1}")
                paired_blocks = [block for block in paired_blocks if block.get("image_id")][:len(images_meta)]
            layout = "chess"
        else:
            # Delivery failure degrades to text only and rejects image-bound blocks.
            paired_blocks = [block for block in paired_blocks if not block.get("image_id")]
            if not paired_blocks:
                raise RichContentError("图片未能实际送达，且模型未返回纯文本图文块")
    if not paired_blocks:
        fallback = data.get("description") or product_description
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", str(fallback)) if p.strip()]
        if not paragraphs:
            raise RichContentError("AI 没有生成可用内容，请补充商品描述后重试")
        paired_blocks = [{"title": product_title[:80] or "Описание", "text": p} for p in paragraphs[:PAIRED_MAX_BLOCKS]]
        layout = "text"
        images_meta = []
    document = build_paired_rich_content(paired_blocks, images_meta, meta={"layout": layout})
    widgets = document["content"]
    return {
        "content": widgets,
        "version": document["version"],
        "count": len(paired_blocks),
        "title": str(data.get("title") or "").strip(),
        "description": str(data.get("description") or "").strip(),
    }


def _collect_texts(node: Any, path: tuple[Any, ...] = ()) -> list[tuple[tuple[Any, ...], str]]:
    found: list[tuple[tuple[Any, ...], str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            child = path + (key,)
            if isinstance(value, str):
                if key in TEXT_KEYS and value.strip() and not value.startswith(("http://", "https://", "data:")):
                    found.append((child, value))
            else:
                found.extend(_collect_texts(value, child))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.extend(_collect_texts(value, path + (index,)))
    return found


def _set_by_path(node: Any, path: tuple[Any, ...], value: Any) -> None:
    current = node
    for key in path[:-1]:
        current = current[key]
    current[path[-1]] = value


def _translate_chunk(texts: list[str], language: str) -> list[str]:
    raw = ai_service.generate(
        "translate",
        json.dumps(texts, ensure_ascii=False),
        {"language": language},
    )
    try:
        result = _parse_json_array(raw)
        if len(result) == len(texts) and all(isinstance(item, str) for item in result):
            return result
    except RichContentError:
        pass
    # Some models ignore the array instruction; fall back to one call per item.
    translated: list[str] = []
    for text in texts:
        translated.append(
            ai_service.generate("translate", text, {"language": language}).strip()
        )
    return translated


def ai_translate_document(document: Any, language: str = "ru") -> dict[str, Any]:
    language = language if language in SUPPORTED_LANGUAGES else "ru"
    normalized = normalize_document(document)
    items = _collect_texts(normalized["content"])
    if not items:
        raise RichContentError("当前富内容没有可翻译文本")
    values = [text for _, text in items]
    translated: list[str] = []
    index = 0
    while index < len(values):
        chunk: list[str] = []
        size = 0
        while index < len(values) and size < 3500 and len(chunk) < 12:
            chunk.append(values[index])
            size += len(values[index])
            index += 1
        translated.extend(_translate_chunk(chunk, language))
    if len(translated) != len(values):
        raise RichContentError("翻译结果数量与原文不一致")
    result = copy.deepcopy(normalized)
    for (path, _), text in zip(items, translated):
        _set_by_path(result["content"], path, text)
    return result
