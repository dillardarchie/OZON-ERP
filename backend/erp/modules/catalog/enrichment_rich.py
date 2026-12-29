"""Collector (catalog) adapter for shared rich-content generation.

Security boundary for images:
  * only the product's own ``images`` / ``detailImages`` are eligible;
  * colour images, video covers/videos and attribute 21845 are excluded;
  * HTTPS-only public hostnames/IPs, no userinfo/query/fragment, image suffix;
  * DNS is resolved and every address must be globally routable before fetching,
    and redirects are re-validated hop by hop.

The shared generator in ``content_optimizer.rich_generation`` owns prompt,
parsing and V03 validation; this module only adapts catalog product data,
image acquisition and rich-content state inspection.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

from typing import Any

from ..content_optimizer import product_context, rich_content_ai, rich_generation
from . import normalize as catalog_normalize

MAX_RICH_SUGGESTION_BYTES = 200_000
_MAX_IMAGE_BYTES = 6_000_000
_DOWNLOAD_TIMEOUT = 12
_IMAGE_SUFFIX = re.compile(r"\.(?:jpe?g|png|webp)$", re.I)

_VIDEO_FIELDS = ("videos", "videoList", "coverVideoUrl", "videoCover", "video_cover", "videoUrl", "video_url")
_COLOR_FIELDS = ("colorImage", "color_image", "colorImages", "color_images", "colorImageUrl", "color_image_url")
_RICH_ALT_KEYS = ("rich_content", "richContentJson", "rich_content_json")


class RichContentInvalid(ValueError):
    """User-supplied rich content failed validation before apply."""


def _raw_url_list(value: Any) -> list[str]:
    if value is None:
        return []
    rows = value if isinstance(value, list) else [value]
    urls: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            row = (row.get("url") or row.get("src") or row.get("image") or row.get("file_name")
                   or row.get("imageUrl") or row.get("image_url") or row.get("videoUrl") or "")
        if isinstance(row, str):
            text = row.strip()
            if text and text not in urls:
                urls.append(text)
    return urls


def collector_url_allowed(url: Any) -> bool:
    """Form-level public HTTPS image URL policy for collector source images."""
    if not isinstance(url, str):
        return False
    raw = url.strip()
    if not raw or len(raw) > 1000:
        return False
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return False
    try:
        parts = urllib.parse.urlsplit(raw)
        host = (parts.hostname or "").rstrip(".").lower()
        if parts.scheme != "https" or not host:
            return False
        if parts.username is not None or parts.password is not None:
            return False
        if parts.port not in (None, 443) or parts.query or parts.fragment:
            return False
        if not _IMAGE_SUFFIX.search(parts.path):
            return False
        if "\\" in raw:
            return False
        from ..media import images as media_images

        return bool(media_images.is_public_media_url(raw))
    except ValueError:
        return False


def _resolve_public_ips(host: str) -> list[str]:
    if not host:
        return []
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    addresses: list[str] = []
    for info in infos:
        sockaddr = info[4] if len(info) > 4 else ()
        addr = str(sockaddr[0]) if sockaddr else ""
        try:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            return []
        if not (ip.is_global and not ip.is_multicast and not ip.is_private
                and not ip.is_loopback and not ip.is_link_local
                and not ip.is_reserved and not ip.is_unspecified):
            return []
        if addr not in addresses:
            addresses.append(addr)
    return addresses


def _url_resolves_public(url: Any) -> bool:
    if not collector_url_allowed(url):
        return False
    host = (urllib.parse.urlsplit(str(url)).hostname or "").rstrip(".").lower()
    return bool(_resolve_public_ips(host))


def collector_delivery_url_allowed(url: Any) -> bool:
    """Validator forwarded to image delivery (initial URL + redirects)."""
    return _url_resolves_public(url)


class _CollectorRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        candidate = urllib.parse.urljoin(getattr(req, "full_url", "") or "", newurl)
        if not _url_resolves_public(candidate):
            raise urllib.error.HTTPError(newurl, code, "redirect_not_allowed", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _safe_fetch_image_bytes(url: str) -> bytes:
    """Fetch a collector original image with public-network + redirect guards."""
    if not _url_resolves_public(url):
        raise ValueError("url_not_allowed")
    opener = urllib.request.build_opener(_CollectorRedirectHandler())
    request = urllib.request.Request(url, headers={
        "User-Agent": "GeekOzonERP/1.0 (+image-fetch)",
        "Accept": "image/jpeg,image/png,image/webp,*/*;q=0.5",
    })
    with opener.open(request, timeout=_DOWNLOAD_TIMEOUT) as response:
        final_url = getattr(response, "geturl", lambda: url)() or url
        if final_url != url and not collector_url_allowed(final_url):
            raise ValueError("redirect_not_allowed")
        data = response.read(_MAX_IMAGE_BYTES + 1)
    if len(data) > _MAX_IMAGE_BYTES:
        raise ValueError("too_large")
    return data


def _dedupe_base_urls(urls: list[str]) -> list[str]:
    rows: list[str] = []
    seen: set[str] = set()
    for url in urls:
        base = url.split("?", 1)[0].split("#", 1)[0]
        if base in seen:
            continue
        seen.add(base)
        rows.append(url)
    return rows


def collector_gallery(product: dict[str, Any]) -> list[str]:
    """Product's own images + detailImages, de-duplicated by URL (query kept)."""
    return _dedupe_base_urls(
        _raw_url_list(product.get("images")) + _raw_url_list(product.get("detailImages"))
    )


def collector_source_images(product: dict[str, Any], image_source: str = "all") -> list[str]:
    """Candidate image URLs by template imageSource.

    * ``main``: 主图优先——商品主图在前，主图不足时用细节图补齐（与既有自动选图
      顺序一致；主图可用时不会先选细节图）。
    * ``detail``: 细节图优先——detailImages 在前，不足时回退主图（调用方会写说明）。
    * ``all``: 主图 + 细节图综合（主图在前、细节图补充）。
    """
    source = str(image_source or "all").strip().lower()
    main_urls = _dedupe_base_urls(_raw_url_list(product.get("images")))
    detail_urls = _dedupe_base_urls(_raw_url_list(product.get("detailImages")))
    if source == "main":
        return _dedupe_base_urls(main_urls + detail_urls)
    if source == "detail":
        return _dedupe_base_urls(detail_urls + main_urls)
    if source == "all":
        return _dedupe_base_urls(main_urls + detail_urls)
    return []


def _collector_excluded_urls(product: dict[str, Any]) -> set[str]:
    excluded: set[str] = set()
    for key in _VIDEO_FIELDS:
        excluded.update(_raw_url_list(product.get(key)))
    for key in _COLOR_FIELDS:
        excluded.update(_raw_url_list(product.get(key)))
    for attr in product.get("attributes") or []:
        if not isinstance(attr, dict):
            continue
        aid = attr.get("id", attr.get("attributeId", attr.get("attribute_id")))
        if str(aid or "") != "21845":
            continue
        for item in attr.get("values") or []:
            value = item.get("value") if isinstance(item, dict) else item
            if isinstance(value, str) and value.strip():
                excluded.add(value.strip())
        if isinstance(attr.get("value"), str) and attr["value"].strip():
            excluded.add(attr["value"].strip())
    return excluded


def normalized_product_attributes(product: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert catalog product attributes into Ozon attr_info ``values`` shape."""
    result: list[dict[str, Any]] = []
    for raw in product.get("attributes") or []:
        if not isinstance(raw, dict):
            continue
        aid_raw = raw.get("id", raw.get("attributeId", raw.get("attribute_id")))
        try:
            aid = int(str(aid_raw).strip())
        except (TypeError, ValueError):
            continue
        if aid <= 0:
            continue
        name = str(raw.get("name") or raw.get("title") or "")[:160]
        values: list[dict[str, Any]] = []
        raw_values = raw.get("values")
        if isinstance(raw_values, list):
            candidates = raw_values
        elif raw.get("value") not in (None, "", [], {}):
            value = raw.get("value")
            candidates = value if isinstance(value, list) else [value]
        else:
            candidates = []
        for item in candidates:
            if isinstance(item, dict):
                value = item.get("value")
                if value is None or str(value).strip() == "":
                    continue
                entry: dict[str, Any] = {"value": value if isinstance(value, str) else str(value)}
                if item.get("dictionary_value_id") is not None:
                    entry["dictionary_value_id"] = item.get("dictionary_value_id")
                values.append(entry)
            elif item is not None and str(item).strip() != "":
                values.append({"value": str(item)})
        if values:
            result.append({"id": aid, "name": name, "values": values})
    return result


def _collector_dims(product: dict[str, Any]) -> dict[str, Any]:
    def number(value: Any) -> float:
        try:
            return float(str(value).replace(",", ".").strip())
        except (TypeError, ValueError):
            return 0.0

    dims: dict[str, Any] = {}
    weight = number(product.get("weightValue")) or number(product.get("weight"))
    unit = str(product.get("weightUnit") or "g").strip().lower()
    if weight > 0 and unit in {"kg", "кг", "kilogram"}:
        weight *= 1000
    if weight > 0:
        dims["weight_g"] = round(weight)
    for key, fields in (
        ("length_mm", ("length", "lengthMm", "length_mm")),
        ("width_mm", ("width", "widthMm", "width_mm")),
        ("height_mm", ("height", "heightMm", "height_mm")),
    ):
        for field in fields:
            value = number(product.get(field))
            if value > 0:
                dims[key] = round(value, 1)
                break
    return dims if any(float(v or 0) > 0 for v in dims.values()) else {}


def build_collector_product_data(product: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Adapt a catalog product dict to rich_generation's online data contract."""
    from .content_score import description_text

    attrs = normalized_product_attributes(product)
    gallery = collector_gallery(product)
    desc_plain, _ = description_text(product)
    raw_desc = str(product.get("description") or "")
    title = str(product.get("title") or "").strip()
    video_urls = sorted(_collector_excluded_urls(product))
    color_urls: list[str] = []
    for key in _COLOR_FIELDS:
        color_urls.extend(_raw_url_list(product.get(key)))
    info = {
        "id": product.get("ozonProductId") or product.get("id") or "",
        "offer_id": str(product.get("offerId") or product.get("offer_id") or ""),
        "name": title,
        "description": desc_plain,
        "primary_image": gallery[:1],
        "images": gallery,
        "color_image": list(dict.fromkeys(color_urls)),
        "video_cover": video_urls,
    }
    snapshot = {
        "id": product.get("ozonProductId") or product.get("id") or "",
        "offer_id": info["offer_id"],
        "description_category_id": (product.get("descriptionCategoryId")
                                    or product.get("description_category_id") or 0),
        "type_id": product.get("typeId") or product.get("type_id") or 0,
        "attributes": attrs,
    }
    data = {
        "info": info,
        "attr_info": snapshot,
        "attrs": attrs,
        "description": {"description": desc_plain or raw_desc},
        "catalog_dims": _collector_dims(product),
        "package_dims": {},
    }
    return data, gallery


def collector_rich_state(product: dict[str, Any]) -> dict[str, Any]:
    """Inspect the collector product's existing rich content (top-level wins)."""
    top = product.get("richContent")
    attrs = normalized_product_attributes(product)
    if isinstance(top, (str, dict)) and str(top).strip():
        top_state = rich_content_ai.inspect_rich_content({}, [], {"rich_content_json": top})
        if top_state.get("valid"):
            return top_state
        attr_state = rich_content_ai.inspect_rich_content({}, attrs, {})
        if attr_state.get("valid"):
            return attr_state
        return top_state
    state = rich_content_ai.inspect_rich_content({}, attrs, {})
    if state.get("exists"):
        return state
    for key in _RICH_ALT_KEYS:
        candidate = product.get(key)
        if isinstance(candidate, (str, dict)) and str(candidate).strip():
            return rich_content_ai.inspect_rich_content({}, [], {"rich_content_json": candidate})
    return state


def collector_content_locked(product: dict[str, Any]) -> str:
    """Return a rejection reason when catalog evidence locks content to plain text."""
    evidence = product.get("contentEvidence") if isinstance(product.get("contentEvidence"), dict) else {}
    mode = str(evidence.get("mode") or "").strip().lower()
    if mode == "plain_description":
        return "商品内容证据为纯文本描述（contentEvidence.mode=plain_description），不能应用富内容"
    if mode == "none":
        return "商品内容证据标记为无富内容（contentEvidence.mode=none），不能应用富内容"
    return ""


def select_collector_images(product: dict[str, Any], *, max_images: int = 4,
                            fetch: Any = None, image_source: str = "all") -> dict[str, Any]:
    """Safe collector original-image selection (own images only, public HTTPS).

    ``image_source`` selects the candidate order: ``main`` (主图优先，细节图补齐),
    ``detail`` (细节图优先，不足回退主图并附 ``fallbackNote``), ``all`` (主图+细节图).
    """
    source = str(image_source or "all").strip().lower()
    if source not in {"main", "detail", "all"}:
        source = "all"
    data, _gallery = build_collector_product_data(product)
    info = data["info"]
    attrs = data["attrs"]
    excluded = _collector_excluded_urls(product)
    candidates = collector_source_images(product, source)
    detail_bases = {
        url.split("?", 1)[0].split("#", 1)[0]
        for url in _raw_url_list(product.get("detailImages"))
    }
    selection = product_context.select_original_images(
        info, attrs, candidates,
        excluded_urls=sorted(excluded),
        fetch=fetch or _safe_fetch_image_bytes,
        max_images=max_images,
        allow_url=collector_url_allowed,
    )
    fallback_note = ""
    if source == "detail":
        selected = list(selection.get("selected") or [])
        detail_count = sum(
            1 for row in selected
            if str(row.get("url") or "").split("?", 1)[0].split("#", 1)[0] in detail_bases
        )
        main_used = len(selected) - detail_count
        if main_used > 0:
            fallback_note = (
                f"细节图不足（detailImages 可用 {detail_count} 张），"
                f"已按模板回退使用 {main_used} 张商品主图"
            )
            selection["notes"] = list(selection.get("notes") or []) + [fallback_note]
    selection["imageSource"] = source
    selection["fallbackNote"] = fallback_note
    return selection


def summarize_rich_content(*, layout: str, block_count: int, image_count: int) -> str:
    if str(layout or "").lower() == "text" or not image_count:
        return f"V03 富内容：{int(block_count)} 块纯文本"
    return f"V03 富内容：{int(block_count)} 块 / {int(image_count)} 张原图"


def build_rich_preview(generated: dict[str, Any]) -> dict[str, Any]:
    blocks_out: list[dict[str, Any]] = []
    for block in generated.get("blocks") or []:
        entry: dict[str, Any] = {}
        for key in ("image_id", "url", "title", "text", "fact_ids"):
            value = block.get(key)
            if value not in (None, "", []):
                entry[key] = value
        blocks_out.append(entry)
    omitted_out: list[dict[str, Any]] = []
    for row in (generated.get("omitted") or [])[:10]:
        if not isinstance(row, dict):
            continue
        item = {key: row.get(key) for key in ("image_id", "reason") if row.get(key) not in (None, "")}
        if item:
            omitted_out.append(item)
    image_blocks = sum(1 for block in generated.get("blocks") or [] if block.get("image_id"))
    image_count = len(generated.get("delivered") or []) if generated.get("layout") != "text" else 0
    if image_blocks:
        image_count = image_blocks
    document = generated.get("document") or {}
    digest = hashlib.sha256(
        json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "blocks": blocks_out,
        "omitted": omitted_out,
        "layout": generated.get("layout") or "text",
        "imageCount": image_count,
        "warnings": list(generated.get("warnings") or []),
        "documentDigest": digest,
    }


def build_rich_meta(generated: dict[str, Any]) -> dict[str, Any]:
    document = generated.get("document") or {}
    model = generated.get("model") or {}
    preview_model = {
        key: model.get(key)
        for key in ("provider", "model", "protocol", "promptVersion", "actualImageCount",
                    "degradeReason", "fallbackCalls")
        if model.get(key) not in (None, "", 0, False)
    }
    preview = build_rich_preview(generated)
    return {
        "version": document.get("version", 0.3),
        "blockCount": len(generated.get("blocks") or []),
        "imageCount": preview["imageCount"],
        "layout": generated.get("layout") or "text",
        "model": preview_model,
        "degradeReason": generated.get("degradeReason") or "",
    }


def rich_document_digest(document_or_json: Any) -> str:
    parsed = document_or_json
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except (ValueError, RecursionError):
            parsed = parsed
    try:
        payload = json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        payload = str(parsed)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def rich_document_block_count(document: Any) -> int:
    if not isinstance(document, dict):
        return 0
    count = 0
    content = document.get("content")
    for widget in content if isinstance(content, list) else []:
        if not isinstance(widget, dict):
            continue
        name = widget.get("widgetName")
        if name == "raTextBlock":
            count += 1
        elif name == "raShowcase":
            blocks = widget.get("blocks")
            if isinstance(blocks, list):
                count += len(blocks)
    return count


def rich_value_from_generated(generated: dict[str, Any]) -> str:
    rich_json = catalog_normalize.rich_content_to_json(generated.get("document"))
    if not rich_json:
        raise RichContentInvalid("富内容标准化失败：文档为空")
    return rich_json


def _walk_widget_names(node: Any) -> list[str]:
    names: list[str] = []
    if isinstance(node, dict):
        name = node.get("widgetName")
        if isinstance(name, str):
            names.append(name)
        for value in node.values():
            names.extend(_walk_widget_names(value))
    elif isinstance(node, list):
        for value in node:
            names.extend(_walk_widget_names(value))
    return names


def validate_rich_content_value(raw_value: Any) -> str:
    """Validate a client-provided richContent selection and return compact V03 JSON."""
    from ..rich_content import service as rich_service
    from ..rich_content.service import RichContentError

    if isinstance(raw_value, str):
        text = raw_value.strip()
        if not text:
            raise RichContentInvalid("富内容为空")
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise RichContentInvalid("富内容不是合法 JSON") from exc
    elif isinstance(raw_value, dict):
        try:
            parsed = json.loads(json.dumps(raw_value, ensure_ascii=False))
        except (TypeError, ValueError) as exc:
            raise RichContentInvalid("富内容不是合法 JSON 对象") from exc
    else:
        raise RichContentInvalid("富内容必须是 V03 JSON 对象")
    if not isinstance(parsed, dict):
        raise RichContentInvalid("富内容必须是 JSON 对象")
    version_raw = parsed.get("version")
    if isinstance(version_raw, str):
        raise RichContentInvalid("富内容版本号必须是数字 0.3，不能使用旧字符串版本")
    if isinstance(version_raw, bool) or not isinstance(version_raw, (int, float)):
        raise RichContentInvalid("富内容 version 必须为数字 0.3")
    if float(version_raw) != 0.3:
        raise RichContentInvalid("富内容 version 必须为数字 0.3")
    if not isinstance(parsed.get("content"), list) or not parsed.get("content"):
        raise RichContentInvalid("富内容缺少 content 数组")
    if "raImageList" in _walk_widget_names(parsed):
        raise RichContentInvalid("富内容不得包含旧版 raImageList 组件")
    try:
        normalized = rich_service.normalize_document(parsed)
        rich_service.validate_rich_schema(normalized)
        rich_json = catalog_normalize.rich_content_to_json(normalized)
        if not rich_json:
            raise RichContentInvalid("富内容标准化后为空")
        sanitized = json.loads(rich_json)
        if "raImageList" in _walk_widget_names(sanitized):
            raise RichContentInvalid("富内容不得包含旧版 raImageList 组件")
        final_doc = rich_service.normalize_document(sanitized)
        rich_service.validate_rich_schema(final_doc)
        if float(final_doc.get("version", 0)) != 0.3:
            raise RichContentInvalid("富内容 version 必须为数字 0.3")
        rich_json = catalog_normalize.rich_content_to_json(final_doc)
        if not rich_json:
            raise RichContentInvalid("富内容标准化后为空")
        return rich_json
    except RichContentInvalid:
        raise
    except RichContentError as exc:
        raise RichContentInvalid(f"富内容校验未通过：{exc}") from exc
    except (ValueError, TypeError) as exc:
        raise RichContentInvalid(f"富内容校验未通过：{exc}") from exc
