"""Bounded product-context request and structured output for the optimizer."""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from . import attributes


def _rich_text(rows: list[dict[str, Any]]) -> list[str]:
    """Bounded existing rich copy for context only; never a verified measurement."""
    result = []
    for row in rows:
        if not isinstance(row, dict) or attributes.positive_id(row.get("id")) != 11254:
            continue
        for value in (row.get("values") or [])[:1]:
            raw = value.get("value") if isinstance(value, dict) else None
            if not isinstance(raw, str) or len(raw) > 100_000:
                continue
            try:
                decoded = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            stack, visited = [decoded], 0
            while stack and visited < 600 and len(result) < 20:
                entry = stack.pop()
                visited += 1
                if isinstance(entry, dict):
                    stack.extend(reversed([v for v in entry.values() if isinstance(v, (list, dict))][:35]))
                    for key in ("content", "title", "text"):
                        v = entry.get(key)
                        if isinstance(v, str) and v.strip() and not re.search(r"[<>]|https?://", v, re.I):
                            result.append(v[:500])
                elif isinstance(entry, list):
                    stack.extend(reversed(entry[:40]))
    return list(dict.fromkeys(result))[:20]


_DIMENSION_NAME = re.compile(r"вес|длин|ширин|высот|диаметр|объ[её]м|габарит|размер", re.I)
_PACKAGING_NAME = re.compile(r"упаковк|пакет|короб", re.I)


def _dimensions(data: dict[str, Any]) -> list[dict[str, Any]]:
    """后台已录入的尺寸/重量：直接喂给模型，别让它靠图片比例去猜。"""
    rows = data.get("attrs") or []
    found: list[dict[str, Any]] = []
    for row in rows[:200]:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")[:120]
        if not name or not _DIMENSION_NAME.search(name):
            continue
        aid = attributes.positive_id(row.get("id") or row.get("attribute_id"))
        raw = [v.get("value") for v in (row.get("values") or []) if isinstance(v, dict)]
        values = [str(v)[:60] for v in (raw or [row.get("value")]) if attributes.valid_fact(v)]
        if not values:
            continue
        found.append({
            "id": aid, "name": name, "values": values[:2],
            "packaging": bool(_PACKAGING_NAME.search(name)),
        })
    for line in attributes._recorded_dimension_lines(data):
        label, _, value = line.partition(":")
        found.append({"id": 0, "name": label.strip(), "values": [value.strip()], "packaging": False})
    return found[:16]


def request(data: dict[str, Any], source: dict[str, Any], rating: dict[str, Any],
            flags: dict[str, bool], outputs: dict[str, Any], images: list[str]) -> dict[str, Any]:
    snapshot = data["attr_info"]
    _, offer, category, type_id = attributes.identity(snapshot)
    facts = []
    for row in data["attrs"][:200]:
        if not isinstance(row, dict):
            continue
        aid = attributes.positive_id(row.get("id") or row.get("attribute_id"))
        if not aid or aid in {4191, 4195, 11254, 21841, 21845, 9048}:
            continue
        vals = [v.get("value") for v in (row.get("values") or []) if isinstance(v, dict)]
        values = [v[:160] for v in (vals or [row.get("value")]) if attributes.valid_fact(v)]
        if values:
            facts.append({"id": aid, "name": str(row.get("name") or "")[:120], "values": values[:4]})
    groups = rating.get("groups")
    gaps = []
    for group in groups[:8] if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        raw = group.get("improve_attributes")
        gaps.append({"key": str(group.get("key") or "")[:60], "rating": group.get("rating"),
                     "improve_at_least": group.get("improve_at_least"), "improve_attributes": [
                         {"id": attributes.positive_id(r.get("id")), "name": str(r.get("name") or "")[:120]}
                         for r in (raw[:40] if isinstance(raw, list) else []) if isinstance(r, dict)]})
    return {"product_info": {"offer_id": offer, "category_id": category, "type_id": type_id,
                             "image_count": len(images), "sku": str(rating.get("sku") or ""),
                             "dimensions": _dimensions(data)},
            "sources": {key: text[:8000] for key, text in attributes.source_texts(data, source).items()},
            "known_facts": facts[:120],
            "reference_only": {"existing_rich_text": _rich_text(data["attrs"])}, "rating_groups": gaps, "optimize_flags": flags,
            "outputs": outputs, "pending_attributes": []}


def parse(raw: str) -> dict[str, Any]:
    if not isinstance(raw, str) or len(raw) > 24000:
        raise ValueError("AI 商品优化回复过长或格式有误")
    text = raw.strip()
    if text.startswith("```") and text.endswith("```") and "\n" in text:
        text = text.split("\n", 1)[1][:-3].strip()
    try:
        result = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError("AI 商品优化未返回有效 JSON") from exc
    if not isinstance(result, dict):
        raise ValueError("AI 商品优化未返回 JSON 对象")
    return result


def copy_text(value: Any, *, minimum: int, maximum: int, single_line: bool = False) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or re.search(r"[<>\x00]|https?://", value, re.I):
        return None
    text = " ".join(value.split()) if single_line else value.strip()
    if not re.search(r"[А-Яа-яЁё]", text) or len(re.sub(r"\s+", "", text)) < minimum:
        return None
    return text


def configured(value: dict[str, Any] | None) -> bool:
    return bool(value and value.get("enabled") and value.get("has_key") and value.get("model"))


_ALLOWED_IMAGE_HOSTS = (".ozone.ru", ".ozon.ru", ".ozonusercontent.com", ".ozonstatic.cn")


def _valid_original_image_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (parts.scheme == "https" and parts.port in (None, 443)
                and not parts.username and not parts.password
                and not parts.query and not parts.fragment and len(url) <= 1000
                and host.endswith(_ALLOWED_IMAGE_HOSTS)
                and bool(re.search(r"\.(?:jpe?g|png|webp)$", parts.path, re.I)))
    except ValueError:
        return False


def vision_images(images: list[str]) -> list[str]:
    result = []
    for url in images:
        if _valid_original_image_url(url) and url not in result:
            result.append(url)
        if len(result) == 4:
            break
    return result


def _url_values(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    urls: list[str] = []
    for item in values:
        if isinstance(item, dict):
            item = item.get("url") or item.get("file_name") or item.get("src")
        if isinstance(item, str) and item.strip():
            urls.append(item.strip())
    return urls


def select_original_images(info: dict[str, Any], attrs: list[dict[str, Any]], gallery: list[str], *,
                           excluded_urls: set[str] | list[str] | None = None,
                           fetch: Any = None, max_images: int = 4,
                           max_bytes: int = 6_000_000,
                           allow_url: Callable[[str], bool] | None = None) -> dict[str, Any]:
    """Pick 1–8 current-SKU original images with URL + 64×64 pixel dedupe.

    Only the current SKU main/gallery list is eligible; color swatches, video covers
    (21845), other variants and this round's AI-generated images are excluded.
    Each candidate is checked for HTTPS/Ozon host whitelist (or ``allow_url`` when a
    caller supplies its own public-URL policy), size and decodability.
    """
    if fetch is None:
        from ..media import images as _storage

        fetch = _storage.fetch_image_bytes
    excluded_reasons: dict[str, str] = {}
    for url in _url_values((info or {}).get("color_image")):
        excluded_reasons.setdefault(url, "color_image")
    for url in _url_values((info or {}).get("video_cover")):
        excluded_reasons.setdefault(url, "video_cover")
    for row in attrs or []:
        if not isinstance(row, dict) or str(row.get("id") or row.get("attribute_id") or "") != "21845":
            continue
        for value in row.get("values") or []:
            if isinstance(value, dict):
                url = value.get("value")
                if isinstance(url, str) and url.strip():
                    excluded_reasons.setdefault(url.strip(), "video_cover")
    for url in excluded_urls or []:
        if isinstance(url, str) and url.strip():
            excluded_reasons.setdefault(url.strip(), "excluded_source")
    max_images = max(1, min(int(max_images), 8))
    url_allowed = allow_url or _valid_original_image_url
    selected: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_fingerprints: set[str] = set()
    for raw_url in list(gallery or []):
        if len(selected) >= max_images:
            break
        url = str(raw_url or "").strip()
        if not url:
            continue
        if not url_allowed(url):
            skipped.append({"url": url[:300], "reason": "url_not_allowed"})
            continue
        if url in excluded_reasons:
            skipped.append({"url": url[:300], "reason": excluded_reasons[url]})
            continue
        if url in seen_urls:
            skipped.append({"url": url[:300], "reason": "duplicate_url"})
            continue
        seen_urls.add(url)
        try:
            raw = fetch(url)
        except Exception as exc:  # noqa: BLE001 - unreadable source is skipped with reason
            skipped.append({"url": url[:300], "reason": f"download_failed:{type(exc).__name__}"})
            continue
        if not raw:
            skipped.append({"url": url[:300], "reason": "download_failed"})
            continue
        if len(raw) > max_bytes:
            skipped.append({"url": url[:300], "reason": "too_large"})
            continue
        try:
            import hashlib
            import io
            from PIL import Image, ImageOps

            with Image.open(io.BytesIO(raw)) as image:
                if getattr(image, "is_animated", False):
                    raise ValueError("animated")
                if image.width * image.height > 25_000_000:
                    raise ValueError("pixels")
                frame = ImageOps.exif_transpose(image).convert("RGB")
                fingerprint = hashlib.sha256(frame.resize((64, 64)).tobytes()).hexdigest()
            digest = hashlib.sha256(raw).hexdigest()
        except Exception as exc:  # noqa: BLE001 - undecodable source is skipped with reason
            skipped.append({"url": url[:300], "reason": "decode_failed"})
            continue
        if fingerprint in seen_fingerprints:
            skipped.append({"url": url[:300], "reason": "duplicate_image"})
            continue
        seen_fingerprints.add(fingerprint)
        selected.append({
            "id": f"p{len(selected) + 1}", "image_id": f"p{len(selected) + 1}",
            "index": len(selected) + 1, "url": url,
            "sha256": digest, "fingerprint": fingerprint, "bytes": len(raw),
        })
    count = len(selected)
    notes: list[str] = []
    if count == 0:
        notes.append("缺少可用于图文的有效原图，请补充清晰商品原图后再生成富内容。")
    elif count <= 2:
        notes.append(f"有效原图仅 {count} 张，将生成 {count} 块图文并标记人工复核。")
    return {
        "selected": selected, "skipped": skipped, "targetCount": max_images,
        "validCount": count, "manualReview": 1 <= count <= 2,
        "needsManualReview": 1 <= count <= 2, "notes": notes,
    }


def fact_basis(data: dict[str, Any], source: dict[str, Any] | None = None) -> dict[str, str]:
    """Structured facts the model may cite as ``fact_ids`` and use for number grounding."""
    basis: dict[str, str] = {}
    info = data.get("info") or {}
    description = data.get("description") or {}
    for key, text in attributes.source_texts(data, source or {}).items():
        if isinstance(text, str) and text.strip():
            basis[key] = text[:4000]
    if not basis.get("title") and isinstance(info.get("name"), str) and info["name"].strip():
        basis["title"] = info["name"].strip()[:400]
    if not basis.get("description"):
        desc = description.get("description") or info.get("description")
        if isinstance(desc, str) and desc.strip():
            basis["description"] = desc[:4000]
    for row in (data.get("attrs") or [])[:200]:
        if not isinstance(row, dict):
            continue
        aid = attributes.positive_id(row.get("id") or row.get("attribute_id"))
        if not aid:
            continue
        values = [str(v.get("value")) for v in (row.get("values") or [])
                  if isinstance(v, dict) and attributes.valid_fact(v.get("value"))]
        if values:
            joined = ", ".join(values[:4])[:400]
            basis.setdefault(f"attr:{aid}", joined)
            basis.setdefault(str(aid), joined)
    return basis


_BANNED_RICH = re.compile(
    r"https?://|www\.|<[^>]+>|скидк|акци|распродаж|бесплатн|дешев|\bлучш|гарантир|100\s*%|"
    r"№\s*1|(?<!\w)#1\b|побед|хит продаж|\bцен[аыуе]\b|\bруб\b|₽|\bкупить\b|\bзаказ",
    re.I,
)
_UNSAFE_NEGATION = re.compile(
    r"\bне\s+(?:является|входит|включает|содержит|подходит|относится)\b|不是|并非|不含", re.I
)
_RICH_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def _rich_copy(value: Any, *, minimum: int, maximum: int, single_line: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError("图文文案不是字符串")
    if re.search(r"[<>\x00]|https?://", value, re.I):
        raise ValueError("图文文案包含 HTML 或外链")
    text = " ".join(value.split()) if single_line else value.strip()
    if not minimum <= len(text) <= maximum:
        raise ValueError(f"图文文案长度需在 {minimum}–{maximum} 字符之间")
    if not re.search(r"[А-Яа-яЁё]", text):
        raise ValueError("图文文案必须为俄语")
    if _BANNED_RICH.search(text):
        raise ValueError("图文文案包含禁用内容（外链/价格/促销/绝对承诺等）")
    if _UNSAFE_NEGATION.search(text):
        raise ValueError("图文文案包含未经证实的否定表述")
    return text


def _number_tokens(text: str) -> list[str]:
    return [token.replace(",", ".") for token in _RICH_NUMBER.findall(text or "")]


def _grounded_numbers(text: str, corpus: list[str]) -> bool:
    tokens = _number_tokens(text)
    if not tokens:
        return True
    corpus_numbers: set[str] = set()
    for value in corpus:
        for token in _number_tokens(str(value or "")):
            normalized = token.rstrip("0").rstrip(".") if "." in token else token
            corpus_numbers.add(normalized or "0")
    for token in tokens:
        normalized = token.rstrip("0").rstrip(".") if "." in token else token
        if (normalized or "0") not in corpus_numbers:
            return False
    return True


def _validate_fact_ids(raw: Any, basis: dict[str, str]) -> tuple[list[str], list[str]]:
    if raw in (None, ""):
        return [], list(basis.values())
    if not isinstance(raw, list) or len(raw) > 12 or any(not isinstance(item, str) for item in raw):
        raise ValueError("fact_ids 必须是给定事实键数组")
    fact_ids: list[str] = []
    values: list[str] = []
    for item in raw:
        key = item.strip()
        if not key or key not in basis:
            raise ValueError(f"图文块引用了不存在的 fact_id：{item}")
        if key not in fact_ids:
            fact_ids.append(key)
            values.append(basis[key])
    return fact_ids, values


def _duplicate_key(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.casefold().replace("ё", "е"))).strip()


def _validate_rich_text_fields(row: dict[str, Any], basis: dict[str, str]) -> dict[str, Any]:
    title = _rich_copy(row.get("title"), minimum=1, maximum=120, single_line=True)
    text = _rich_copy(row.get("text"), minimum=12, maximum=2000)
    fact_ids, corpus = _validate_fact_ids(row.get("fact_ids"), basis)
    if not _grounded_numbers(title + " " + text, corpus):
        raise ValueError("图文文案包含无依据数字（需由 fact_ids 对应资料支持）")
    role = str(row.get("role") or "").strip()[:32]
    if role and not re.fullmatch(r"[a-zA-Z_]{2,32}", role):
        role = ""
    return {"title": title, "text": text, "fact_ids": fact_ids, "role": role}


def parse_paired_rich_blocks(raw_blocks: Any, delivered: list[dict[str, Any]], basis: dict[str, str],
                             *, omitted: Any = None, max_blocks: int = 4) -> dict[str, Any]:
    """Parse paired_v1 model output against the actually delivered image list."""
    if not delivered:
        raise ValueError("当前没有实际送达的图片，拒绝 source=image 的图文块")
    by_id = {str(row.get("image_id") or row.get("id")): row for row in delivered}
    max_blocks = max(1, min(int(max_blocks or 4), 8))
    if not isinstance(raw_blocks, list) or not 1 <= len(raw_blocks) <= max_blocks:
        raise ValueError(f"图文块必须为 1–{max_blocks} 块")
    blocks: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    seen_texts: set[str] = set()
    seen_images: set[str] = set()
    for row in raw_blocks:
        if not isinstance(row, dict):
            raise ValueError("图文块格式错误")
        image_id = str(row.get("image_id") or "").strip()
        if image_id not in by_id:
            raise ValueError(f"图文块引用了未实际送达的图片编号：{image_id or '空'}")
        if image_id in seen_images:
            raise ValueError(f"图片编号重复出现：{image_id}")
        seen_images.add(image_id)
        checked = _validate_rich_text_fields(row, basis)
        title_key, text_key = _duplicate_key(checked["title"]), _duplicate_key(checked["text"])
        if title_key in seen_titles:
            raise ValueError("图文块标题重复")
        if text_key in seen_texts:
            raise ValueError("图文块正文重复")
        seen_titles.add(title_key)
        seen_texts.add(text_key)
        blocks.append({**checked, "image_id": image_id,
                       "url": str(by_id[image_id].get("originalUrl") or by_id[image_id].get("url") or ""),
                       "_order": int(by_id[image_id].get("index") or 0)})
    omitted_rows: list[dict[str, str]] = []
    seen_omitted: set[str] = set()
    if omitted not in (None, []):
        if not isinstance(omitted, list):
            raise ValueError("omitted 必须为数组")
        for item in omitted:
            if not isinstance(item, dict):
                raise ValueError("omitted 项格式错误")
            image_id = str(item.get("image_id") or "").strip()
            if image_id not in by_id:
                raise ValueError(f"omitted 引用了未实际送达的图片编号：{image_id or '空'}")
            if image_id in seen_images or image_id in seen_omitted:
                raise ValueError(f"图片编号在 rich_blocks/omitted 中重复：{image_id}")
            reason = item.get("reason")
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 200 or re.search(r"[<>\x00]|https?://", reason, re.I):
                raise ValueError(f"omitted 图片 {image_id} 缺少有效原因")
            seen_omitted.add(image_id)
            omitted_rows.append({"image_id": image_id, "reason": reason.strip()})
    missing = [image_id for image_id in by_id if image_id not in seen_images and image_id not in seen_omitted]
    if missing:
        raise ValueError("模型输出遗漏了已送达图片编号：" + ", ".join(sorted(missing)))
    blocks.sort(key=lambda row: (row["_order"], row["image_id"]))
    for row in blocks:
        row.pop("_order", None)
    return {"blocks": blocks, "omitted": omitted_rows}


def parse_text_rich_blocks(raw_blocks: Any, basis: dict[str, str], *, max_blocks: int = 4) -> list[dict[str, Any]]:
    """Parse text-degraded output: no image ids / image URLs are accepted."""
    max_blocks = max(1, min(int(max_blocks or 4), 8))
    if not isinstance(raw_blocks, list) or not 1 <= len(raw_blocks) <= max_blocks:
        raise ValueError(f"text 降级图文块必须为 1–{max_blocks} 块")
    blocks: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    seen_texts: set[str] = set()
    for row in raw_blocks:
        if not isinstance(row, dict):
            raise ValueError("图文块格式错误")
        if any(key in row for key in ("image_id", "image_index", "image_url", "img", "src")):
            raise ValueError("text 降级（无实际送达图）不允许图片图文块")
        source = row.get("source")
        if isinstance(source, str) and source.startswith("image"):
            raise ValueError("text 降级不允许 source=image 的依据")
        checked = _validate_rich_text_fields(row, basis)
        title_key, text_key = _duplicate_key(checked["title"]), _duplicate_key(checked["text"])
        if title_key in seen_titles or text_key in seen_texts:
            raise ValueError("图文块标题或正文重复")
        seen_titles.add(title_key)
        seen_texts.add(text_key)
        blocks.append(checked)
    return blocks


def rich_blocks(value: Any) -> list[dict[str, str]]:
    blocks = []
    for row in value[:5] if isinstance(value, list) else []:
        if not isinstance(row, dict):
            continue
        title = copy_text(row.get("title"), minimum=1, maximum=120, single_line=True)
        text = copy_text(row.get("text"), minimum=12, maximum=2000)
        if title and text:
            blocks.append({"title": title, "text": text})
    return blocks
