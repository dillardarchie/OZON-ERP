"""Missing gallery, video and rich-content work; generated assets are not write receipts."""
from __future__ import annotations

import hashlib
import io
import json
from typing import Any

from PIL import Image, ImageOps
from sqlalchemy.orm import Session

from ...capabilities.contracts import CapabilityError
from ...capabilities.image_generation.port import image_generation_port
from ...capabilities.image_process.port import image_process_port
from ..media import images as storage
from ..media.models import WatermarkTemplate

IMAGE_TARGET = 8
MEDIA_FLAGS = ("optimizeImages", "completeImageSet", "generateVideo", "optimizeRichContent")
READBACK_STATES = {"submitted", "pending_readback", "count_observed"}


def gallery_urls(*rows: dict[str, Any]) -> list[str]:
    """Count main and gallery images, not color swatches, video or rich content."""
    urls: list[str] = []
    for key in ("primary_image", "images"):
        for row in rows:
            entries = row.get(key) or []
            for item in (entries if isinstance(entries, list) else [entries]):
                url = (item.get("url") or item.get("file_name") or item.get("src")) if isinstance(item, dict) else item
                if isinstance(url, str) and storage.is_public_media_url(url) and url not in urls:
                    urls.append(url)
    return urls


def image_status(flags: dict[str, Any], count: int) -> dict[str, Any]:
    plan: dict[str, Any] = {"status": "skipped", "beforeCount": count, "targetCount": IMAGE_TARGET,
                            "generatedCount": 0, "submittedCount": 0, "verifiedCount": 0}
    template_id = flags.get("retouchTemplateId") if isinstance(flags, dict) else None
    try:
        if template_id is not None and int(template_id or 0) > 0:
            plan["templateId"] = int(template_id)
    except (TypeError, ValueError):
        pass
    if count >= IMAGE_TARGET:
        plan["message"] = f"已有 {count} 张，保留原图。"
    elif not count:
        plan["message"] = "缺少商品原图，跳过补图。"
    elif count < 4 and not flags.get("completeImageSet"):
        plan["message"] = f"仅 {count} 张原图；普通补图需要至少 4 张，未启用 AI 套图。"
    elif count >= 4 and not flags.get("optimizeImages"):
        plan["message"] = f"已有 {count} 张原图；AI 套图仅用于 1–3 张。"
    else:
        plan.update(status="planned", mode="ai_set" if count < 4 else "retouch")
    return plan


def template_options(session: Session, template_id: int) -> tuple[dict[str, Any], str]:
    if not template_id:
        return {"enableZoom": True, "zoomScale": 1.08}, "系统默认模板"
    row = session.get(WatermarkTemplate, template_id)
    if row is None:
        raise ValueError("选中的水印模板不存在，请重新选择。")
    return dict(row.config or {}), row.name


def _validate_asset_image(raw: bytes, label: str) -> None:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as image:
            image.verify()
    except Exception as exc:  # noqa: BLE001 - corrupt template assets must fail the action
        raise ValueError(f"改图模板的{label}无法解码或已损坏。") from exc


def _template_assets(opts: dict[str, Any]) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    if bool(opts.get("enableBorder")):
        border_url = opts.get("customBorderUrl") or (opts.get("borderOptions") or {}).get("customBorderUrl")
        if border_url:
            raw = storage.fetch_image_bytes(str(border_url))
            if not raw:
                raise ValueError("改图模板的边框素材下载失败或不可读。")
            _validate_asset_image(raw, "边框素材")
            result["border_asset"] = raw
    if bool(opts.get("enableWatermark")):
        options = opts.get("watermarkOptions") if isinstance(opts.get("watermarkOptions"), dict) else {}
        wtype = str(opts.get("watermarkType") or "text").lower()
        if wtype == "image":
            logo_url = opts.get("imageWatermarkUrl") or options.get("imageWatermarkUrl")
            if not logo_url:
                raise ValueError("图片水印模板缺少 Logo 素材地址。")
            raw = storage.fetch_image_bytes(str(logo_url))
            if not raw:
                raise ValueError("改图模板的水印 Logo 素材下载失败或不可读。")
            _validate_asset_image(raw, "水印 Logo 素材")
            result["logo_asset"] = raw
        elif wtype == "text":
            if not str(opts.get("textWatermark") or "").strip():
                raise ValueError("文本水印模板的文本内容为空，无法生成带水印图片。")
        else:
            raise ValueError(f"不支持的模板水印类型：{wtype}")
    return result


def render_config(opts: dict[str, Any] | None) -> dict[str, Any]:
    """Production/preview shared normal (JPEG + minimum long side 1000)."""
    from ..media import image_engine

    return image_engine.production_config(opts)


def preview_processed_image(raw: bytes, opts: dict[str, Any],
                            *, extras: dict[str, bytes] | None = None) -> bytes:
    """Run the exact production pipeline for a single image and return final bytes."""
    if extras is None:
        extras = _template_assets(opts)
    config = render_config(opts)
    if not raw:
        raise ValueError("预览图片为空")
    try:
        return image_process_port.process(raw, config, **extras)
    except CapabilityError as exc:
        raise ValueError(str(exc)) from exc


def _fingerprint(raw: bytes) -> bytes:
    """Reject exact visual duplicates even if metadata/encoding differs."""
    with Image.open(io.BytesIO(raw)) as img:
        if img.width * img.height > 25_000_000 or getattr(img, "is_animated", False):
            raise ValueError("不支持超大或动画参考图")
        frame = ImageOps.exif_transpose(img).convert("RGB")
        return hashlib.sha256(frame.resize((64, 64)).tobytes()).digest()


def prepare_images(session: Session, plan: dict[str, Any], originals: list[str], *, template_id: int = 0) -> list[str]:
    if plan.get("status") != "planned":
        return []
    if not template_id:
        template_id = int(plan.get("templateId") or 0)
    if not storage.has_public_hosting():
        plan.update(status="failed", message="图片未生成：缺少公网素材托管配置。")
        return []
    gap = IMAGE_TARGET - len(originals)
    urls: list[str] = []
    seen: set[bytes] = set()
    first_error = ""

    def publish(raw: bytes) -> None:
        marker = _fingerprint(raw)
        if marker in seen:
            return
        url = storage.save_image(raw, "jpg")
        if not storage.is_public_media_url(url):
            raise ValueError("上传未返回公网直链")
        if url not in originals and url not in urls:
            urls.append(url)
            seen.add(marker)

    normal = {"minimumRenderLongSide": 1000, "outputFormat": "jpeg"}
    retouch = plan.get("mode") == "retouch"
    opts: dict[str, Any] = {}
    extras: dict[str, bytes] = {}
    try:
        opts, plan["template"] = template_options(session, int(template_id or 0))
        plan["templateId"] = int(template_id or 0)
        plan["templateConfigHash"] = hashlib.sha256(
            json.dumps(opts, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        extras = _template_assets(opts)
    except (ValueError, OSError, Image.DecompressionBombError, RuntimeError) as exc:
        plan.update(status="failed", generatedCount=0, templateId=int(template_id or 0),
                    message=f"模板素材预检未通过：{exc}")
        return []
    render_opts = render_config(opts)
    plan["normal"] = dict(render_opts)
    sources: list[bytes] = []
    for url in originals:
        try:
            raw = storage.fetch_image_bytes(url)
            if raw and (marker := _fingerprint(raw)) not in seen:
                seen.add(marker)
                sources.append(raw)
        except (ValueError, OSError, Image.DecompressionBombError):
            continue
    try:
        if not sources:
            raise ValueError("没有可读取的同款原图。")
        if retouch:
            for raw in sources:
                if len(urls) >= gap:
                    break
                try:
                    publish(image_process_port.process(raw, render_opts, **extras))
                except (CapabilityError, ValueError, OSError, Image.DecompressionBombError) as exc:
                    first_error = first_error or str(exc)
        else:
            # Cap the requested number at the actual gap and never retry failed paid calls.
            plan["editRequests"] = 0
            plan["requestedCount"] = 0
            for index, count in enumerate((min(4, gap), max(0, gap - 4))):
                if not count:
                    continue
                style = ("neutral studio background and comfortable framing" if index == 0
                         else "another plain neutral background and slightly different framing")
                prompt = ("Create a supplemental marketplace photograph editing only the background and framing. "
                          "Use the reference's exact item, visible orientation, construction, colour, markings, "
                          "quantity and accessories. Do not invent another perspective, text, logos, "
                          f"measurements, props or included items. Use {style}.")
                plan["editRequests"] = int(plan.get("editRequests") or 0) + 1
                plan["requestedCount"] = int(plan.get("requestedCount") or 0) + count
                try:
                    result = image_generation_port.generate(session, prompt, count=count, size="1024x1024",
                                                            reference_image=sources[index % len(sources)])
                except (CapabilityError, ValueError) as exc:
                    first_error = first_error or str(exc)
                    break
                plan["model"] = result["model"]
                for asset in (result.get("assets") or [])[:count]:
                    try:
                        raw = storage.fetch_image_bytes(asset.get("url") or "")
                        if raw:
                            publish(image_process_port.process(raw, render_opts, **extras))
                    except (CapabilityError, ValueError, OSError, Image.DecompressionBombError) as exc:
                        first_error = first_error or str(exc)
    except (CapabilityError, ValueError, OSError) as exc:
        first_error = first_error or str(exc)
    plan.update(status="generated" if urls else "failed", generatedCount=len(urls))
    if len(urls) < gap:
        plan["message"] = f"目标补 {gap} 张，已生成并托管 {len(urls)} 张；原图保留。"
        if first_error:
            plan["message"] += " " + first_error[:230]
    return urls


def complex_fields(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return [field for row in snapshot.get("complex_attributes") or [] if isinstance(row, dict)
            for field in (row["attributes"] if isinstance(row.get("attributes"), list) else [row])
            if isinstance(field, dict)]


def video_urls(rows: list[dict[str, Any]], field_id: int) -> set[str]:
    return {value["value"] for row in rows if str(row.get("id")) == str(field_id)
            for value in row.get("values") or [] if isinstance(value, dict)
            and isinstance(value.get("value"), str) and storage.is_public_media_url(value["value"])}


def rich_digest(value: Any) -> str:
    if not isinstance(value, (str, dict)) or not value or len(value) > 250_000:
        return ""
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        return hashlib.sha256(json.dumps(parsed, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    except (ValueError, TypeError, RecursionError):
        return ""


def _format_text(value: Any) -> str:
    if isinstance(value, dict):
        items = value.get("items")
        if isinstance(items, list):
            return " ".join(str(item.get("content") or "").strip()
                            for item in items if isinstance(item, dict) and item.get("type") == "text").strip()
        content = value.get("content")
        if isinstance(content, list):
            return " ".join(str(part).strip() for part in content).strip()
        if isinstance(content, str):
            return content.strip()
    if isinstance(value, str):
        return value.strip()
    return ""


def rich_semantics(value: Any) -> dict[str, Any] | None:
    """Parse rich content into comparable semantics: block count, image order, texts."""
    if not isinstance(value, (str, dict)) or not value:
        return None
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("content"), list):
        return None
    widgets = []
    for widget in parsed.get("content") or []:
        if not isinstance(widget, dict):
            continue
        name = str(widget.get("widgetName") or "")
        entry: dict[str, Any] = {"widgetName": name}
        if name == "raShowcase":
            entry["type"] = str(widget.get("type") or "")
            blocks = widget.get("blocks") if isinstance(widget.get("blocks"), list) else []
            entry["images"] = [str((block.get("img") or {}).get("src") or "")
                               for block in blocks if isinstance(block, dict)]
            entry["blocks"] = [{"title": _format_text(block.get("title")),
                                "text": _format_text(block.get("text"))}
                               for block in blocks if isinstance(block, dict)]
        elif name == "raTextBlock":
            entry["title"] = _format_text(widget.get("title"))
            entry["text"] = _format_text(widget.get("text"))
        elif name == "raImageList":
            entry["images"] = [str(url) for url in widget.get("images") or []]
        widgets.append(entry)
    try:
        version = float(parsed.get("version", 0.3))
    except (TypeError, ValueError):
        version = parsed.get("version")
    return {"version": version, "widgets": widgets}


def _rich_fingerprint(document: Any) -> dict[str, Any]:
    """Store compact semantic summary on a media state row (no raw image bytes/URLs)."""
    return {"semantics": rich_semantics(document)} if rich_semantics(document) is not None else {}


def observe(state: dict[str, Any], info: dict[str, Any], snapshot: dict[str, Any]) -> None:
    """Ozon may copy uploaded images to another CDN; report count separately from exact URL matching."""
    for key, item in state.items():
        if item.get("status") not in READBACK_STATES:
            continue
        plain = snapshot.get("attributes") or []
        if key == "images":
            current = gallery_urls(snapshot, info)
            expected = item.get("submittedUrls") or []
            matches = sum(url in current for url in expected)
            item.update(afterCount=len(current), verifiedCount=matches)
            if expected and matches == len(expected):
                item.update(status="verified", message=f"Ozon 已回读确认新增 {matches} 张图片。")
                continue
            if expected and len(current) >= item["beforeSubmitCount"] + len(expected):
                item.update(status="count_observed", message="线上图片张数已增加；Ozon 直链可能已转存，未逐张匹配。"); continue
        elif key == "video":
            fields = plain + complex_fields(snapshot)
            placements = [field for field in (21841, 21845)
                          if item.get("submittedUrl") in video_urls(fields, field)]
            item["verifiedPlacements"] = placements
            if 21841 in placements:
                item.update(status="verified", message="Ozon 已回读确认本次商品视频。")
                continue
        elif key == "richContent":
            rich_values = [value.get("value") for row in plain if str(row.get("id")) == "11254"
                           for value in row.get("values") or [] if isinstance(value, dict)]
            exact = any(rich_digest(value) == item.get("digest") for value in rich_values)
            if exact and item.get("digest"):
                item.update(status="verified", message="Ozon 已回读本次富内容。")
                continue
            observed_semantics = next((sem for sem in (rich_semantics(value) for value in rich_values)
                                       if sem is not None), None)
            submitted_semantics = item.get("semantics")
            if observed_semantics is not None and submitted_semantics and observed_semantics == submitted_semantics:
                item.update(status="platform_normalized",
                            message="平台已回写富内容但 JSON 格式/默认字段有规范化差异，待人工核对；不会自动重提。")
                continue
            if observed_semantics is not None:
                item.update(status="pending_readback",
                            message="已提交，当前回读富内容与提交版本不一致，待人工核对；不会自动重提。")
                continue
        item.update(status="pending_readback", message="已提交，当前回读还未匹配本次素材；可稍后刷新。")
