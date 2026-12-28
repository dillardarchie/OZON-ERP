"""采集箱（未上架）Ozon 内容评分只读预估。

口径复用 ``content_optimizer.scoring`` 的规则内核（media 45 + text 25 +
other_attributes 30，总分保留 1 位小数），只把「采集箱商品当前数据」适配成
评分输入；不调用 Ozon 官方评分接口、不写数据库、不触发 AI。

属性分母优先取本地类目 schema（排除媒体/文本/富内容等非「其他属性」系统字段）；
本地缺类目 schema 时明确降级为 ``schemaStatus="missing_schema"``（待补类目），
属性分按 0 计而不是瞎猜分母。预览只读、不改变商品。
"""
from __future__ import annotations

import re
from html import unescape
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..category import service as category_service
from ..content_optimizer.scoring import engine as scoring_engine
from ..content_optimizer.scoring import spec as scoring_spec
from . import attribute_status as attribute_status_module
from . import normalize as catalog_normalize
from .models import Product

PREVIEW_VERSION = f"collect-content-score/v1+{scoring_spec.RULE_VERSION}"
MAX_PREVIEW_ITEMS = 500

# 非「其他属性」计分项的字段：媒体/文本/富内容/标签镜像。其余类目属性都计入分母。
_EXCLUDED_ATTRIBUTE_IDS: frozenset[int] = frozenset({
    4191,   # 简介（文本）
    11254,  # 富内容（文本）
    21841,  # 视频：链接（媒体）
    21845,  # 视频封面：链接（媒体）
    4194,   # 图片
    4195,   # 图片（第 3 张起）
})

_TAG_RE = re.compile(r"<[^>]{0,500}>")
_WS_RE = re.compile(r"\s+")


# ============================================================================
# 商品数据读取辅助（enrichment_service 也复用这些口径）
# ============================================================================


def positive_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    text = str(value).strip()
    if not text:
        return 0
    try:
        number = int(float(text))
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def normalize_attribute_id(value: Any) -> int:
    return positive_int(value)


def normalize_title(value: Any) -> str:
    """属性/特征名规范化（中俄英文按大小写与 ё/е 归一）。"""
    text = str(value or "").casefold().replace("ё", "е")
    return _WS_RE.sub(" ", text).strip(" :：,，;；")


def plain_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = unescape(_TAG_RE.sub(" ", value))
    return _WS_RE.sub(" ", text).strip()


def _url_list(value: Any) -> list[str]:
    if value is None:
        return []
    rows = value if isinstance(value, list) else [value]
    urls: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            row = row.get("url") or row.get("src") or row.get("image") or row.get("file_name") or ""
        if isinstance(row, str):
            text = row.strip()
            if text.startswith(("http://", "https://")):
                urls.append(text)
    return urls


def image_urls(product: dict[str, Any]) -> list[str]:
    """images + detailImages 去重（按去查询串的 URL 去重，保留首个完整 URL）。"""
    result: list[str] = []
    seen: set[str] = set()
    for key in ("images", "detailImages"):
        for url in _url_list(product.get(key)):
            base = url.split("?", 1)[0].split("#", 1)[0]
            if base in seen:
                continue
            seen.add(base)
            result.append(url)
    return result


def _attribute_values(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """单个属性项 → 非空值列表 [{value, dictionary_value_id}]。"""
    values: list[dict[str, Any]] = []
    raw_values = entry.get("values")
    if isinstance(raw_values, list):
        for item in raw_values:
            if not isinstance(item, dict):
                if str(item or "").strip():
                    values.append({"value": str(item).strip(), "dictionary_value_id": 0})
                continue
            dictionary_id = positive_int(
                item.get("dictionary_value_id")
                or item.get("dictionaryValueId")
                or item.get("value_id")
            )
            text = str(item.get("value") or item.get("name") or "").strip()
            if dictionary_id or text:
                values.append({"value": text, "dictionary_value_id": dictionary_id})
    if not values:
        dictionary_id = positive_int(
            entry.get("dictionary_value_id")
            or entry.get("dictionaryValueId")
            or entry.get("value_id")
        )
        text = str(
            entry.get("value")
            or entry.get("sourceValue")
            or entry.get("source_value")
            or ""
        ).strip()
        if dictionary_id or text:
            values.append({"value": text, "dictionary_value_id": dictionary_id})
    return values


def product_attribute_map(product: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
    """商品 attributes → {属性 ID: 值列表}（同一 ID 多行合并，保留原始条数信息）。"""
    mapping: dict[int, list[dict[str, Any]]] = {}
    rows = product.get("attributes")
    if not isinstance(rows, list):
        return mapping
    for row in rows:
        if not isinstance(row, dict):
            continue
        attribute_id = normalize_attribute_id(
            row.get("id") or row.get("attrId") or row.get("attribute_id")
        )
        if not attribute_id:
            continue
        values = _attribute_values(row)
        if values:
            mapping.setdefault(attribute_id, []).extend(values)
    return mapping


def product_attribute_rows(product: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
    """按属性 ID 汇总原始属性项（用于检测单值属性重复条目）。"""
    grouping: dict[int, list[dict[str, Any]]] = {}
    rows = product.get("attributes")
    if not isinstance(rows, list):
        return grouping
    for row in rows:
        if not isinstance(row, dict):
            continue
        attribute_id = normalize_attribute_id(
            row.get("id") or row.get("attrId") or row.get("attribute_id")
        )
        if not attribute_id:
            continue
        grouping.setdefault(attribute_id, []).append(row)
    return grouping


def unfilled_source_values(product: dict[str, Any]) -> dict[str, list[str]]:
    """未带属性 ID 的来源特征（attributes 里 id 为空 + extra.characteristics）按名称归集。"""
    result: dict[str, list[str]] = {}

    def add(title: Any, values: list[str]) -> None:
        key = normalize_title(title)
        if not key or not values:
            return
        bucket = result.setdefault(key, [])
        for value in values:
            if value and value not in bucket:
                bucket.append(value)

    rows = product.get("attributes")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            if normalize_attribute_id(row.get("id") or row.get("attrId") or row.get("attribute_id")):
                continue
            title = row.get("name") or row.get("title") or ""
            texts = [item["value"] for item in _attribute_values(row) if item.get("value")]
            if texts:
                add(title, texts)

    characteristics = product.get("characteristics")
    if not isinstance(characteristics, list):
        extra = product.get("extra") if isinstance(product.get("extra"), dict) else {}
        characteristics = extra.get("characteristics")
    if isinstance(characteristics, list):
        for row in characteristics:
            if not isinstance(row, dict):
                continue
            title = row.get("title") or row.get("name") or ""
            raw_values = row.get("values") if isinstance(row.get("values"), list) else []
            texts = [str(item.get("value") if isinstance(item, dict) else item or "").strip() for item in raw_values]
            if not [t for t in texts if t]:
                value = row.get("value")
                if isinstance(value, list):
                    texts = [str(item).strip() for item in value]
                else:
                    texts = [str(value or "").strip()]
            texts = [t for t in texts if t]
            if texts:
                add(title, texts)
    return result


def description_text(product: dict[str, Any]) -> tuple[str, str]:
    """返回 (纯文本描述, 来源)：优先顶层 description，为空时回退属性 4191。"""
    raw = product.get("description")
    text = plain_text(raw) if isinstance(raw, str) else ""
    if text:
        return text, "description"
    attrs = product_attribute_map(product)
    for entry in attrs.get(scoring_spec.ANNOTATION_ATTRIBUTE_ID) or []:
        value = plain_text(entry.get("value") or "")
        if value:
            return value, "attribute:4191"
    return "", ""


def has_rich_content(product: dict[str, Any]) -> bool:
    try:
        if catalog_normalize.rich_content_to_json(product.get("richContent")):
            return True
    except Exception:  # noqa: BLE001 - 脏富内容不影响评分
        pass
    attrs = product_attribute_map(product)
    return any(
        str(entry.get("value") or "").strip() or entry.get("dictionary_value_id")
        for entry in attrs.get(scoring_spec.RICH_CONTENT_ATTRIBUTE_ID) or []
    )


def has_video(product: dict[str, Any]) -> bool:
    for key in ("videos", "videoList", "coverVideoUrl"):
        if _url_list(product.get(key)):
            return True
    for candidate in (product.get("coverVideoUrl"), product.get("videoUrl")):
        if isinstance(candidate, str) and candidate.strip():
            return True
    attrs = product_attribute_map(product)
    for attr_id in scoring_spec.VIDEO_ATTRIBUTE_IDS:
        if any(str(v.get("value") or "").strip() or v.get("dictionary_value_id") for v in attrs.get(attr_id) or []):
            return True
    return False


def is_attribute_filled(attr: dict[str, Any], values: list[dict[str, Any]] | None) -> bool:
    """按类目 schema 判断属性是否已填：字典属性需有合法字典值 ID。"""
    if not values:
        return False
    dictionary_required = positive_int(attr.get("dictionary_id")) > 0
    if dictionary_required:
        return any(positive_int(value.get("dictionary_value_id")) > 0 for value in values)
    return any(
        positive_int(value.get("dictionary_value_id")) > 0
        or str(value.get("value") or "").strip()
        for value in values
    )


# ============================================================================
# 类目 schema
# ============================================================================


def schema_status_label(status: str) -> str:
    return {
        "ready": "类目属性已就绪",
        "missing_category": "待补类目：未匹配类目（缺少类目 ID）",
        "missing_schema": "待补类目：本地缺少类目属性定义",
    }.get(status, status)


def load_schema_attributes(
    session: Session | None,
    product: dict[str, Any],
    cache: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
) -> tuple[str, list[dict[str, Any]], str]:
    """读取本地类目 schema → (schemaStatus, attrs, note)。永不访问外网。"""
    desc_id = positive_int(product.get("descriptionCategoryId") or product.get("description_category_id"))
    type_id = positive_int(product.get("typeId") or product.get("type_id"))
    if not desc_id or not type_id:
        return "missing_category", [], schema_status_label("missing_category")
    key = (desc_id, type_id)
    if cache is not None and key in cache:
        attrs = cache[key]
    else:
        attrs = []
        if session is not None:
            try:
                attrs = category_service.get_attributes_with_dict(session, desc_id, type_id)
            except Exception:  # noqa: BLE001 - 本地读取失败安全降级
                attrs = []
        if cache is not None:
            cache[key] = attrs
    if not attrs:
        return "missing_schema", [], schema_status_label("missing_schema")
    return "ready", attrs, schema_status_label("ready")


def scored_schema_attributes(schema_attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for attr in schema_attrs:
        if not isinstance(attr, dict):
            continue
        attr_id = normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
        if not attr_id or attr_id in _EXCLUDED_ATTRIBUTE_IDS:
            continue
        result.append({**attr, "id": attr_id})
    return result


def attribute_display_name(attr: dict[str, Any]) -> str:
    return str(attr.get("name_zh") or attr.get("name") or attr.get("name_ru") or attr.get("id") or "")


# ============================================================================
# 评分
# ============================================================================


def _next_image_target(count: int) -> int | None:
    for target in (1, 3, 5, 8):
        if count < target:
            return target
    return None


def _empty_attributes_detail() -> dict[str, Any]:
    return {
        "filled": 0,
        "total": 0,
        "ratio": 0.0,
        "missingRequired": [],
        "missingScored": [],
        "estimated": False,
    }


def _has_attribute_id(attr: dict[str, Any]) -> int:
    return normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))


def _evaluate_score_state(
    product: dict[str, Any],
    schema_status: str,
    scored_attrs: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (state, 评估明细)。"""
    images = image_urls(product)
    desc, desc_source = description_text(product)
    rich = has_rich_content(product)
    video = has_video(product)

    attr_detail = _empty_attributes_detail()
    filled_ids: set[int] = set()
    present = product_attribute_map(product)
    if schema_status == "ready" and scored_attrs:
        total = len(scored_attrs)
        for attr in scored_attrs:
            attr_id = _has_attribute_id(attr)
            # 只按已落到 attributes 的结构化属性计分；未映射的原始特征不虚增分数，
            # 是否可转成正式属性由 enrichment 建议并审核应用。
            if is_attribute_filled(attr, present.get(attr_id)):
                filled_ids.add(attr_id)
        missing_required = [
            {
                "id": _has_attribute_id(attr),
                "name": attribute_display_name(attr),
                "dictionary": positive_int(attr.get("dictionary_id")) > 0,
            }
            for attr in scored_attrs
            if (attr.get("is_required") or attr.get("required")) and _has_attribute_id(attr) not in filled_ids
        ]
        missing_scored = [
            {
                "id": _has_attribute_id(attr),
                "name": attribute_display_name(attr),
                "required": bool(attr.get("is_required") or attr.get("required")),
                "dictionary": positive_int(attr.get("dictionary_id")) > 0,
            }
            for attr in scored_attrs
            if _has_attribute_id(attr) not in filled_ids
        ]
        attr_detail = {
            "filled": len(filled_ids),
            "total": total,
            "ratio": round(len(filled_ids) / total, 4) if total else 0.0,
            "missingRequired": missing_required,
            "missingScored": missing_scored,
            "estimated": False,
        }

    state = {
        "image_count": len(images),
        "has_video": video,
        "description_len": len(desc),
        "has_rich_content": rich,
        "attributes_filled": attr_detail["filled"],
        "attributes_total": attr_detail["total"],
    }
    detail = {
        "descriptionSource": desc_source,
        "imageCount": len(images),
        "hasVideo": video,
        "descriptionLength": len(desc),
        "hasRichContent": rich,
        "attributes": attr_detail,
        "filledIds": filled_ids,
    }
    return state, detail


def _build_gaps(
    state: dict[str, Any],
    schema_status: str,
    scored_attrs: list[dict[str, Any]],
    attr_detail: dict[str, Any],
) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    image_count = int(state["image_count"])
    has_vid = bool(state["has_video"])
    desc_len = int(state["description_len"])
    rich = bool(state["has_rich_content"])

    # ---- 媒体 ----
    media_now = scoring_engine.media_points(image_count, has_vid)
    if image_count < scoring_spec.RECOMMENDED_IMAGES:
        target = scoring_spec.RECOMMENDED_IMAGES
        after = scoring_engine.media_points(target, has_vid)
        delta = scoring_engine.round_half_up(after - media_now, 1)
        next_target = _next_image_target(image_count)
        next_gain = 0.0
        if next_target is not None:
            next_gain = scoring_engine.round_half_up(
                scoring_engine.media_points(next_target, has_vid) - media_now, 1
            )
        label = (
            f"图片不足：当前 {image_count} 张，"
            f"下一档需 {next_target} 张（还差 {(next_target or target) - image_count} 张，"
            f"+{next_gain} 分）；补齐 8 张共可 +{delta} 分"
            if next_target is not None
            else f"图片不足：当前 {image_count} 张"
        )
        gaps.append({
            "id": "media.images",
            "module": "media",
            "code": "media.images",
            "label": label,
            "current": image_count,
            "target": target,
            "nextTarget": next_target,
            "missing": max(0, (next_target or target) - image_count),
            "deltaPoints": delta,
            "action": "generate_images",
            "auto": False,
            "blocked": "图片/视频生成待接入影策",
        })
    if not has_vid:
        delta_video = scoring_engine.round_half_up(
            scoring_engine.media_points(scoring_spec.RECOMMENDED_IMAGES, True)
            - scoring_engine.media_points(scoring_spec.RECOMMENDED_IMAGES, False),
            1,
        )
        gaps.append({
            "id": "media.video",
            "module": "media",
            "code": "media.video",
            "label": f"缺少视频：补充 1 个商品视频可 +{delta_video} 分（8 图 + 视频可达 45 分）",
            "current": 0,
            "target": 1,
            "deltaPoints": delta_video,
            "action": "generate_video",
            "auto": False,
            "blocked": "图片/视频生成待接入影策",
        })

    # ---- 文本 ----
    text_now = scoring_engine.text_points(desc_len, rich)
    if desc_len < scoring_spec.DESCRIPTION_MIN_CHARS:
        after = scoring_engine.text_points(scoring_spec.DESCRIPTION_MIN_CHARS, rich)
        delta = scoring_engine.round_half_up(after - text_now, 1)
        rich_note = "（已有富内容）" if rich else ""
        gaps.append({
            "id": "text.description",
            "module": "text",
            "code": "text.description",
            "label": (
                f"描述不足 101 字符：当前 {desc_len} 字符，还差 "
                f"{scoring_spec.DESCRIPTION_MIN_CHARS - desc_len} 字符可达 101–500 字档，"
                f"可 +{delta} 分{rich_note}"
            ),
            "current": desc_len,
            "target": scoring_spec.DESCRIPTION_MIN_CHARS,
            "deltaPoints": delta,
            "action": "ai_write_description",
            "auto": True,
        })
    elif desc_len > 500 and not rich:
        after = scoring_engine.text_points(501, True)
        delta = scoring_engine.round_half_up(after - text_now, 1)
        gaps.append({
            "id": "text.rich_or_length",
            "module": "text",
            "code": "text.rich_or_length",
            "label": (
                f"描述超过 500 字符且无富内容：当前 {desc_len} 字符；"
                f"补充富内容或精简至 101–500 字可 +{delta} 分"
            ),
            "current": desc_len,
            "target": 500,
            "deltaPoints": delta,
            "action": "rich_text_builder",
            "auto": True,
        })

    # ---- 其他属性 ----
    attr_now = scoring_engine.attribute_points(
        state["attributes_filled"], state["attributes_total"]
    )
    if schema_status != "ready":
        gaps.append({
            "id": "other_attributes.schema",
            "module": "other_attributes",
            "code": "other_attributes.schema",
            "label": (
                f"{schema_status_label(schema_status)}："
                "无法确定属性计分分母，属性分暂按 0 计；请先完善/同步类目与属性定义"
            ),
            "current": state["attributes_filled"],
            "target": None,
            "deltaPoints": 0.0,
            "action": "manual_review",
            "auto": False,
        })
    else:
        total = int(state["attributes_total"])
        filled = int(state["attributes_filled"])
        if total > 0 and attr_now < scoring_spec.MODULE_MAX_POINTS["other_attributes"]:
            ratio = filled / total
            if ratio <= scoring_spec.ATTRIBUTE_LOW_RATIO:
                need_filled = int(total * scoring_spec.ATTRIBUTE_LOW_RATIO) + 1
                tier_label = ">15% 档"
            elif ratio < scoring_spec.ATTRIBUTE_MID_RATIO:
                need_filled = int(-(-total * scoring_spec.ATTRIBUTE_MID_RATIO // 1))  # ceil
                tier_label = "≥50% 档"
            else:
                need_filled = int(total * scoring_spec.ATTRIBUTE_TOP_RATIO) + 1
                tier_label = ">70% 档"
            need_filled = min(total, need_filled)
            after = scoring_engine.attribute_points(need_filled, total)
            delta = scoring_engine.round_half_up(after - attr_now, 1)
            missing_names = [row["name"] for row in attr_detail["missingScored"]]
            gaps.append({
                "id": "other_attributes.fill",
                "module": "other_attributes",
                "code": "other_attributes.fill",
                "label": (
                    f"属性不足：已填 {filled}/{total}；再填 {max(0, need_filled - filled)} 项"
                    f"（达到 {need_filled}/{total}，{tier_label}）可 +{delta} 分"
                ),
                "current": filled,
                "target": need_filled,
                "deltaPoints": delta,
                "action": "attribute_suggest",
                "auto": True,
                "attributes": missing_names[:20],
            })
    return gaps


def score_product(
    product: dict[str, Any],
    *,
    session: Session | None = None,
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
    evaluator: attribute_status_module.AttributeStatusEvaluator | None = None,
    include_status: bool = True,
) -> dict[str, Any]:
    """单商品只读预估评分（不写库、不调 AI）。"""
    schema_status, schema_attrs, schema_note = load_schema_attributes(
        session, product, schema_cache
    )
    scored_attrs = scored_schema_attributes(schema_attrs)
    state, detail = _evaluate_score_state(product, schema_status, scored_attrs)

    media_points = scoring_engine.round_half_up(
        scoring_engine.media_points(state["image_count"], state["has_video"]), 1
    )
    text_points = scoring_engine.round_half_up(
        scoring_engine.text_points(state["description_len"], state["has_rich_content"]), 1
    )
    attribute_points = scoring_engine.round_half_up(
        scoring_engine.attribute_points(state["attributes_filled"], state["attributes_total"]), 1
    )
    total = scoring_engine.total_points(state)
    grade = scoring_spec.grade_for(total)
    gaps = _build_gaps(state, schema_status, scored_attrs, detail["attributes"])

    images = image_urls(product)
    missing_images = max(0, scoring_spec.RECOMMENDED_IMAGES - len(images))
    media_limited = bool(missing_images > 0 or not state["has_video"])
    media_detail = {
        "imageCount": len(images),
        "hasVideo": bool(state["has_video"]),
        "imageTarget": scoring_spec.RECOMMENDED_IMAGES,
        "missingImages": missing_images,
        "videoMissing": not bool(state["has_video"]),
        "limited": media_limited,
        "generationAvailable": False,
        "note": (
            "图片/视频不足：图片/视频生成待接入影策，本次仅提示缺口"
            if media_limited
            else "图片与视频已满足满分条件"
        ),
    }

    status_payload: dict[str, Any] = {}
    if include_status:
        try:
            outcome = (evaluator or attribute_status_module.AttributeStatusEvaluator(session=session)).evaluate(product)
            status_payload = {
                "attributeStatus": outcome.get("attributeStatus"),
                "attributeStatusLabel": outcome.get("attributeStatusLabel"),
                "attributeStatusReasons": outcome.get("attributeStatusReasons") or [],
            }
        except Exception as exc:  # noqa: BLE001 - 状态评估异常不阻断评分
            status_payload = {
                "attributeStatus": None,
                "attributeStatusLabel": "",
                "attributeStatusReasons": [],
                "attributeStatusError": str(exc)[:160],
            }
    blockers = (
        list(status_payload.get("attributeStatusReasons") or [])
        if status_payload.get("attributeStatus") == "action"
        else []
    )

    return {
        "productId": product.get("id"),
        "previewVersion": PREVIEW_VERSION,
        "score": total,
        "grade": grade,
        "groups": [
            {
                "key": "media",
                "name": scoring_spec.module_name("media"),
                "points": media_points,
                "maxPoints": scoring_spec.MODULE_MAX_POINTS["media"],
                "percent": round(media_points / scoring_spec.MODULE_MAX_POINTS["media"] * 100, 1),
            },
            {
                "key": "text",
                "name": scoring_spec.module_name("text"),
                "points": text_points,
                "maxPoints": scoring_spec.MODULE_MAX_POINTS["text"],
                "percent": round(text_points / scoring_spec.MODULE_MAX_POINTS["text"] * 100, 1),
            },
            {
                "key": "other_attributes",
                "name": scoring_spec.module_name("other_attributes"),
                "points": attribute_points,
                "maxPoints": scoring_spec.MODULE_MAX_POINTS["other_attributes"],
                "percent": round(attribute_points / scoring_spec.MODULE_MAX_POINTS["other_attributes"] * 100, 1),
            },
        ],
        "state": state,
        "media": media_detail,
        "text": {
            "descriptionLength": detail["descriptionLength"],
            "descriptionSource": detail["descriptionSource"],
            "hasRichContent": detail["hasRichContent"],
            "tier": (
                "empty" if detail["descriptionLength"] < scoring_spec.DESCRIPTION_MIN_CHARS
                else "long" if detail["descriptionLength"] >= scoring_spec.DESCRIPTION_LONG_CHARS
                else "ok"
            ),
        },
        "attributes": detail["attributes"],
        "schemaStatus": schema_status,
        "schemaNote": schema_note,
        "schemaAttributeCount": len(scored_attrs),
        "gaps": gaps,
        "blockers": blockers,
        "mediaLimited": media_limited,
        **status_payload,
        "officialScoring": False,
        "note": "未上架预估：按 Ozon 内容评分规则（媒体 45 + 文本 25 + 其他属性 30）本地估算，非 Ozon 官方评分；上架后以官方评分为准",
    }


def preview_products(
    session: Session,
    product_ids: list[str],
    *,
    include_status: bool = True,
) -> dict[str, Any]:
    """批量只读预估：一次查询商品、共享类目 schema 缓存，避免逐行 N+1。"""
    ids: list[str] = []
    seen: set[str] = set()
    for raw in product_ids or []:
        pid = str(raw or "").strip()
        if pid and pid not in seen:
            seen.add(pid)
            ids.append(pid)
    if not ids:
        return {"items": [], "missingIds": [], "previewVersion": PREVIEW_VERSION}

    from . import service as catalog_service

    rows = session.scalars(select(Product).where(Product.id.in_(ids))).all()
    by_id = {row.id: catalog_service._product_to_dict(row) for row in rows}
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]] = {}
    evaluator = None
    if include_status:
        try:
            evaluator = attribute_status_module.AttributeStatusEvaluator(session)
        except Exception:  # noqa: BLE001 - 规则文件异常时仍可计算评分
            evaluator = None

    items: list[dict[str, Any]] = []
    missing: list[str] = []
    for pid in ids:
        product = by_id.get(pid)
        if product is None:
            missing.append(pid)
            continue
        try:
            card = score_product(
                product,
                session=session,
                schema_cache=schema_cache,
                evaluator=evaluator,
                include_status=include_status,
            )
        except Exception as exc:  # noqa: BLE001 - 单商品评分异常不阻断整批
            card = {
                "productId": pid,
                "previewVersion": PREVIEW_VERSION,
                "score": 0.0,
                "grade": scoring_spec.grade_for(0.0),
                "groups": [],
                "gaps": [],
                "blockers": [],
                "mediaLimited": True,
                "officialScoring": False,
                "error": f"评分计算失败：{type(exc).__name__}: {str(exc)[:160]}",
                "note": "未上架预估：评分计算异常，请检查类目与商品数据",
            }
        items.append(card)
    return {"items": items, "missingIds": missing, "previewVersion": PREVIEW_VERSION}
