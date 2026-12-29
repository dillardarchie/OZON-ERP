"""采集箱 AI 丰富信息（AI 帮填 / 属性优化）生成与审核应用服务。

设计边界
--------
* 只面向采集箱 ``products`` 表，不写线上商品（online_products）、不自动发布；
* 复用既有 AI 通道 ``shared.ai_service.generate("product_optimization", ...)``、
  ``content_optimizer.product_context`` 的解析/文案校验、``attribute_rules.rule_plan``
  的确定性词表规则，以及本地类目属性/字典校验；不新建第二套 AI 客户端；
* 默认只补缺失：已有有效标题/描述/属性值不改写；只有显式开启
  ``allowRewriteTitle`` / ``allowRewriteDescription`` 才生成改写建议（仍只生成草稿，
  由用户勾选后 apply 才落库）；
* 所有建议都带 ``source`` / ``evidence`` / ``before`` / ``after`` / ``safe``；
* 防编造：字典属性必须命中本地字典值 ID；文本/数值属性需通过类型/长度/单位校验；
  重量、尺寸、认证、保修、国家、厂商、型号等字段不自动补全；AI 属性必须给出来源
  键、原文引用且校验通过；营销词（подарок/новый год/скидка/…）绝不写回标签；
* apply 校验 baseHash（商品版本）防并发覆盖、字段白名单、重新校验值、单值属性只保留
  一个值（顺带修复历史重复属性如 85 品牌），并写 ``extra.enrichmentAudit`` 审计。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from ..category import service as category_service
from ..content_optimizer import attribute_rules, product_context
from ...shared import ai_service
from . import service as catalog_service
from . import content_score
from . import normalize as catalog_normalize
from . import tags as tag_rules

ENRICH_VERSION = "collect-enrich/v1"
MAX_ATTRIBUTE_CANDIDATES = 8
MAX_MARKETING_AUDIT = 20
TITLE_MIN_CHARS = 15

# 禁止自动补全/改写的受保护属性（重量、尺寸、认证、保修、国家、厂商、型号、海关编码等）
_PROTECTED_ATTR_KEYWORDS = (
    "вес", "габарит", "размер", "длина", "ширина", "высота",
    "сертификат", "декларац", "гарант", "срок", "страна", "изготовител",
    "производител", "модель", "артикул", "тн вэд", "тнвэд", "штрихкод",
    "комплект", "упаковк", "масса",
)
_BRAND_NAME_KEYS = {"бренд", "brand", "品牌"}

# 营销/促销词：标签中绝不允许写回；标题/描述生成也拒绝
_MARKETING_PATTERNS = (
    r"подар", r"нов(?:ый|ого|ом|ая|ое|ые|ых)\s+год", r"новогод", r"скидк",
    r"распродаж", r"акци[яиюей]", r"промокод", r"купон", r"хит(?:\s|$|ы|ов)?",
    r"лучш", r"дешев", r"бесплатн", r"день\s+рожд", r"праздник",
    r"\bsale\b", r"\bdiscount\b", r"\bpromo\b", r"\bgift\b", r"\bbest\b",
    r"\bcheap\b", r"\bfree\b", r"гаранти[яиюей]", r"100\s*%", r"№\s*1",
    r"\bтоп\s*\d", r"\b1\s*место\b",
)
_MARKETING_RE = re.compile("|".join(_MARKETING_PATTERNS), re.IGNORECASE)

_TAG_STOPWORDS = {
    "и", "в", "во", "на", "для", "с", "со", "по", "из", "от", "до", "не", "а",
    "но", "как", "это", "или", "при", "без", "под", "над", "про", "что",
    "чтобы", "также", "очень", "его", "ее", "их", "все", "всех", "уже", "же",
    "ли", "бы", "то", "чем", "тем", "этот", "эта", "эти", "этот", "the", "and",
    "for", "with", "new",
}

_HASH_FIELDS = (
    "id", "title", "description", "richContent", "hashtags", "tags", "tagList",
    "attributes", "characteristics", "images", "detailImages", "videos",
    "videoList", "coverVideoUrl", "brand", "descriptionCategoryId", "typeId",
    "categoryMatch", "sku", "offerId", "status", "publishStatus", "ozonProductId",
    "weight", "weightValue", "length", "width", "height",
)


class EnrichmentError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 422,
        code: str = "invalid",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.extra = extra or {}


# ============================================================================
# 基础工具
# ============================================================================


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _norm_label(value: Any) -> str:
    text = str(value or "").casefold().replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _norm_quote(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").casefold().replace("ё", "е")).strip()


def marketing_hits(values: Any) -> list[str]:
    """返回命中的营销词（空列表 = 干净）。"""
    if values is None:
        return []
    if isinstance(values, str):
        texts = [values]
    elif isinstance(values, (list, tuple, set)):
        texts = [str(item or "") for item in values]
    else:
        texts = [str(values)]
    joined = " ".join(texts)
    hits: list[str] = []
    for text in [*texts, joined]:
        for match in _MARKETING_RE.finditer(text):
            token = match.group(0).strip()
            if token and token not in hits:
                hits.append(token)
    return hits


def product_hash(product: dict[str, Any]) -> str:
    """商品内容指纹（用于 apply 的 baseHash 冲突检测；排除审计日志与 updatedAt）。

    只取可审核/写回的内容字段，避免数值列 0 与 0.0、时间戳微秒/时区漂移或写审计
    触发 updated_at 变化造成假冲突；任何内容修改（标题/描述/标签/属性/媒体/类目
    等）都会改变指纹并使旧 baseHash 失效。
    """
    payload: dict[str, Any] = {}
    for key in _HASH_FIELDS:
        if key in product:
            payload[key] = product.get(key)
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _is_protected_attribute(attr: dict[str, Any]) -> str:
    names = " ".join(
        str(attr.get(key) or "").casefold()
        for key in ("name", "name_zh", "name_ru")
    ).replace("ё", "е")
    for keyword in _PROTECTED_ATTR_KEYWORDS:
        if keyword in names:
            return keyword
    return ""


def attribute_is_multiple(attr: dict[str, Any]) -> bool:
    """单值/多值判断：非 collection 即单值；collection 且 max_count==1 仍单值。"""
    collection = bool(attr.get("is_collection") or attr.get("collection"))
    max_count = content_score.positive_int(attr.get("max_value_count"))
    if collection and max_count != 1:
        return True
    return False


def _attr_ozon_type(attr: dict[str, Any]) -> str:
    return str(attr.get("ozon_type") or attr.get("attr_type") or attr.get("type") or "String").lower()


def _validate_title_text(value: Any, *, reject_marketing: bool = True) -> str:
    text = product_context.copy_text(value, minimum=1, maximum=200, single_line=True)
    if not text:
        raise EnrichmentError("标题需为俄语、单行、1–200 字符且不含链接/尖括号", code="invalid_title")
    if reject_marketing and marketing_hits(text):
        raise EnrichmentError("标题包含营销/禁用词，已拒绝", code="title_marketing_words")
    return text


def _validate_description_text(value: Any) -> str:
    text = product_context.copy_text(value, minimum=30, maximum=500)
    if not text:
        raise EnrichmentError(
            "描述需为俄语、101–500 字符且不含链接/HTML/尖括号",
            code="invalid_description",
        )
    if len(text) < 101:
        raise EnrichmentError("描述长度需在 101–500 字符之间", code="description_too_short")
    if marketing_hits(text):
        raise EnrichmentError("描述包含营销/禁用词，已拒绝", code="description_marketing_words")
    return text


def _validate_hashtags_value(value: Any) -> list[str]:
    if isinstance(value, (str, dict)):
        raw_items: Any = value
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        raise EnrichmentError("标签必须为字符串列表", code="invalid_hashtags")
    # 分别检查原始词条，避免营销短语被空白拆开后漏检
    if isinstance(raw_items, str):
        probe = [raw_items]
    elif isinstance(raw_items, dict):
        probe = [str(raw_items.get("value") or raw_items.get("name") or "")]
    else:
        probe = [str(item) for item in raw_items]
    if marketing_hits(probe):
        raise EnrichmentError(
            f"标签包含营销/禁用词（{', '.join(marketing_hits(probe)[:4])}），已拒绝写回",
            code="hashtag_marketing_words",
        )
    for item in probe:
        if re.search(r"[<>\x00]|https?://", item):
            raise EnrichmentError("标签不能包含链接或尖括号", code="invalid_hashtags")
    return tag_rules.normalize_tags(raw_items)


def _dict_match_values(
    source_values: list[str],
    options: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """把原文值精确匹配到本地字典项；返回 (匹配结果, 未匹配词)。"""
    index: dict[str, set[int]] = {}
    by_id: dict[int, dict[str, Any]] = {}
    for option in options:
        option_id = content_score.positive_int(option.get("value_id") or option.get("id"))
        if not option_id:
            continue
        by_id[option_id] = option
        for key in ("value", "value_zh", "value_ru"):
            label = _norm_label(option.get(key))
            if label:
                index.setdefault(label, set()).add(option_id)
    matched: list[dict[str, Any]] = []
    unmatched: list[str] = []
    seen: set[int] = set()
    for raw in source_values:
        key = _norm_label(raw)
        ids = sorted(index.get(key) or [])
        if len(ids) != 1:
            unmatched.append(str(raw))
            continue
        option_id = ids[0]
        if option_id in seen:
            continue
        seen.add(option_id)
        option = by_id[option_id]
        matched.append({
            "dictionary_value_id": option_id,
            "value": str(option.get("value") or option.get("value_ru") or option.get("value_zh") or option_id),
        })
    return matched, unmatched


def _match_plan_labels_to_options(
    labels: list[str],
    options: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """rule_plan 的词典标签 → 官方字典值：先精确匹配，再用唯一 match_option 兜底。"""
    matched, unmatched = _dict_match_values(labels, options)
    if not unmatched:
        return matched, []
    option_map = []
    by_id: dict[int, dict[str, Any]] = {}
    for option in options:
        option_id = content_score.positive_int(option.get("value_id") or option.get("id"))
        if not option_id:
            continue
        by_id[option_id] = option
        option_map.append({"id": option_id, "value": option.get("value") or option.get("value_ru") or option.get("value_zh") or ""})
    still: list[str] = []
    seen = {row["dictionary_value_id"] for row in matched}
    for label in unmatched:
        ids = attribute_rules.match_option(label, option_map)
        ids = [i for i in ids if i in by_id]
        if len(ids) == 1:
            option_id = ids[0]
            if option_id not in seen:
                seen.add(option_id)
                option = by_id[option_id]
                matched.append({
                    "dictionary_value_id": option_id,
                    "value": str(option.get("value") or option.get("value_ru") or option.get("value_zh") or option_id),
                })
        else:
            still.append(label)
    return matched, still


def _validate_non_dict_value(attr: dict[str, Any], raw: Any) -> str:
    value = str(raw if raw is not None else "").strip()
    if not value:
        raise EnrichmentError("属性值不能为空", code="invalid_attribute_value")
    if re.search(r"[<>\x00]|https?://", value):
        raise EnrichmentError("属性值不能包含链接、HTML 或尖括号", code="invalid_attribute_value")
    ozon_type = _attr_ozon_type(attr)
    if "integer" in ozon_type or "int" == ozon_type:
        if not re.fullmatch(r"-?\d{1,10}", value):
            raise EnrichmentError("整数属性只接受数字", code="invalid_attribute_type")
    elif "decimal" in ozon_type or "float" in ozon_type:
        if not re.fullmatch(r"-?\d{1,9}(?:[.,]\d{1,4})?", value):
            raise EnrichmentError("数值属性只接受数字", code="invalid_attribute_type")
    elif len(value) > 200:
        raise EnrichmentError("文本属性值不能超过 200 字符", code="attribute_too_long")
    return value


# ============================================================================
# 类目属性与字典校验（apply 与生成共用）
# ============================================================================


def _load_dict_options(
    session: Session,
    dict_id: int,
    desc_id: int,
    type_id: int,
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    key = (dict_id, desc_id, type_id)
    if key in dict_cache:
        return dict_cache[key]
    options: list[dict[str, Any]] = []
    if session is not None and dict_id > 0:
        try:
            options = category_service.find_dict_values(
                session,
                dict_id,
                type_id=type_id,
                description_category_id=desc_id,
                allow_shared_fallback=True,
            )
        except Exception:  # noqa: BLE001 - 本地字典缺失按空处理（后续跳过/拒绝）
            options = []
    dict_cache[key] = options
    return options


def validate_attribute_values(
    session: Session,
    attr: dict[str, Any],
    raw_value: Any,
    *,
    desc_id: int,
    type_id: int,
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """严格校验一组属性值 → 规范化值列表 [{dictionary_value_id?, value}]。"""
    attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
    multiple = attribute_is_multiple(attr)
    max_count = content_score.positive_int(attr.get("max_value_count"))
    dict_id = content_score.positive_int(attr.get("dictionary_id"))

    if isinstance(raw_value, dict):
        raw_list = [raw_value]
    elif isinstance(raw_value, list):
        raw_list = raw_value
    elif raw_value is None or isinstance(raw_value, bool):
        raw_list = []
    else:
        raw_list = [raw_value]
    if not raw_list:
        raise EnrichmentError("属性值不能为空", code="empty_attribute_value")

    if dict_id > 0:
        options = _load_dict_options(session, dict_id, desc_id, type_id, dict_cache)
        if not options:
            raise EnrichmentError("本地字典缺失，无法校验字典属性值", code="dictionary_missing")
        option_index: dict[int, dict[str, Any]] = {}
        for option in options:
            option_id = content_score.positive_int(option.get("value_id") or option.get("id"))
            if option_id:
                option_index[option_id] = option
        result: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for item in raw_list:
            if isinstance(item, dict):
                option_id = content_score.positive_int(
                    item.get("dictionary_value_id")
                    or item.get("dictionaryValueId")
                    or item.get("value_id")
                    or item.get("id")
                )
                provided_text = str(item.get("value") or "").strip()
            else:
                option_id = 0
                provided_text = str(item or "").strip()
            if option_id:
                option = option_index.get(option_id)
                if not option:
                    raise EnrichmentError(
                        f"字典值 ID {option_id} 不在本地字典 {dict_id} 中",
                        code="dictionary_value_invalid",
                    )
                if provided_text:
                    allowed = {_norm_label(option.get(k)) for k in ("value", "value_zh", "value_ru")}
                    allowed.discard("")
                    if _norm_label(provided_text) not in allowed:
                        raise EnrichmentError(
                            "字典值与字典值 ID 不一致", code="dictionary_value_mismatch"
                        )
            else:
                # 只允许按字典显示值精确匹配，禁止自造字典值
                matched, _ = _dict_match_values([provided_text], [option_index[i] for i in sorted(option_index)])
                if len(matched) != 1:
                    raise EnrichmentError(
                        "字典属性必须提供本地字典中存在的 dictionary_value_id",
                        code="dictionary_value_required",
                    )
                option_id = matched[0]["dictionary_value_id"]
                option = option_index[option_id]
            if option_id in seen_ids:
                continue
            seen_ids.add(option_id)
            result.append({
                "dictionary_value_id": option_id,
                "value": str(option.get("value") or option.get("value_ru") or option.get("value_zh") or option_id),
            })
        if not multiple and len(result) > 1:
            raise EnrichmentError("单值属性只能提交 1 个值", code="single_value_attribute")
        if multiple and max_count > 1 and len(result) > max_count:
            raise EnrichmentError(f"该属性最多允许 {max_count} 个值", code="too_many_attribute_values")
        return result

    result = []
    for item in raw_list:
        raw_text = item.get("value") if isinstance(item, dict) else item
        value = _validate_non_dict_value(attr, raw_text)
        result.append({"value": value})
    if not multiple and len(result) > 1:
        raise EnrichmentError("单值属性只能提交 1 个值", code="single_value_attribute")
    if multiple and max_count > 1 and len(result) > max_count:
        raise EnrichmentError(f"该属性最多允许 {max_count} 个值", code="too_many_attribute_values")
    del attr_id
    return result


def _canonical_values(values: list[dict[str, Any]], *, dictionary: bool) -> tuple[Any, ...]:
    """属性值的去重集合（用于比较是否已有有效值；重复条目不算不同值）。"""
    if dictionary:
        return tuple(sorted({content_score.positive_int(v.get("dictionary_value_id")) for v in values}))
    return tuple(sorted({_norm_label(v.get("value")) for v in values}))


def build_attribute_row(attr: dict[str, Any], values: list[dict[str, Any]]) -> dict[str, Any]:
    """构造与现有存储/发布结构兼容的单个属性项。"""
    attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
    name = content_score.attribute_display_name(attr)
    dict_id = content_score.positive_int(attr.get("dictionary_id"))
    row: dict[str, Any] = {"id": attr_id, "name": name}
    if dict_id > 0:
        row["values"] = [
            {"dictionary_value_id": v["dictionary_value_id"], "value": v["value"]}
            for v in values
        ]
        if len(values) == 1:
            row["dictionary_value_id"] = values[0]["dictionary_value_id"]
            row["value"] = values[0]["value"]
        else:
            row["dictionary_value_ids"] = [v["dictionary_value_id"] for v in values]
            row["value"] = ", ".join(str(v["value"]) for v in values)
    else:
        row["values"] = [{"value": v["value"]} for v in values]
        row["value"] = values[0]["value"] if len(values) == 1 else ", ".join(str(v["value"]) for v in values)
    return row


def _row_values(row: dict[str, Any]) -> list[dict[str, Any]]:
    return content_score._attribute_values(row)


def _dedupe_single_valued_attributes(
    attributes: list[dict[str, Any]],
    schema_by_id: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """单值属性只保留 1 条记录、1 个值（修复历史重复，如 attr 85 品牌重复）。"""
    grouped_positions: dict[int, list[int]] = {}
    for index, row in enumerate(attributes):
        if not isinstance(row, dict):
            continue
        attr_id = content_score.normalize_attribute_id(
            row.get("id") or row.get("attrId") or row.get("attribute_id")
        )
        if attr_id:
            grouped_positions.setdefault(attr_id, []).append(index)

    drop_indexes: set[int] = set()
    replacements: dict[int, dict[str, Any]] = {}
    for attr_id, positions in grouped_positions.items():
        attr = schema_by_id.get(attr_id)
        if not attr or attribute_is_multiple(attr):
            continue
        dict_required = content_score.positive_int(attr.get("dictionary_id")) > 0
        chosen_idx: int | None = None
        chosen_values: list[dict[str, Any]] = []
        for idx in positions:
            vals = _row_values(attributes[idx])
            if vals and content_score.is_attribute_filled(attr, vals):
                chosen_idx = idx
                chosen_values = vals
                break
        if chosen_idx is None:
            chosen_idx = positions[0]
            chosen_values = _row_values(attributes[chosen_idx])
        for idx in positions:
            if idx != chosen_idx:
                drop_indexes.add(idx)
        if len(chosen_values) > 1:
            first_valid = next(
                (v for v in chosen_values if (content_score.positive_int(v.get("dictionary_value_id")) if dict_required else str(v.get("value") or "").strip())),
                chosen_values[0],
            )
            new_row = copy.deepcopy(attributes[chosen_idx])
            new_row["values"] = [copy.deepcopy(first_valid)]
            if dict_required:
                vid = content_score.positive_int(first_valid.get("dictionary_value_id"))
                new_row["dictionary_value_id"] = vid
                new_row.pop("dictionary_value_ids", None)
                if first_valid.get("value"):
                    new_row["value"] = first_valid.get("value")
            else:
                new_row["value"] = first_valid.get("value") or ""
                new_row.pop("dictionary_value_ids", None)
                new_row.pop("dictionary_value_id", None)
            replacements[chosen_idx] = new_row

    result: list[dict[str, Any]] = []
    for index, row in enumerate(attributes):
        if index in drop_indexes:
            continue
        result.append(replacements.get(index, copy.deepcopy(row)))
    return result


def _schema_by_id(schema_attrs: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    for attr in schema_attrs:
        attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
        if attr_id:
            result[attr_id] = {**attr, "id": attr_id}
    return result


# ============================================================================
# 生成建议
# ============================================================================


def _suggestion(
    *,
    key: str,
    field: str,
    label: str,
    before: Any,
    after: Any,
    value: Any,
    source: str,
    reason: str,
    evidence: list[dict[str, Any]] | None = None,
    safe: bool = False,
) -> dict[str, Any]:
    return {
        "key": key,
        "field": field,
        "label": label,
        "before": before,
        "after": after,
        "value": value,
        "source": source,
        "reason": reason,
        "evidence": evidence or [],
        "safe": bool(safe),
    }


def _source_lines(product: dict[str, Any], desc_text: str, unmapped: dict[str, list[str]]) -> list[str]:
    lines: list[str] = []
    for name, values in unmapped.items():
        for value in values:
            lines.append(f"{name}: {value}")
    return lines


def _stored_tag_marketing(product: dict[str, Any]) -> list[str]:
    # find_by_id 将 extra 展平。读取规范化后的业务标签会丢失旧数据的清洗依据。
    extra = product.get("extra") if isinstance(product.get("extra"), dict) else {}
    removed: list[str] = []
    for field in ("hashtags", "tags", "tagList"):
        raw = product.get(field, extra.get(field))
        terms = tag_rules.find_marketing_terms(raw)
        if isinstance(raw, (list, tuple)):
            # 相邻独立词条也可能组成营销短语（новый + год）。
            entries = [tag for item in raw for tag in tag_rules.normalize_tags([item])]
            for left, right in zip(entries, entries[1:]):
                if not tag_rules.normalize_tags([left, right]):
                    terms.extend(tag_rules.find_marketing_terms(f"{left} {right}"))
        removed.extend(term for term in terms if term not in removed)
    return removed


def _derive_tags(product: dict[str, Any], schema_attrs: list[dict[str, Any]]) -> list[str]:
    """从俄语标题/类目/已填属性值中派生安全标签（纯确定性、过滤营销词）。"""
    candidates: list[str] = []
    sources: list[str] = [
        str(product.get("title") or ""),
        str(product.get("category") or ""),
        str(product.get("categoryName") or ""),
    ]
    # 已填属性里的短俄语值也可作为主题词（如类型、材质）
    for attr in schema_attrs:
        attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
        if not attr_id or attr_id in content_score._EXCLUDED_ATTRIBUTE_IDS:
            continue
        name_norm = content_score.normalize_title(attr.get("name_ru") or attr.get("name"))
        if any(word in name_norm for word in ("бренд", "страна", "изготовител", "модель", "артикул")):
            continue
        for entry in content_score.product_attribute_map(product).get(attr_id) or []:
            value = str(entry.get("value") or "").strip()
            if 3 <= len(value) <= 40:
                sources.append(value)

    seen_norm: set[str] = set()
    for text in sources:
        for token in re.findall(r"[А-Яа-яЁё][А-Яа-яЁё-]{2,}", text or ""):
            clean = token.strip("-").strip()
            if len(clean) < 3:
                continue
            norm = _norm_label(clean)
            if not norm or norm in _TAG_STOPWORDS or norm in seen_norm:
                continue
            if marketing_hits(clean):
                continue
            if clean.casefold() in {"товар", "озон", "ozon", "купить", "цена", "доставка"}:
                continue
            seen_norm.add(norm)
            candidates.append(clean)
            if len(candidates) >= 8:
                return candidates
    return candidates


def _attribute_candidate_deterministic(
    product: dict[str, Any],
    attr: dict[str, Any],
    *,
    session: Session | None,
    options: list[dict[str, Any]],
    unmapped: dict[str, list[str]],
    sources_text: dict[str, str],
    desc_id: int,
    type_id: int,
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]] | None, str, list[dict[str, Any]], str]:
    """返回 (values, reason, evidence, source)。values=None 表示跳过。"""
    attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
    dict_id = content_score.positive_int(attr.get("dictionary_id"))
    name_keys = {
        content_score.normalize_title(attr.get(key))
        for key in ("name", "name_zh", "name_ru")
        if attr.get(key)
    }
    name_keys.discard("")

    explicit_values: list[str] = []
    explicit_source = ""
    for key in name_keys:
        if key in unmapped:
            explicit_values = list(unmapped[key])
            explicit_source = "characteristics"
            break
    if not explicit_values and (attr_id == 85 or name_keys & _BRAND_NAME_KEYS):
        brand = str(product.get("brand") or "").strip()
        if brand:
            explicit_values = [brand]
            explicit_source = "brand"

    if explicit_values:
        if dict_id > 0:
            if not options:
                return None, "本地字典缺失，无法校验字典值", [], "dictionary"
            matched, unmatched = _dict_match_values(explicit_values, options)
            if not matched:
                return (
                    None,
                    f"原文值「{'/'.join(explicit_values[:3])}」未命中本地字典，不做猜测",
                    [],
                    "dictionary",
                )
            if unmatched and not attribute_is_multiple(attr):
                return (
                    None,
                    f"原文值「{unmatched[0]}」未精确命中本地字典，需人工确认",
                    [],
                    "dictionary",
                )
            values = matched if attribute_is_multiple(attr) else matched[:1]
            quote = f"{attr.get('name') or attr.get('name_ru') or ''}: {', '.join(explicit_values)}"
            evidence = [{"source": explicit_source, "quote": quote[:200]}]
            try:
                validated = validate_attribute_values(
                    session, attr, values, desc_id=desc_id, type_id=type_id, dict_cache=dict_cache
                )
            except EnrichmentError as exc:
                return None, exc.message, [], "dictionary"
            return validated, "按原文特征精确命中本地字典值" if dict_id > 0 else "来自原文特征", evidence, "dictionary" if dict_id > 0 else "source"
        try:
            value = _validate_non_dict_value(attr, explicit_values[0])
        except EnrichmentError as exc:
            return None, exc.message, [], "source"
        quote = f"{attr.get('name') or attr.get('name_ru') or ''}: {explicit_values[0]}"
        return [{"value": value}], "来自原文特征", [{"source": explicit_source, "quote": quote[:200]}], "source"

    # 词表/数值确定性规则（attribute_rules.rule_plan）
    field = {
        "id": attr_id,
        "name": attr.get("name") or attr.get("name_ru") or attr.get("name_zh") or "",
        "name_zh": attr.get("name_zh") or "",
        "kind": "dictionary" if dict_id > 0 else (
            "integer" if "integer" in _attr_ozon_type(attr) else
            "decimal" if ("decimal" in _attr_ozon_type(attr) or "float" in _attr_ozon_type(attr)) else
            "string"
        ),
        "multiple": attribute_is_multiple(attr),
    }
    plan = attribute_rules.rule_plan(field, sources_text)
    if not isinstance(plan, dict):
        return None, "缺少可靠证据，未生成建议", [], "rule"
    kind = plan.get("kind")
    if kind == "status":
        return None, str(plan.get("reason") or "缺少可靠证据，未生成建议"), [], "rule"
    origin_map = {"title": "title", "description": "description", "sourceTitle": "title", "sourceDescription": "description"}
    origin = origin_map.get(str(plan.get("origin") or ""), str(plan.get("origin") or "description"))
    quote = str(plan.get("quote") or "")[:200]
    evidence = [{"source": origin, "quote": quote}] if quote else []
    if dict_id > 0:
        if not options:
            return None, "本地字典缺失，无法校验字典值", [], "dictionary"
        if kind == "labels":
            labels = [str(label) for label in (plan.get("labels") or []) if str(label).strip()]
            matched, unmatched = _match_plan_labels_to_options(labels, options)
            if not matched:
                return None, "词表命中的值未唯一定位到本地字典选项，需人工确认", [], "dictionary"
            if unmatched and not attribute_is_multiple(attr):
                return None, "词表值未精确命中本地字典选项，需人工确认", [], "dictionary"
            if not attribute_is_multiple(attr) and len(matched) > 1:
                return None, "命中多个字典选项，单值属性需人工确认", [], "dictionary"
            try:
                validated = validate_attribute_values(
                    session, attr, matched, desc_id=desc_id, type_id=type_id, dict_cache=dict_cache
                )
            except EnrichmentError as exc:
                return None, exc.message, [], "dictionary"
            return validated, "按标题/描述词表规则命中本地字典值", evidence, "rule"
        if kind == "text":
            # 字典字段只接受选项 ID/标签映射，不直接接受自由文本
            matched, _ = _match_plan_labels_to_options([str(plan.get("value") or "")], options)
            if len(matched) != 1:
                return None, "规则值未能唯一映射到字典选项", [], "dictionary"
            try:
                validated = validate_attribute_values(
                    session, attr, matched, desc_id=desc_id, type_id=type_id, dict_cache=dict_cache
                )
            except EnrichmentError as exc:
                return None, exc.message, [], "dictionary"
            return validated, "按规则提取并命中本地字典值", evidence, "rule"
        return None, "缺少可靠证据，未生成建议", [], "rule"
    if kind == "text":
        try:
            value = _validate_non_dict_value(attr, plan.get("value"))
        except EnrichmentError as exc:
            return None, exc.message, [], "rule"
        return [{"value": value}], "按规则从原文提取", evidence, "rule"
    return None, "缺少可靠证据，未生成建议", [], "rule"


def _build_ai_request(
    product: dict[str, Any],
    *,
    schema_attrs: list[dict[str, Any]],
    pending_attributes: list[dict[str, Any]],
    need_title: bool,
    need_description: bool,
    rewrite_title: bool,
    rewrite_description: bool,
    sources: dict[str, str],
    desc_id: int,
    type_id: int,
) -> dict[str, Any]:
    outputs: dict[str, Any] = {}
    if need_title or rewrite_title:
        outputs["title"] = {"maxChars": 200}
    if need_description or rewrite_description:
        outputs["description"] = {"minChars": 101, "maxChars": 500}
    pending: list[dict[str, Any]] = []
    for attr in pending_attributes:
        attr_id = content_score.normalize_attribute_id(attr.get("id"))
        dict_id = content_score.positive_int(attr.get("dictionary_id"))
        entry: dict[str, Any] = {
            "id": attr_id,
            "name": attr.get("name") or attr.get("name_ru") or attr.get("name_zh") or "",
            "name_zh": attr.get("name_zh") or "",
            "required": bool(attr.get("is_required") or attr.get("required")),
            "multiple": attribute_is_multiple(attr),
            "kind": "dictionary" if dict_id > 0 else "string",
        }
        if dict_id > 0:
            # official_options 在调用方已按 attr 填入，见 _ai_pending_attributes
            entry["official_options"] = attr.get("_ai_options") or []
        pending.append(entry)
    if pending:
        outputs["attributes"] = True
    return {
        "product_info": {
            "offer_id": product.get("offerId") or "",
            "category_id": desc_id,
            "type_id": type_id,
            "title": str(product.get("title") or ""),
            "image_count": len(content_score.image_urls(product)),
        },
        "sources": sources,
        "known_facts": [],
        "outputs": outputs,
        "pending_attributes": pending,
    }


def _ai_pending_attributes(
    scored_attrs: list[dict[str, Any]],
    *,
    session: Session | None,
    desc_id: int,
    type_id: int,
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
    corpus: str,
    limit: int = MAX_ATTRIBUTE_CANDIDATES,
) -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    corpus_norm = _norm_label(corpus)
    for attr in scored_attrs:
        if _is_protected_attribute(attr):
            continue
        attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
        name_keys = {
            content_score.normalize_title(attr.get(key))
            for key in ("name", "name_zh", "name_ru")
            if attr.get(key)
        }
        # 品牌只允许来自明确的商品 brand / 原文特征精确命中本地字典，禁止 AI 推断
        if attr_id == 85 or (name_keys & _BRAND_NAME_KEYS):
            continue
        dict_id = content_score.positive_int(attr.get("dictionary_id"))
        prepared = {**attr, "id": attr_id}
        if dict_id > 0:
            options = _load_dict_options(session, dict_id, desc_id, type_id, dict_cache)
            if not options:
                continue
            option_rows = []
            for option in options:
                option_id = content_score.positive_int(option.get("value_id") or option.get("id"))
                if not option_id:
                    continue
                value = str(option.get("value") or option.get("value_ru") or option.get("value_zh") or "")
                option_rows.append({"id": option_id, "value": value})
            if len(option_rows) > 40:
                filtered = []
                for row in option_rows:
                    words = [w for w in _norm_label(row["value"]).split() if len(w) >= 3]
                    if any(w in corpus_norm for w in words):
                        filtered.append(row)
                    if len(filtered) >= 40:
                        break
                if not filtered:
                    continue
                option_rows = filtered
            prepared["_ai_options"] = option_rows
        pending.append(prepared)
        if len(pending) >= limit:
            break
    return pending


def _verify_ai_attributes(
    reply: dict[str, Any],
    *,
    pending_attributes: list[dict[str, Any]],
    sources: dict[str, str],
    session: Session | None,
    desc_id: int,
    type_id: int,
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
    notes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []
    proposed = reply.get("attributes")
    if not isinstance(proposed, dict) or not proposed:
        return suggestions
    source_norm = {key: _norm_quote(value) for key, value in sources.items() if str(value or "").strip()}
    for attr in pending_attributes:
        attr_id = content_score.normalize_attribute_id(attr.get("id"))
        raw_entry = proposed.get(str(attr_id)) or proposed.get(attr_id)
        if raw_entry is None:
            continue
        if isinstance(raw_entry, dict) and raw_entry.get("status") == "no_evidence":
            notes.append({
                "scope": f"attribute:{attr_id}",
                "reason": f"AI 未找到充分依据（{raw_entry.get('reason') or 'no_evidence'}）",
            })
            continue
        if not isinstance(raw_entry, dict):
            notes.append({"scope": f"attribute:{attr_id}", "reason": "AI 返回格式无效，已忽略"})
            continue
        source_key = str(raw_entry.get("source") or "").strip()
        quote = str(raw_entry.get("quote") or "").strip()
        if source_key.startswith("image") or source_key in {"inference", "product_info"}:
            notes.append({
                "scope": f"attribute:{attr_id}",
                "reason": "AI 使用了图片/推断来源，MVP 仅接受原文依据，已忽略",
            })
            continue
        if source_key not in sources or not quote:
            notes.append({
                "scope": f"attribute:{attr_id}",
                "reason": "AI 未提供有效来源键或原文引用，已忽略",
            })
            continue
        quote_norm = _norm_quote(quote)
        if len(quote_norm) < 2 or quote_norm not in source_norm.get(source_key, ""):
            notes.append({
                "scope": f"attribute:{attr_id}",
                "reason": "AI 引用未在对应原文中出现，已忽略",
            })
            continue
        observed = raw_entry.get("observed_values")
        if isinstance(observed, list):
            observed_texts = [str(v).strip() for v in observed if str(v).strip()]
            if observed_texts and not any(_norm_quote(v) in quote_norm or _norm_quote(quote) in _norm_quote(v) or _norm_label(v) in _norm_label(quote) for v in observed_texts):
                notes.append({
                    "scope": f"attribute:{attr_id}",
                    "reason": "AI observed_values 未出现在引用原文中，已忽略",
                })
                continue
        dict_id = content_score.positive_int(attr.get("dictionary_id"))
        evidence = [{"source": "ai", "quote": f"{source_key}: {quote}"[:240]}]
        try:
            if dict_id > 0:
                option_ids = raw_entry.get("option_ids")
                if not isinstance(option_ids, list) or not option_ids:
                    notes.append({"scope": f"attribute:{attr_id}", "reason": "AI 字典属性未给出 option_ids，已忽略"})
                    continue
                raw_candidate = [{"dictionary_value_id": content_score.positive_int(vid)} for vid in option_ids]
                validated = validate_attribute_values(
                    session, attr, raw_candidate, desc_id=desc_id, type_id=type_id, dict_cache=dict_cache
                )
                # 字典选项的文字必须能在 AI 引用的原文/observed_values 中找到依据
                quote_labels = _norm_label(quote)
                observed_labels = " ".join(
                    _norm_label(v) for v in observed if isinstance(observed, list) and str(v).strip()
                ) if isinstance(observed, list) else ""
                missing_evidence = [
                    v.get("value") for v in validated
                    if _norm_label(v.get("value")) not in quote_labels
                    and _norm_label(v.get("value")) not in observed_labels
                ]
                if missing_evidence:
                    notes.append({
                        "scope": f"attribute:{attr_id}",
                        "reason": "AI 字典选项文字未出现在引用原文中，已忽略",
                    })
                    continue
            else:
                raw_value = raw_entry.get("value")
                if raw_value is None or str(raw_value).strip() == "":
                    notes.append({"scope": f"attribute:{attr_id}", "reason": "AI 非字典属性未给出 value，已忽略"})
                    continue
                value_text = str(raw_value).strip()
                if _norm_label(value_text) not in _norm_label(quote):
                    notes.append({
                        "scope": f"attribute:{attr_id}",
                        "reason": "AI 属性值未出现在引用原文中，已忽略",
                    })
                    continue
                validated = validate_attribute_values(
                    session, attr, raw_value, desc_id=desc_id, type_id=type_id, dict_cache=dict_cache
                )
        except EnrichmentError as exc:
            notes.append({"scope": f"attribute:{attr_id}", "reason": f"AI 属性未通过校验：{exc.message}"})
            continue
        display = ", ".join(str(v.get("value") or "") for v in validated)
        suggestion = _suggestion(
            key=f"attribute:{attr_id}",
            field="attribute",
            label=content_score.attribute_display_name(attr),
            before="",
            after=display,
            value=validated,
            source="ai",
            reason=f"AI 从 {source_key} 提取，已通过字典/类型与引用校验",
            evidence=evidence,
            safe=False,
        )
        suggestion["attributeId"] = attr_id
        suggestions.append(suggestion)
    return suggestions


def _ai_copy(
    product: dict[str, Any],
    *,
    sources: dict[str, str],
    schema_attrs: list[dict[str, Any]],
    pending: list[dict[str, Any]],
    need_title: bool,
    need_description: bool,
    rewrite_title: bool,
    rewrite_description: bool,
    desc_id: int,
    type_id: int,
    session: Session | None,
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
    notes: list[dict[str, Any]],
    allow_ai: bool,
) -> dict[str, Any]:
    """调用一次既有 AI 通道，返回 {title?, description?, attributes: [suggestion]}。"""
    result: dict[str, Any] = {"title": None, "description": None, "attributes": []}
    want_title = need_title or rewrite_title
    want_desc = need_description or rewrite_description
    if not allow_ai or not (want_title or want_desc or pending):
        return result
    request = _build_ai_request(
        product,
        schema_attrs=schema_attrs,
        pending_attributes=pending,
        need_title=need_title,
        need_description=need_description,
        rewrite_title=rewrite_title,
        rewrite_description=rewrite_description,
        sources=sources,
        desc_id=desc_id,
        type_id=type_id,
    )
    try:
        raw = ai_service.generate(
            "product_optimization",
            json.dumps(request, ensure_ascii=False),
            {"language": "ru", "purpose": "text", "max_tokens": 1200},
        )
    except Exception as exc:  # noqa: BLE001 - AI 不可用不阻断确定性补全
        notes.append({"scope": "ai", "reason": f"AI 调用未成功，已跳过 AI 生成：{str(exc)[:160]}"})
        return result
    try:
        reply = product_context.parse(raw)
    except ValueError as exc:
        notes.append({"scope": "ai", "reason": f"AI 返回无效 JSON，已忽略：{exc}"})
        return result
    if reply.get("status") == "no_evidence":
        notes.append({"scope": "ai", "reason": f"AI 判定资料不足（{reply.get('reason') or 'no_evidence'}），未生成内容"})
        # 仍可能附带属性推荐，继续校验
    source_basis = [
        {"source": key, "quote": str(value)[:120]}
        for key, value in sources.items()
        if str(value or "").strip()
    ]

    raw_title = reply.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        try:
            title = _validate_title_text(raw_title)
            if title != " ".join(str(product.get("title") or "").split()):
                result["title"] = {
                    "value": title,
                    "evidence": [{"source": "ai", "quote": "基于商品标题/描述/原文特征改写，已通过俄语/长度/禁用词校验"}],
                    "source_basis": source_basis[:4],
                }
        except EnrichmentError as exc:
            notes.append({"scope": "title", "reason": f"AI 标题未通过校验，已忽略：{exc.message}"})

    raw_desc = reply.get("description")
    if isinstance(raw_desc, str) and raw_desc.strip():
        try:
            desc = _validate_description_text(raw_desc)
            result["description"] = {
                "value": desc,
                "evidence": [{"source": "ai", "quote": "基于商品原文生成描述（101–500 字符），未新增未经证实参数"}],
                "source_basis": source_basis[:4],
            }
        except EnrichmentError as exc:
            notes.append({"scope": "description", "reason": f"AI 描述未通过校验，已忽略：{exc.message}"})

    # AI 属性：校验原文引用 + 字典/类型
    ai_attr_suggestions = _verify_ai_attributes(
        reply,
        pending_attributes=pending,
        sources=sources,
        session=session,
        desc_id=desc_id,
        type_id=type_id,
        dict_cache=dict_cache,
        notes=notes,
    )
    result["attributes"] = ai_attr_suggestions
    return result


def _simulate_suggestions(
    product: dict[str, Any],
    suggestions: list[dict[str, Any]],
    *,
    schema_by_id: dict[int, dict[str, Any]],
    session: Session | None,
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]],
) -> float:
    simulated = copy.deepcopy(product)
    touched: dict[int, list[dict[str, Any]]] = {}
    for suggestion in suggestions:
        key = suggestion["key"]
        value = suggestion["value"]
        if key == "title":
            simulated["title"] = value
        elif key == "description":
            simulated["description"] = value
        elif key == "hashtags":
            clean = tag_rules.normalize_tags(value)
            simulated["hashtags"] = clean
            simulated["tags"] = clean
        elif key == "richContent":
            rich_json = catalog_normalize.rich_content_to_json(value)
            if rich_json:
                simulated["richContent"] = rich_json
                catalog_normalize.sync_rich_content_attribute(simulated)
                catalog_normalize.classify_ozon_content(simulated)
        elif key.startswith("attribute:"):
            attr_id = content_score.normalize_attribute_id(key.split(":", 1)[1])
            attr = schema_by_id.get(attr_id)
            if attr:
                touched[attr_id] = value
    if touched:
        attrs = copy.deepcopy(simulated.get("attributes") or [])
        remaining = []
        for row in attrs:
            if isinstance(row, dict):
                aid = content_score.normalize_attribute_id(row.get("id") or row.get("attrId") or row.get("attribute_id"))
                if aid in touched:
                    continue
            remaining.append(row)
        for aid, values in touched.items():
            remaining.append(build_attribute_row(schema_by_id[aid], values))
        simulated["attributes"] = _dedupe_single_valued_attributes(remaining, schema_by_id)
    card = content_score.score_product(simulated, session=session, schema_cache=schema_cache, include_status=False)
    return float(card.get("score") or 0.0)


def simulate_applied_score(
    session: Session,
    product: dict[str, Any],
    suggestions: list[dict[str, Any]] | None,
    *,
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Recompute current score and the projected score if suggestions were applied."""
    schema_cache = schema_cache if schema_cache is not None else {}
    _, schema_attrs, _ = content_score.load_schema_attributes(session, product, schema_cache)
    scored_attrs = content_score.scored_schema_attributes(schema_attrs)
    schema_map = _schema_by_id(scored_attrs)
    before_card = content_score.score_product(
        product, session=session, schema_cache=schema_cache, include_status=False
    )
    before = float(before_card.get("score") or 0.0)
    applicable = [
        row for row in (suggestions or [])
        if isinstance(row, dict) and row.get("key") and "value" in row
    ]
    after = before
    if applicable:
        try:
            after = _simulate_suggestions(
                product,
                applicable,
                schema_by_id=schema_map,
                session=session,
                schema_cache=schema_cache,
            )
        except Exception:  # noqa: BLE001 - 预估失败时保守返回当前分
            after = before
    after = float(after)
    return {
        "scoreBefore": before,
        "scoreAfterEstimate": after,
        "estimatedGain": round(max(0.0, after - before), 1),
        "card": before_card,
    }


def _rich_model_status() -> dict[str, Any]:
    """Return AI purpose configuration summary for rich generation (never throws)."""
    try:
        from ...shared.ai_config import get_purposes_summary

        return get_purposes_summary()
    except (RuntimeError, OSError, ValueError):
        return {}


def _generate_rich_suggestion(
    product: dict[str, Any],
    *,
    rich_state: dict[str, Any],
    desc_len: int,
    has_rich: bool,
    notes: list[dict[str, Any]],
    template: dict[str, Any] | None = None,
    replace_existing: bool = False,
) -> dict[str, Any] | None:
    """Run the shared Ozon V03 rich generator for one collector product (draft only)."""
    from . import enrichment_rich, enrichment_templates
    from ..content_optimizer import rich_generation

    template = template or enrichment_templates.default_snapshot()
    image_source = str(template.get("imageSource") or "main")
    max_images = int(template.get("maxImages") or 4)
    text_only = str(template.get("kind") or "image_text") == "text_only"
    raw_layout = str(template.get("layout") or "auto")
    layout = None if raw_layout in ("", "auto", "text") else raw_layout
    prompt_hint = str(template.get("promptHint") or "")
    data, gallery = enrichment_rich.build_collector_product_data(product)
    state_status = str(rich_state.get("status") or "invalid")
    state_reason = str(rich_state.get("reason") or "")
    extra_warnings = [f"原富内容无效（{state_status}）：{state_reason}".rstrip("：")]
    try:
        generated = rich_generation.generate_rich_material(
            data=data,
            gallery=gallery,
            source={},
            model_status=_rich_model_status(),
            flags={"optimizeRichContent": True},
            layout=layout,
            allow_text_only=True,
            text_only=text_only,
            max_images=max_images,
            prompt_hint=prompt_hint,
            select_images=lambda info, attrs, gallery_arg, *, max_images=4: enrichment_rich.select_collector_images(
                product, max_images=max_images, image_source=image_source
            ),
            call_ai=None,
            url_validator=enrichment_rich.collector_delivery_url_allowed,
            extra_warnings=extra_warnings if rich_state.get("exists") and not rich_state.get("valid") else [],
        )
    except rich_generation.RichGenerationError as exc:
        notes.append({"scope": "richContent", "reason": f"富内容生成未成功：{exc.message}"})
        return None
    except Exception as exc:  # noqa: BLE001 - rich failure must not block other suggestions
        notes.append({"scope": "richContent", "reason": f"富内容生成未成功：{type(exc).__name__}: {str(exc)[:160]}"})
        return None

    try:
        rich_json = enrichment_rich.rich_value_from_generated(generated)
    except Exception as exc:  # noqa: BLE001
        notes.append({"scope": "richContent", "reason": f"富内容生成未成功：{str(exc)[:160]}"})
        return None
    value_bytes = len(rich_json.encode("utf-8"))
    if value_bytes > enrichment_rich.MAX_RICH_SUGGESTION_BYTES:
        notes.append({
            "scope": "richContent",
            "reason": "生成的富内容体积过大，未加入列表建议（避免任务列表响应膨胀）",
        })
        return None

    fallback_note = str(((generated.get("selection") or {}).get("fallbackNote")) or "")
    if fallback_note:
        notes.append({"scope": "richContent", "reason": f"富内容选图提示：{fallback_note}"})
    preview = enrichment_rich.build_rich_preview(generated)
    rich_meta = enrichment_rich.build_rich_meta(generated)
    rich_meta["templateId"] = str(template.get("id") or "")
    rich_meta["templateName"] = str(template.get("name") or "")
    rich_meta["templateKind"] = str(template.get("kind") or "image_text")
    rich_meta["imageSource"] = str(template.get("imageSource") or "main")
    block_count = len(generated.get("blocks") or [])
    after_summary = enrichment_rich.summarize_rich_content(
        layout=generated.get("layout") or "text",
        block_count=block_count,
        image_count=preview["imageCount"],
    )
    invalid_existing = bool(rich_state.get("exists")) and not bool(rich_state.get("valid"))
    replacing_valid = bool(replace_existing) and bool(rich_state.get("valid"))
    if replacing_valid:
        existing_digest = str(rich_state.get("digest") or "")
        existing_document = rich_state.get("document")
        existing_blocks = enrichment_rich.rich_document_block_count(existing_document)
        digest_label = existing_digest[:12] or "无摘要"
        before = f"将替换已有有效富内容（{existing_blocks} 块，原摘要 {digest_label}）"
        prefix = "将替换已有有效富内容；"
        rich_meta["replacement"] = True
        rich_meta["replaced"] = {
            "status": "valid",
            "digest": existing_digest,
            "blockCount": existing_blocks,
        }
        warnings = list(preview.get("warnings") or [])
        warnings.append("将替换商品已有有效富内容，应用并确认后旧副内容会被覆盖")
        preview["warnings"] = warnings
    elif invalid_existing:
        before = f"已有无效富内容（{rich_state.get('status') or 'invalid'}）"
        prefix = f"原富内容无效（{rich_state.get('status') or 'invalid'}），应用时替换 11254；"
    else:
        before = "无富内容"
        prefix = ""
    if desc_len > 500 and not has_rich:
        score_reason = "补充 V03 富内容可提升文本评分（+12.5）"
    elif desc_len < content_score.scoring_spec.DESCRIPTION_MIN_CHARS:
        score_reason = "描述不足 101 字符，已生成富内容草稿；建议优先补齐描述"
    else:
        score_reason = "当前预估分已封顶 25，富内容不增加本项分数"
    suggestion = _suggestion(
        key="richContent",
        field="richContent",
        label="富内容（图文描述）",
        before=before,
        after=after_summary,
        value=rich_json,
        source="ai",
        reason=f"{prefix}{score_reason}；需人工审核后应用",
        evidence=[{
            "source": "rich_generation",
            "quote": f"基于商品标题/描述/属性与可用原图生成：{after_summary}（{value_bytes} 字节）",
        }],
        safe=False,
    )
    suggestion["preview"] = preview
    suggestion["richMeta"] = rich_meta
    if replacing_valid:
        suggestion["replacement"] = True
    note_reason = (
        f"将替换已有有效富内容并生成新草稿：{after_summary}，需审核后勾选应用"
        if replacing_valid
        else f"已生成富内容草稿：{after_summary}，需审核后应用"
    )
    notes.append({"scope": "richContent", "reason": note_reason})
    return suggestion


def generate_suggestions(
    session: Session,
    product: dict[str, Any],
    *,
    options: dict[str, Any] | None = None,
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
    allow_ai: bool = True,
) -> dict[str, Any]:
    """为单个采集箱商品生成 enrich 草稿建议（只读；不写库、不发布）。"""
    opts = options or {}
    rewrite_title = bool(opts.get("allowRewriteTitle"))
    rewrite_description = bool(opts.get("allowRewriteDescription"))
    allow_rich = bool(opts.get("allowRichContent", True))
    allow_replace_rich = bool(opts.get("allowReplaceRichContent", False)) and allow_rich
    allow_ai = bool(opts.get("allowAi", allow_ai))
    # 评分缺口优化可按模块开关；手动丰富信息默认全部开启，保持既有行为
    optimize_title = bool(opts.get("optimizeTitle", True))
    optimize_description = bool(opts.get("optimizeDescription", True))
    optimize_hashtags = bool(opts.get("optimizeHashtags", True))
    optimize_attributes = bool(opts.get("optimizeAttributes", True))
    schema_cache = schema_cache if schema_cache is not None else {}
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    notes: list[dict[str, Any]] = []
    suggestions: list[dict[str, Any]] = []

    product_id = product.get("id")
    base_hash = product_hash(product)
    title_raw = str(product.get("title") or "").strip()
    title_len = len(title_raw)
    desc_plain, _ = content_score.description_text(product)
    desc_len = len(desc_plain)
    has_rich = content_score.has_rich_content(product)
    schema_status, schema_attrs, schema_note = content_score.load_schema_attributes(
        session, product, schema_cache
    )
    scored_attrs = content_score.scored_schema_attributes(schema_attrs)
    schema_map = _schema_by_id(scored_attrs)
    desc_id = content_score.positive_int(product.get("descriptionCategoryId") or product.get("description_category_id"))
    type_id = content_score.positive_int(product.get("typeId") or product.get("type_id"))
    present = content_score.product_attribute_map(product)
    unmapped = content_score.unfilled_source_values(product)
    brand_value = str(product.get("brand") or "").strip()
    if brand_value:
        for brand_key in ("бренд", "brand", "品牌"):
            if brand_key not in unmapped:
                unmapped[brand_key] = [brand_value]
    characteristic_lines = _source_lines(product, desc_plain, unmapped)
    combined_desc = desc_plain
    if characteristic_lines:
        combined_desc = (desc_plain + "\n" + "\n".join(characteristic_lines)).strip()
    sources_text = {
        "title": title_raw,
        "description": combined_desc,
        "sourceTitle": title_raw,
        "sourceDescription": combined_desc,
    }
    ai_sources: dict[str, str] = {}
    if title_raw:
        ai_sources["title"] = title_raw
    if desc_plain:
        ai_sources["description"] = desc_plain
    if characteristic_lines:
        ai_sources["characteristics"] = "\n".join(characteristic_lines)
    if str(product.get("brand") or "").strip():
        ai_sources["brand"] = str(product.get("brand")).strip()

    before_score = content_score.score_product(
        product, session=session, schema_cache=schema_cache, include_status=False
    )["score"]

    has_report_fields = bool(
        content_score.image_urls(product)
        or desc_len
        or title_raw
        or product.get("attributes")
        or unmapped
    )

    # ---------------- 标题 ----------------
    title_forbidden = bool(marketing_hits(title_raw)) or bool(re.search(r"[<>]|https?://", title_raw))
    title_short = bool(title_raw) and title_len < TITLE_MIN_CHARS
    title_missing = not title_raw
    need_title = title_missing or title_short or title_forbidden
    title_needs_ai = need_title or rewrite_title
    if not optimize_title:
        title_needs_ai = False
        notes.append({"scope": "title", "reason": "评分缺口优化未选择标题模块，跳过标题建议"})
    elif title_missing:
        notes.append({"scope": "title", "reason": "标题为空，将尝试通过 AI 生成俄语标题建议"})
    elif title_short:
        notes.append({"scope": "title", "reason": f"标题偏短（{title_len} 字符），建议补充优化"})
    elif title_forbidden:
        notes.append({"scope": "title", "reason": "标题包含禁用/营销词或链接，建议优化"})
    elif rewrite_title:
        notes.append({"scope": "title", "reason": "已开启允许改写已有标题，仅生成草稿供审核"})
    else:
        notes.append({"scope": "title", "reason": "标题有效，默认保留不改写"})

    # ---------------- 描述 ----------------
    desc_missing = desc_len < content_score.scoring_spec.DESCRIPTION_MIN_CHARS
    if not optimize_description:
        notes.append({"scope": "description", "reason": "评分缺口优化未选择描述模块，跳过描述建议"})
    elif desc_missing:
        notes.append({"scope": "description", "reason": f"描述不足 101 字符（当前 {desc_len}），将尝试生成 101–500 字符俄语描述"})
    elif rewrite_description:
        notes.append({"scope": "description", "reason": "已开启允许改写已有描述，仅生成草稿供审核"})
    else:
        notes.append({"scope": "description", "reason": "描述已达标，默认保留不改写"})
        if not has_rich:
            if desc_len > 500:
                notes.append({
                    "scope": "description",
                    "reason": "补充 V03 富内容可提升文本评分（+12.5）",
                })
            elif desc_len >= content_score.scoring_spec.DESCRIPTION_MIN_CHARS:
                notes.append({
                    "scope": "description",
                    "reason": "当前预估分已封顶 25，富内容不增加本项分数",
                })
    need_description = desc_missing and optimize_description
    desc_needs_ai = need_description or (rewrite_description and optimize_description)

    # ---------------- 标签 ----------------
    existing_tags = tag_rules.read_product_tags(product)
    marketing_removed = _stored_tag_marketing(product)
    cleaned_existing: list[str] = []
    for tag in existing_tags:
        if marketing_hits(tag):
            marketing_removed.append(tag)
        elif tag not in cleaned_existing:
            cleaned_existing.append(tag)
    derived = _derive_tags(product, scored_attrs)
    added_tags = [tag for tag in derived if _norm_label(tag) not in {_norm_label(t) for t in cleaned_existing}]
    final_tags = tag_rules.normalize_tags(cleaned_existing + added_tags)
    if marketing_removed and optimize_hashtags:
        notes.append({
            "scope": "hashtags",
            "reason": f"检测到营销词标签（{', '.join(marketing_removed[:5])}），应用后将移除，绝不写回",
        })
    if not optimize_hashtags:
        notes.append({"scope": "hashtags", "reason": "评分缺口优化未选择标签模块，跳过 hashtags"})
    elif marketing_removed or final_tags != existing_tags:
        reasons = []
        if marketing_removed:
            reasons.append(f"移除营销词 {len(marketing_removed)} 个")
        if added_tags:
            reasons.append(f"补充类目/标题主题词 {len(added_tags)} 个")
        if not existing_tags and final_tags:
            reasons.append("补齐缺失标签")
        evidence = []
        if added_tags:
            evidence.append({"source": "title/category", "quote": "、".join(added_tags[:8])[:200]})
        if marketing_removed:
            evidence.append({"source": "existing_hashtags", "quote": "、".join(marketing_removed[:8])[:200]})
        suggestions.append(_suggestion(
            key="hashtags",
            field="hashtags",
            label="标签（hashtags）",
            before=product.get("hashtags") or product.get("tags") or existing_tags,
            after=final_tags,
            value=final_tags,
            source="rules",
            reason="；".join(reasons) or "标签规范化",
            evidence=evidence,
            safe=True,
        ))
    elif not existing_tags and not has_report_fields:
        notes.append({"scope": "hashtags", "reason": "无可用主题词，跳过标签建议"})

    # ---------------- 属性（确定性） ----------------
    pending_ai_attrs: list[dict[str, Any]] = []
    if not optimize_attributes:
        notes.append({"scope": "attributes", "reason": "评分缺口优化未选择属性模块，跳过属性建议"})
    elif schema_status != "ready" or not scored_attrs:
        notes.append({
            "scope": "attributes",
            "reason": f"{schema_note}，跳过属性补全；请先同步/完善本地类目属性定义",
        })
    else:
        duplicate_count = 0
        for attr_id, attr in schema_map.items():
            if attr_id in content_score._EXCLUDED_ATTRIBUTE_IDS:
                continue
            existing_values = present.get(attr_id) or []
            filled = content_score.is_attribute_filled(attr, existing_values)
            rows_for_attr = content_score.product_attribute_rows(product).get(attr_id) or []
            multiple = attribute_is_multiple(attr)
            if filled and not multiple:
                canonical_existing = _canonical_values(existing_values, dictionary=content_score.positive_int(attr.get("dictionary_id")) > 0)
                # 检测单值属性重复条目/重复值 → 生成安全清理建议
                if len(rows_for_attr) > 1 or len(existing_values) > 1:
                    first_valid = next(
                        (
                            v for v in existing_values
                            if (
                                content_score.positive_int(v.get("dictionary_value_id")) > 0
                                if content_score.positive_int(attr.get("dictionary_id")) > 0
                                else str(v.get("value") or "").strip()
                            )
                        ),
                        existing_values[0],
                    )
                    keep_values = [first_valid]
                    if _canonical_values(keep_values, dictionary=content_score.positive_int(attr.get("dictionary_id")) > 0) != canonical_existing or len(existing_values) > 1:
                        duplicate_count += 1
                        suggestions.append(_suggestion(
                            key=f"attribute:{attr_id}",
                            field="attribute",
                            label=content_score.attribute_display_name(attr),
                            before="; ".join(str(v.get("value") or v.get("dictionary_value_id")) for v in existing_values),
                            after=str(first_valid.get("value") or first_valid.get("dictionary_value_id")),
                            value=keep_values,
                            source="cleanup",
                            reason="单值属性存在重复条目/重复值，应用后仅保留 1 个有效值",
                            evidence=[{"source": "existing_attributes", "quote": f"id={attr_id} 重复 {max(len(rows_for_attr), len(existing_values))} 条"}],
                            safe=True,
                        ))
                continue
            if filled and multiple:
                continue

            protected = _is_protected_attribute(attr)
            if protected:
                notes.append({
                    "scope": f"attribute:{attr_id}",
                    "reason": f"「{content_score.attribute_display_name(attr)}」属于受保护字段（{protected}），不自动补全，需人工核对",
                })
                continue

            dict_id = content_score.positive_int(attr.get("dictionary_id"))
            options = _load_dict_options(session, dict_id, desc_id, type_id, dict_cache) if dict_id > 0 else []
            if dict_id > 0 and not options:
                notes.append({
                    "scope": f"attribute:{attr_id}",
                    "reason": f"「{content_score.attribute_display_name(attr)}」本地字典缺失，无法校验，已跳过",
                })
                # 本地字典缺失时 AI 也无从校验，不加入 pending
                continue

            candidate_values, reason, evidence, source_kind = _attribute_candidate_deterministic(
                product,
                attr,
                session=session,
                options=options,
                unmapped=unmapped,
                sources_text=sources_text,
                desc_id=desc_id,
                type_id=type_id,
                dict_cache=dict_cache,
            )
            if candidate_values:
                display = ", ".join(str(v.get("value") or "") for v in candidate_values)
                before_display = "; ".join(str(v.get("value") or v.get("dictionary_value_id")) for v in existing_values) if existing_values else ""
                suggestion = _suggestion(
                    key=f"attribute:{attr_id}",
                    field="attribute",
                    label=content_score.attribute_display_name(attr),
                    before=before_display,
                    after=display,
                    value=candidate_values,
                    source=source_kind,
                    reason=reason,
                    evidence=evidence,
                    safe=True,
                )
                suggestion["attributeId"] = attr_id
                suggestions.append(suggestion)
            else:
                notes.append({
                    "scope": f"attribute:{attr_id}",
                    "reason": f"「{content_score.attribute_display_name(attr)}」未生成建议：{reason}",
                })
                if not protected:
                    pending_ai_attrs.append(attr)

    # ---------------- AI（标题/描述/属性） ----------------
    corpus = " ".join(ai_sources.values())
    pending_attrs = (
        _ai_pending_attributes(
            pending_ai_attrs,
            session=session,
            desc_id=desc_id,
            type_id=type_id,
            dict_cache=dict_cache,
            corpus=corpus,
            limit=MAX_ATTRIBUTE_CANDIDATES,
        )
        if optimize_attributes
        else []
    )
    ai_result = _ai_copy(
        product,
        sources=ai_sources,
        schema_attrs=scored_attrs,
        pending=pending_attrs,
        need_title=need_title and optimize_title,
        need_description=need_description and optimize_description,
        rewrite_title=rewrite_title and optimize_title,
        rewrite_description=rewrite_description and optimize_description,
        desc_id=desc_id,
        type_id=type_id,
        session=session,
        dict_cache=dict_cache,
        notes=notes,
        allow_ai=allow_ai,
    )

    if optimize_title and ai_result.get("title"):
        ai_title = ai_result["title"]
        if title_missing or title_short or title_forbidden:
            safe_title = title_missing  # 空标题补全风险最低；短/禁词改写需人工确认
            suggestions.append(_suggestion(
                key="title",
                field="title",
                label="标题",
                before=title_raw,
                after=ai_title["value"],
                value=ai_title["value"],
                source="ai",
                reason=(
                    "AI 补全缺失标题" if title_missing
                    else "AI 优化偏短/含禁用词的标题"
                ),
                evidence=ai_title["evidence"],
                safe=safe_title,
            ))
        elif rewrite_title:
            suggestions.append(_suggestion(
                key="title",
                field="title",
                label="标题",
                before=title_raw,
                after=ai_title["value"],
                value=ai_title["value"],
                source="ai",
                reason="已开启允许改写标题，AI 改写草稿待审核",
                evidence=ai_title["evidence"],
                safe=False,
            ))

    if optimize_description and ai_result.get("description"):
        ai_desc = ai_result["description"]
        if desc_missing:
            suggestions.append(_suggestion(
                key="description",
                field="description",
                label="描述",
                before=desc_plain,
                after=ai_desc["value"],
                value=ai_desc["value"],
                source="ai",
                reason="AI 生成 101–500 字符俄语描述（仅基于现有商品资料）",
                evidence=ai_desc["evidence"],
                safe=False,
            ))
        elif rewrite_description:
            suggestions.append(_suggestion(
                key="description",
                field="description",
                label="描述",
                before=desc_plain,
                after=ai_desc["value"],
                value=ai_desc["value"],
                source="ai",
                reason="已开启允许改写描述，AI 改写草稿待审核",
                evidence=ai_desc["evidence"],
                safe=False,
            ))

    existing_ai_keys = {s["key"] for s in suggestions}
    for ai_attr in (ai_result.get("attributes") or []) if optimize_attributes else []:
        if ai_attr["key"] in existing_ai_keys:
            continue
        # 补上 before 展示
        attr_id = ai_attr.get("attributeId")
        existing_values = present.get(attr_id) or [] if attr_id else []
        if existing_values:
            ai_attr["before"] = "; ".join(str(v.get("value") or v.get("dictionary_value_id")) for v in existing_values)
        suggestions.append(ai_attr)

    # ---------------- 富内容（独立步骤，不混入 _ai_copy 文本请求） ----------------
    if not allow_rich:
        if allow_ai:
            notes.append({"scope": "richContent", "reason": "已关闭富内容生成（allowRichContent=false），跳过 richContent"})
    elif allow_ai:
        platform = str(product.get("platform") or "").strip().lower()
        if platform != "ozon":
            notes.append({"scope": "richContent", "reason": "仅 Ozon 商品支持富内容生成，已跳过 richContent"})
        else:
            from . import enrichment_rich

            locked_reason = enrichment_rich.collector_content_locked(product)
            if locked_reason:
                notes.append({"scope": "richContent", "reason": f"{locked_reason}，已跳过富内容生成"})
            else:
                rich_state = enrichment_rich.collector_rich_state(product)
                valid_existing = bool(rich_state.get("valid"))
                if valid_existing and not allow_replace_rich:
                    notes.append({"scope": "richContent", "reason": "已有有效富内容，默认保留不覆盖"})
                else:
                    from . import enrichment_templates

                    template, template_note = enrichment_templates.resolve_for_options(session, opts)
                    if template_note:
                        notes.append({"scope": "richContent", "reason": template_note})
                    rich_suggestion = _generate_rich_suggestion(
                        product,
                        rich_state=rich_state,
                        desc_len=desc_len,
                        has_rich=has_rich,
                        notes=notes,
                        template=template,
                        replace_existing=valid_existing and allow_replace_rich,
                    )
                    if rich_suggestion is not None:
                        suggestions.append(rich_suggestion)

    # ---------------- 排序、预估分 ----------------
    priority = {"title": 1, "description": 2, "hashtags": 3, "attribute": 4, "richContent": 5}
    suggestions.sort(key=lambda s: (priority.get(s.get("field"), 9), 0 if s.get("safe") else 1, s.get("key", "")))
    score_after = before_score
    if suggestions:
        try:
            score_after = _simulate_suggestions(
                product, suggestions, schema_by_id=schema_map,
                session=session, schema_cache=schema_cache,
            )
        except Exception as exc:  # noqa: BLE001 - 预估失败不影响建议本身
            notes.append({"scope": "score", "reason": f"应用后分数预估失败：{str(exc)[:120]}"})
    estimated_gain = round(max(0.0, score_after - before_score), 1)

    status = "success" if suggestions else "skipped"
    reason = "" if suggestions else "未发现可安全补全的内容"
    if not suggestions and schema_status != "ready":
        reason = f"{schema_note}，且未发现可补全的标题/描述/标签"
    if not suggestions and notes:
        # 优先使用有信息量的跳过原因
        for note in notes:
            if note.get("scope") in {"attributes", "title", "description"}:
                reason = str(note.get("reason") or reason)
                break

    return {
        "productId": product_id,
        "title": title_raw,
        "enrichVersion": ENRICH_VERSION,
        "baseHash": base_hash,
        "status": status,
        "reason": reason,
        "notes": notes,
        "suggestions": suggestions,
        "scoreBefore": before_score,
        "scoreAfterEstimate": score_after,
        "estimatedGain": estimated_gain,
        "schemaStatus": schema_status,
        "schemaNote": schema_note,
        "officialScoring": False,
        "requestedOptions": {
            "allowRewriteTitle": rewrite_title,
            "allowRewriteDescription": rewrite_description,
            "allowRichContent": allow_rich,
            "allowReplaceRichContent": allow_replace_rich,
            "optimizeTitle": optimize_title,
            "optimizeDescription": optimize_description,
            "optimizeHashtags": optimize_hashtags,
            "optimizeAttributes": optimize_attributes,
            "richTemplateId": str(opts.get("richTemplateId") or ""),
        },
    }


# ============================================================================
# 审核应用（写采集箱 products，不发布）
# ============================================================================


def _prepare_product_updates(
    product: dict[str, Any],
    selections: list[dict[str, Any]],
    *,
    session: Session,
    schema_status: str,
    schema_attrs: list[dict[str, Any]],
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
    allow_replace_rich_content: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], str, str]:
    """校验全部选中项 → (updates, applied_details, before_hash, after_preview_hash)。"""
    if not isinstance(selections, list) or not selections:
        raise EnrichmentError("请至少选择一项要应用的建议", code="no_selections")
    desc_id = content_score.positive_int(product.get("descriptionCategoryId") or product.get("description_category_id"))
    type_id = content_score.positive_int(product.get("typeId") or product.get("type_id"))
    schema_map = _schema_by_id(schema_attrs)
    updates: dict[str, Any] = {}
    details: list[dict[str, Any]] = []
    touched_attrs: dict[int, list[dict[str, Any]]] = {}
    touched_attr_schema: dict[int, dict[str, Any]] = {}

    for selection in selections:
        if not isinstance(selection, dict):
            raise EnrichmentError("应用项格式无效", code="invalid_selection")
        key = str(selection.get("key") or "").strip()
        raw_value = selection.get("value")
        if key == "title":
            new_value = _validate_title_text(raw_value)
            updates["title"] = new_value
            details.append({"key": key, "label": "标题", "before": product.get("title") or "", "after": new_value})
        elif key == "description":
            new_value = _validate_description_text(raw_value)
            updates["description"] = new_value
            details.append({
                "key": key,
                "label": "描述",
                "before": content_score.description_text(product)[0],
                "after": new_value,
            })
        elif key == "hashtags":
            new_value = _validate_hashtags_value(raw_value)
            updates["hashtags"] = new_value
            updates["tags"] = new_value
            details.append({
                "key": key,
                "label": "标签",
                "before": product.get("hashtags") or product.get("tags") or tag_rules.read_product_tags(product),
                "after": new_value,
            })
        elif key == "richContent":
            from . import enrichment_rich

            platform = str(product.get("platform") or "").strip().lower()
            if platform != "ozon":
                raise EnrichmentError("仅 Ozon 商品支持富内容，不能应用 richContent", code="platform_not_supported")
            locked_reason = enrichment_rich.collector_content_locked(product)
            if locked_reason:
                raise EnrichmentError(locked_reason, code="plain_description_locked")
            rich_state = enrichment_rich.collector_rich_state(product)
            replacing_valid = bool(rich_state.get("valid"))
            if replacing_valid and not allow_replace_rich_content:
                raise EnrichmentError(
                    "已有有效富内容，默认不允许覆盖（richContent 锁定）",
                    status_code=409,
                    code="rich_content_locked",
                )
            try:
                rich_json = enrichment_rich.validate_rich_content_value(raw_value)
            except enrichment_rich.RichContentInvalid as exc:
                raise EnrichmentError(f"富内容校验未通过：{exc}", code="invalid_rich_content") from exc
            updates["richContent"] = rich_json
            updates["contentType"] = "rich_content"
            try:
                document = json.loads(rich_json)
            except (TypeError, ValueError) as exc:
                raise EnrichmentError(f"富内容校验未通过：{exc}", code="invalid_rich_content") from exc
            before_summary = {
                "exists": bool(rich_state.get("exists")),
                "valid": bool(rich_state.get("valid")),
                "status": rich_state.get("status") or "missing",
                "digest": rich_state.get("digest") or "",
            }
            after_summary = {
                "exists": True,
                "valid": True,
                "status": "valid",
                "digest": enrichment_rich.rich_document_digest(document),
                "blocks": enrichment_rich.rich_document_block_count(document),
                "bytes": len(rich_json.encode("utf-8")),
            }
            detail_row: dict[str, Any] = {
                "key": key,
                "label": "富内容（图文描述）",
                "before": before_summary,
                "after": after_summary,
            }
            if replacing_valid:
                detail_row["replacedExisting"] = True
            details.append(detail_row)
        elif key.startswith("attribute:"):
            attr_id = content_score.normalize_attribute_id(key.split(":", 1)[1])
            if not attr_id:
                raise EnrichmentError(f"无效属性键：{key}", code="invalid_selection")
            if schema_status != "ready" or attr_id not in schema_map:
                raise EnrichmentError(
                    f"缺少本地类目属性定义，无法校验属性 {attr_id}",
                    code="schema_missing",
                )
            attr = schema_map[attr_id]
            if attr_id in content_score._EXCLUDED_ATTRIBUTE_IDS:
                raise EnrichmentError("该属性为文本/媒体系统字段，不允许通过属性应用写入", code="attribute_not_writable")
            new_values = validate_attribute_values(
                session, attr, raw_value, desc_id=desc_id, type_id=type_id, dict_cache=dict_cache
            )
            existing_values = content_score.product_attribute_map(product).get(attr_id) or []
            if content_score.is_attribute_filled(attr, existing_values):
                dictionary = content_score.positive_int(attr.get("dictionary_id")) > 0
                if _canonical_values(existing_values, dictionary=dictionary) != _canonical_values(new_values, dictionary=dictionary):
                    raise EnrichmentError(
                        f"属性「{content_score.attribute_display_name(attr)}」已有有效值，不允许覆盖",
                        code="attribute_locked",
                    )
            touched_attrs[attr_id] = new_values
            touched_attr_schema[attr_id] = attr
            details.append({
                "key": key,
                "label": content_score.attribute_display_name(attr),
                "before": [str(v.get("value") or v.get("dictionary_value_id")) for v in existing_values],
                "after": [str(v.get("value") or "") for v in new_values],
            })
        else:
            raise EnrichmentError(
                f"不支持的字段：{key}（只允许 title/description/hashtags/richContent/attribute:<id>）",
                code="field_not_allowed",
            )

    if touched_attrs:
        existing_rows = copy.deepcopy(product.get("attributes") or [])
        remaining: list[Any] = []
        for row in existing_rows:
            if isinstance(row, dict):
                aid = content_score.normalize_attribute_id(row.get("id") or row.get("attrId") or row.get("attribute_id"))
                if aid in touched_attrs:
                    continue
            remaining.append(row)
        for attr_id in sorted(touched_attrs):
            remaining.append(build_attribute_row(touched_attr_schema[attr_id], touched_attrs[attr_id]))
        updates["attributes"] = _dedupe_single_valued_attributes(remaining, schema_map)

    return updates, details, product_hash(product), product_hash({**product, **updates})


def _append_audit(session: Session, product_id: str, entry: dict[str, Any]) -> None:
    from .models import Product

    row = session.get(Product, str(product_id))
    if row is None:
        return
    extra = dict(row.extra or {})
    audit = list(extra.get("enrichmentAudit") or [])
    audit.append(entry)
    extra["enrichmentAudit"] = audit[-MAX_MARKETING_AUDIT:]
    row.extra = extra
    session.flush()


def apply_product_selections(
    session: Session,
    *,
    product_id: str,
    base_hash: str,
    selections: list[dict[str, Any]],
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
    allow_replace_rich_content: bool = False,
) -> dict[str, Any]:
    """把用户勾选的建议写回采集箱商品：baseHash 冲突检查 + 重新校验 + 审计。"""
    product = catalog_service.find_by_id(session, product_id)
    if not product:
        raise EnrichmentError("采集箱商品不存在", status_code=404, code="not_found")
    if not base_hash:
        raise EnrichmentError("缺少 baseHash，无法确认商品版本；请重新生成建议", code="missing_base_hash")
    current_hash = product_hash(product)
    if str(base_hash) != current_hash:
        preview = content_score.score_product(product, session=session, schema_cache=schema_cache or {}, include_status=False)
        raise EnrichmentError(
            "商品数据已变更，请重新生成建议后再应用",
            status_code=409,
            code="conflict",
            extra={"currentBaseHash": current_hash, "currentScore": preview.get("score")},
        )

    schema_cache = schema_cache if schema_cache is not None else {}
    schema_status, schema_attrs, schema_note = content_score.load_schema_attributes(session, product, schema_cache)
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    score_before = content_score.score_product(
        product, session=session, schema_cache=schema_cache, include_status=False
    )["score"]

    updates, details, before_hash, _ = _prepare_product_updates(
        product,
        selections,
        session=session,
        schema_status=schema_status,
        schema_attrs=schema_attrs,
        dict_cache=dict_cache,
        allow_replace_rich_content=allow_replace_rich_content,
    )
    applied_keys = [row["key"] for row in details]
    replaced_rich = any(row.get("replacedExisting") for row in details)
    updated = catalog_service.update_product(session, product_id, updates, restrict=False)
    if not updated:
        raise EnrichmentError("采集箱商品不存在", status_code=404, code="not_found")
    session.flush()
    # 重新读取数据库规范化后的行（如 updatedAt 经数据库存储精度/时区归一），
    # 确保返回的 resultHash 与后续读取/再次 apply 时计算的 baseHash 一致。
    normalized = catalog_service.find_by_id(session, product_id) or updated
    card_after = content_score.score_product(
        normalized, session=session, schema_cache=schema_cache, include_status=False
    )
    result_hash = product_hash(normalized)
    audit_entry = {
        "at": _now_iso(),
        "version": ENRICH_VERSION,
        "previewVersion": card_after.get("previewVersion"),
        "baseHash": before_hash,
        "resultHash": result_hash,
        "appliedKeys": applied_keys,
        "changes": [
            {
                "key": row["key"],
                "label": row.get("label"),
                "before": row.get("before"),
                "after": row.get("after"),
                **({"replacedExisting": True} if row.get("replacedExisting") else {}),
            }
            for row in details
        ],
        "scoreBefore": score_before,
        "scoreAfter": card_after.get("score"),
        "schemaStatus": schema_status,
        "schemaNote": schema_note,
    }
    if replaced_rich:
        audit_entry["replacedRichContent"] = True
    _append_audit(session, product_id, audit_entry)
    session.flush()
    refreshed = catalog_service.find_by_id(session, product_id) or updated
    result: dict[str, Any] = {
        "productId": product_id,
        "ok": True,
        "appliedKeys": applied_keys,
        "changes": audit_entry["changes"],
        "baseHash": result_hash,
        "scoreBefore": score_before,
        "scoreAfter": card_after.get("score"),
        "score": card_after.get("score"),
        "preview": card_after,
        "audit": audit_entry,
        "updatedAt": refreshed.get("updatedAt"),
    }
    if replaced_rich:
        result["replacedRichContent"] = True
    return result


def apply_batch(session: Session, items: list[dict[str, Any]]) -> dict[str, Any]:
    """批量应用：逐项独立处理，单项冲突/校验失败不阻断其他项，返回逐项结果。"""
    results: list[dict[str, Any]] = []
    applied = 0
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for item in items or []:
        product_id = str((item or {}).get("productId") or "").strip()
        if not product_id:
            results.append({
                "productId": "",
                "ok": False,
                "status": "invalid",
                "code": "missing_product_id",
                "error": "缺少 productId",
                "httpStatus": 422,
            })
            continue
        try:
            with session.begin_nested():
                result = apply_product_selections(
                    session,
                    product_id=product_id,
                    base_hash=str((item or {}).get("baseHash") or ""),
                    selections=(item or {}).get("selections") or [],
                    schema_cache=schema_cache,
                    allow_replace_rich_content=bool((item or {}).get("allowReplaceRichContent", False)),
                )
            applied += 1
            results.append(result)
        except EnrichmentError as exc:
            status = "conflict" if exc.status_code == 409 else "invalid" if exc.status_code == 422 else "error"
            if exc.code == "not_found":
                status = "not_found"
            results.append({
                "productId": product_id,
                "ok": False,
                "status": status,
                "code": exc.code,
                "error": exc.message,
                "httpStatus": exc.status_code,
                **exc.extra,
            })
        except Exception as exc:  # noqa: BLE001 - 批量中单项意外错误不拖垮整批
            results.append({
                "productId": product_id,
                "ok": False,
                "status": "error",
                "code": "internal_error",
                "error": f"应用失败：{type(exc).__name__}: {str(exc)[:160]}",
                "httpStatus": 500,
            })
    return {"results": results, "applied": applied, "failed": len(results) - applied}
