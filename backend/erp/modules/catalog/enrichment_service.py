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

ENRICH_VERSION = "collect-enrich/v2"
# 单次 AI 请求最多携带的属性数；超出则分批请求（不再硬截断为 8 个）。
AI_ATTRIBUTE_BATCH_SIZE = 8
# 单商品最多调用 AI 的属性批次数（总预算 = 批大小 × 批次数 = 32 个属性）。
AI_MAX_ATTRIBUTE_BATCHES = 4
AI_MAX_ATTRIBUTE_CANDIDATES = AI_ATTRIBUTE_BATCH_SIZE * AI_MAX_ATTRIBUTE_BATCHES
MAX_MARKETING_AUDIT = 20
TITLE_MIN_CHARS = 15
MAX_ATTRIBUTE_CANDIDATES = AI_MAX_ATTRIBUTE_CANDIDATES  # 兼容旧导出名；语义为总预算而非单批截断

# 兼容旧逻辑的受保护关键词：仅在属性 ID 未命中下列显式策略表时作为兜底。
_PROTECTED_ATTR_KEYWORDS = (
    "вес", "габарит", "размер", "длина", "ширина", "высота",
    "сертификат", "декларац", "гарант", "срок", "страна", "изготовител",
    "производител", "модель", "артикул", "тн вэд", "тнвэд", "штрихкод",
    "комплект", "упаковк", "масса",
)
_BRAND_NAME_KEYS = {"бренд", "brand", "品牌"}

# 按属性 ID 的受保护字段策略表（P1-2）。
# mode:
# - evidence_allow: 允许基于原文/1688 证据自动/AI 补填，必须带引用；
# - evidence_optional: 仅在有明确该类证据时补填（非计分，作为可选信息），不推断；
# - manual_condition: 仅当明确商家/供应商政策或卖家模板存在时可补，否则留空；
# - never_ai: 永不 AI/自动填充，仅人工/知识库；
# - deterministic_default: 发布基线确定性默认值（空/无相反证据时才填）；
# - no_random_default: 不随机生成默认值，缺少证据则人工确认。
_PROTECTED_ATTRIBUTE_POLICIES: dict[int, dict[str, str]] = {
    4384: {"mode": "evidence_allow", "label": "配套（Комплектация）",
           "reason": "需从 1688 规格/套装内容/描述中提取并附原文引用"},
    4383: {"mode": "evidence_allow", "label": "商品重量（克）",
           "reason": "需 1688/商品资料中的重量证据（支持 kg→g 换算）"},
    8513: {"mode": "evidence_allow", "label": "每包数量",
           "reason": "需包装规格/每包件数证据"},
    4497: {"mode": "evidence_optional", "label": "含包装重量",
           "reason": "仅当存在包装重量/毛重证据时补填，不用商品净重推断"},
    10400: {"mode": "manual_condition", "label": "保修（Гарантия）",
            "reason": "仅当有明确商家/供应商质保政策或卖家模板时填写，禁止 AI 猜测"},
    22232: {"mode": "never_ai", "label": "HS 编码",
            "reason": "合规字段，禁止 AI/自动填充，仅人工或知识库确认"},
    85: {"mode": "deterministic_default", "label": "品牌",
         "reason": "空品牌/无品牌证据时默认 126745801（Нет бренда）"},
    8229: {"mode": "deterministic_default", "label": "类型",
           "reason": "空值时默认使用类目 typeId"},
    4389: {"mode": "deterministic_default", "label": "原产国",
           "reason": "空值且无相反证据时默认 90296（Китай）"},
    9048: {"mode": "deterministic_default", "label": "型号名称",
           "reason": "空值时使用与发布 payload 相同的 MOD-<md5前8位> 确定性规则"},
    8292: {"mode": "no_random_default", "label": "合并编号",
           "reason": "禁止随机生成，需人工确认"},
    8205: {"mode": "no_random_default", "label": "保质期",
           "reason": "禁止默认填 1095 天或随机生成，需真实包装/供应商证据或人工确认"},
}
_DETERMINISTIC_DEFAULT_IDS = (85, 8229, 4389, 9048)
_EVIDENCE_ALLOWED_IDS = frozenset({4384, 4383, 8513, 4497})
_NO_AI_PROTECTED_IDS = frozenset({10400, 22232, 8292, 8205})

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


def attribute_protected_policy(attr: dict[str, Any]) -> dict[str, Any] | None:
    """按属性 ID 返回受保护策略；未命中显式表时回退旧关键词，但仍只做人工跳过。"""
    attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
    explicit = _PROTECTED_ATTRIBUTE_POLICIES.get(attr_id)
    if explicit:
        return {**explicit, "attributeId": attr_id, "keyword": ""}
    names = " ".join(
        str(attr.get(key) or "").casefold()
        for key in ("name", "name_zh", "name_ru")
    ).replace("ё", "е")
    for keyword in _PROTECTED_ATTR_KEYWORDS:
        if keyword in names:
            return {
                "mode": "manual",
                "label": content_score.attribute_display_name(attr),
                "reason": "受保护字段（关键词匹配），需人工核对",
                "keyword": keyword,
                "attributeId": attr_id,
            }
    return None


def _is_protected_attribute(attr: dict[str, Any]) -> str:
    """兼容旧调用：返回命中的受保护关键词/策略说明；未受保护返回空串。"""
    policy = attribute_protected_policy(attr)
    if not policy:
        return ""
    if policy.get("keyword"):
        return str(policy["keyword"])
    return str(policy.get("label") or policy.get("mode") or "protected")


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
        # 发布基线平台常量（无品牌/中国/typeId）在本地字典缺失或未同步时仍允许校验，
        # 与 publish/payload.py 的固定注入保持一致。
        platform_candidates: dict[int, dict[str, Any]] = {}
        for raw_item in raw_list:
            candidate_id = 0
            if isinstance(raw_item, dict):
                candidate_id = content_score.positive_int(
                    raw_item.get("dictionary_value_id")
                    or raw_item.get("dictionaryValueId")
                    or raw_item.get("value_id")
                    or raw_item.get("id")
                )
            if candidate_id:
                platform_option = _detect_platform_default_option(attr_id, candidate_id, type_id=type_id)
                if platform_option:
                    platform_candidates[candidate_id] = platform_option
        if not options and not platform_candidates:
            raise EnrichmentError("本地字典缺失，无法校验字典属性值", code="dictionary_missing")
        option_index: dict[int, dict[str, Any]] = {}
        for option in options:
            option_id = content_score.positive_int(option.get("value_id") or option.get("id"))
            if option_id:
                option_index[option_id] = option
        for candidate_id, option in platform_candidates.items():
            option_index.setdefault(candidate_id, option)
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
                    platform_option = _detect_platform_default_option(attr_id, option_id, type_id=type_id)
                    if platform_option:
                        allowed |= {
                            _norm_label(platform_option.get(k))
                            for k in ("value", "value_zh", "value_ru")
                        }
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


# ============================================================================
# 1688 证据上下文 / 默认值 / 受保护字段策略辅助（P0-5 / P1-1 / P1-2 / P1-3）
# ============================================================================

_SENSITIVE_KEY_RE = re.compile(
    r"price|cost|amount|currency|cookie|token|secret|password|passwd|auth|credential|session|header|url|link"
    r"|价格|成本|售价|采购价|金额|币种",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+|//[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", re.IGNORECASE)
# 行内敏感键值（如 SKU 规格字符串里夹带的 price: 12 / cookie: xxx），整段剔除。
_SENSITIVE_INLINE_RE = re.compile(
    r"(?:price|cost|amount|currency|cookie|token|secret|password|passwd|auth|credential|session|header|url|link"
    r"|价格|成本|售价|采购价|金额|币种)\s*[:=：]\s*[^|;\n,，]*",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_SOURCE_TYPE_MAP: dict[str, str] = {
    "title": "product_title",
    "sourceTitle": "product_title",
    "description": "product_description",
    "sourceDescription": "product_description",
    "characteristics": "product_characteristics",
    "brand": "product_brand",
    "1688.characteristics": "1688_characteristics",
    "1688.specs": "1688_sku_specs",
    "1688.packaging": "1688_packaging",
    "1688.weight": "1688_weight",
}
_SOURCE_1688_KEYS = ("1688.characteristics", "1688.specs", "1688.packaging", "1688.weight")
_WEIGHT_TITLE_RE = re.compile(r"(?:^|\W)(?:вес|масса|weight|重量)(?:\W|$)|вес\s+товара|商品重量|净重|毛重|брутто|gross", re.IGNORECASE)
_PACKAGING_TITLE_RE = re.compile(r"упаков|брутто|gross|package|packag|含包装|包装重量|毛重|вес\s+с\s+упаковк|weight\s+with", re.IGNORECASE)
_SET_CONTENT_TITLE_RE = re.compile(r"комплектац|комплект|в\s+наборе|набор|配件|套装|清单|包装清单|包含|состав\s+комплекта|set\s+contents|package\s+contents", re.IGNORECASE)
_PACK_QTY_TITLE_RE = re.compile(r"упаков|per\s+pack|每包|包装数量|количество\s+в\s+упаковке|pcs\s+per|шт\s+в\s+упаковке|每盒|每袋|每箱", re.IGNORECASE)
_WARRANTY_TITLE_RE = re.compile(r"гарант|warranty|guarantee|质保|保修", re.IGNORECASE)
_COUNTRY_TITLE_RE = re.compile(r"страна|原产国|country|产地|manufacturer\s+country|made\s+in", re.IGNORECASE)
_BRAND_TITLE_RE = re.compile(r"^(?:бренд|brand|品牌)$", re.IGNORECASE)


def _scrub_evidence_text(value: Any, *, limit: int = 240) -> str:
    text = str(value if value is not None else "")
    text = _URL_RE.sub("", text)
    text = _SENSITIVE_INLINE_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip(" :：;,，|")
    text = re.sub(r"\s*\|\s*(\||$)", " ", text).strip(" :：;,，|")
    return text[:limit]


def _trim_source_text(text: str, limit: int = 3600) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip()


def _scrub_source_block(value: Any, *, limit: int = 3600) -> str:
    """按行清理送 AI 的 source 文本：剔除 URL、价格/凭证/内部链接等敏感片段。"""
    lines: list[str] = []
    for raw_line in str(value if value is not None else "").splitlines():
        line = _scrub_evidence_text(raw_line, limit=limit)
        if line:
            lines.append(line)
    return _trim_source_text("\n".join(lines), limit=limit)


def _flatten_evidence_value(value: Any) -> str:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return _scrub_evidence_text(value)
    if isinstance(value, list):
        parts = [_flatten_evidence_value(item) for item in value]
        return "; ".join(part for part in parts if part)
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            if _SENSITIVE_KEY_RE.search(str(key)):
                continue
            text = _flatten_evidence_value(item)
            if text:
                parts.append(f"{key}={text}")
        return "; ".join(parts)
    return ""


def _iter_characteristic_rows(product: dict[str, Any]) -> list[tuple[str, str]]:
    extra = product.get("extra") if isinstance(product.get("extra"), dict) else {}
    raw_groups: list[Any] = []
    for holder in (product, extra):
        for key in ("characteristics", "features"):
            raw = holder.get(key) if isinstance(holder, dict) else None
            if raw:
                raw_groups.append(raw)
    rows: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_groups:
        if isinstance(raw, dict):
            iterable = [{"title": k, "value": v} for k, v in raw.items()]
        elif isinstance(raw, list):
            iterable = raw
        else:
            continue
        for row in iterable:
            if not isinstance(row, dict):
                continue
            # 兼容 features 的 {name/key: ...} 形状，但过滤价格/凭证类键
            title = row.get("title") or row.get("name") or row.get("key") or row.get("label") or ""
            if _SENSITIVE_KEY_RE.search(str(title)):
                continue
            if "value" in row:
                value = _flatten_evidence_value(row.get("value"))
            elif isinstance(row.get("values"), list):
                value = _flatten_evidence_value(row.get("values"))
            else:
                value = ""
            title_text = _scrub_evidence_text(title, limit=80)
            if not title_text or not value:
                continue
            pair = (title_text, value)
            if pair in seen:
                continue
            seen.add(pair)
            rows.append(pair)
            if len(rows) >= 60:
                return rows
    return rows


def _sku_spec_rows(product: dict[str, Any]) -> list[dict[str, str]]:
    extra = product.get("extra") if isinstance(product.get("extra"), dict) else {}
    raw_skus: list[Any] = []
    for holder in (product, extra):
        for key in ("skus", "skuMatrix", "sku_matrix", "skuAttrs", "sku_attrs"):
            raw = holder.get(key) if isinstance(holder, dict) else None
            if raw:
                raw_skus.append(raw)
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_skus:
        items = raw if isinstance(raw, list) else [raw]
        for item in items:
            if not isinstance(item, dict):
                continue
            parts: list[str] = []
            name = ""
            for key, value in item.items():
                key_text = str(key)
                if _SENSITIVE_KEY_RE.search(key_text):
                    continue
                text = _flatten_evidence_value(value)
                if not text:
                    continue
                if key_text in {"sku", "name", "combo", "spec", "specs", "specName", "spec_name", "skuName", "sku_name"} and not name:
                    name = text
                parts.append(f"{key_text}: {text}")
            if not parts:
                continue
            line = " | ".join(parts)[:400]
            if line in seen:
                continue
            seen.add(line)
            rows.append({"name": name[:120], "spec": line})
            if len(rows) >= 12:
                return rows
    return rows


def _collect_weight_fields(product: dict[str, Any]) -> list[tuple[str, str, str]]:
    """收集重量字段 → [(raw_text, quote, origin_key)]，不含价格等敏感字段。"""
    extra = product.get("extra") if isinstance(product.get("extra"), dict) else {}
    result: list[tuple[str, str, str]] = []

    def add_from(holder: dict[str, Any], prefix: str = "") -> None:
        if not isinstance(holder, dict):
            return
        weight_text = holder.get("weight")
        weight_value = holder.get("weightValue", holder.get("weight_value"))
        weight_unit = holder.get("weightUnit", holder.get("weight_unit")) or "g"
        if weight_text not in (None, "", 0) and not isinstance(weight_text, bool):
            if isinstance(weight_text, (int, float)):
                raw = f"{weight_text} {weight_unit}"
                quote = f"{prefix}weight: {raw}"
            else:
                text = _scrub_evidence_text(weight_text, limit=80)
                if text and not _NUMBER_UNIT_RE.search(text):
                    text = f"{text} {weight_unit}"
                raw = text
                quote = f"{prefix}weight: {text}"
            if raw:
                result.append((raw, quote, "1688.weight"))
        if weight_value not in (None, "", 0) and not isinstance(weight_value, bool):
            raw = f"{weight_value} {weight_unit}"
            result.append((raw, f"{prefix}weight: {raw}", "1688.weight"))

    add_from(product)
    add_from(extra, "extra.")
    for key in ("skus", "sku_list"):
        skus = product.get(key) or extra.get(key)
        if isinstance(skus, list):
            for sku in skus[:10]:
                if isinstance(sku, dict):
                    add_from(sku, "sku.")
    return result


def _collect_packaging_fields(product: dict[str, Any]) -> list[tuple[str, Any, str]]:
    extra = product.get("extra") if isinstance(product.get("extra"), dict) else {}
    fields: list[tuple[str, Any, str]] = []
    packaging_keys = (
        "packageWeight", "package_weight", "packagingWeight", "packaging_weight",
        "grossWeight", "gross_weight", "weightWithPackaging", "weight_with_packaging",
        "packageQty", "package_qty", "packQty", "pack_qty", "quantityPerPack",
        "quantity_per_pack", "pcsPerPack", "pcs_per_pack", "itemsPerPack",
        "items_per_pack", "packQuantity", "pack_quantity", "每包数量", "包装数量",
        "毛重", "含包装重量", "包装重量",
    )
    def scan(holder: dict[str, Any], prefix: str = "") -> None:
        if not isinstance(holder, dict):
            return
        for key in packaging_keys:
            if key in holder and holder.get(key) not in (None, "", 0) and not isinstance(holder.get(key), bool):
                if _SENSITIVE_KEY_RE.search(key):
                    continue
                fields.append((key, holder.get(key), prefix))
        for nested_key in ("packaging", "package", "packageInfo", "package_info"):
            nested = holder.get(nested_key)
            if isinstance(nested, dict):
                for key, value in nested.items():
                    if _SENSITIVE_KEY_RE.search(str(key)):
                        continue
                    if value not in (None, "", 0) and not isinstance(value, bool):
                        fields.append((f"{nested_key}.{key}", value, prefix))
    scan(product)
    scan(extra, "extra.")
    skus = product.get("skus") or extra.get("skus")
    if isinstance(skus, list):
        for sku in skus[:5]:
            if isinstance(sku, dict):
                scan(sku, "sku.")
    return fields


_NUMBER_UNIT_RE = re.compile(
    r"([0-9]{1,9}(?:[.,][0-9]{1,4})?)\s*(кг|kg|килограмм\w*|г|гр|g|克|千克|公斤|斤)?",
    re.IGNORECASE,
)


def _parse_weight_grams(value: Any, default_unit: str = "g") -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().casefold().replace(",", ".")
    if not text:
        return None
    match = _NUMBER_UNIT_RE.search(text)
    if not match:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None
    unit = (match.group(2) or default_unit or "g").casefold()
    if number <= 0:
        return None
    if unit in {"кг", "kg"} or unit.startswith("килограмм") or unit in {"千克", "公斤"}:
        grams = number * 1000.0
    elif unit in {"г", "гр", "g", "克"}:
        grams = number
    elif unit == "斤":
        grams = number * 500.0
    else:
        return None
    if grams <= 0 or grams > 500_000:
        return None
    return round(grams, 3)


def _format_grams(grams: float) -> str:
    if abs(grams - round(grams)) < 1e-6:
        return str(int(round(grams)))
    return format(grams, "f").rstrip("0").rstrip(".")


def _unit_from_title(title: str) -> str:
    lowered = str(title or "").casefold()
    if "кг" in lowered or "kg" in lowered:
        return "kg"
    if "克" in lowered or "千克" in lowered:
        return "kg" if "千克" in lowered else "g"
    return "g"


def _weight_evidence(
    product: dict[str, Any],
    characteristics: list[tuple[str, str]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """收集净重证据：商品重量字段 + 特征首行重量 + SKU 重量。

    返回 (evidence_rows, conflicts)。每行 {grams, quote, source, sourceType}。
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(grams: float | None, quote: str, source: str, raw: str) -> None:
        if grams is None or not quote:
            return
        key = f"{grams}|{quote}"
        if key in seen:
            return
        seen.add(key)
        rows.append({
            "grams": grams,
            "quote": quote[:240],
            "source": source,
            "sourceType": _SOURCE_TYPE_MAP.get(source, "1688_weight"),
            "raw": raw,
        })

    for raw, quote, source in _collect_weight_fields(product):
        unit = "kg" if _unit_from_title(quote) == "kg" else "g"
        # 字段里若自带单位，由 _parse_weight_grams 优先识别
        add(_parse_weight_grams(raw, default_unit=unit), quote, source, raw)
    for title, value in characteristics:
        if not _WEIGHT_TITLE_RE.search(title):
            continue
        if _PACKAGING_TITLE_RE.search(title):
            continue
        unit = _unit_from_title(title)
        grams = _parse_weight_grams(f"{value} {unit}" if not _NUMBER_UNIT_RE.search(value) else value, default_unit=unit)
        add(grams, f"{title}: {value}", "1688.characteristics", value)
    distinct = {row["grams"] for row in rows}
    conflicts = [str(g) for g in sorted(distinct)] if len(distinct) > 1 else []
    return rows, conflicts


def _packaging_weight_evidence(
    product: dict[str, Any],
    characteristics: list[tuple[str, str]],
) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(raw: Any, quote: str, source: str) -> None:
        grams = _parse_weight_grams(raw, default_unit="g")
        if grams is None:
            return
        key = f"{grams}|{quote}"
        if key in seen:
            return
        seen.add(key)
        rows.append({
            "grams": grams,
            "quote": quote[:240],
            "source": source,
            "sourceType": _SOURCE_TYPE_MAP.get(source, "1688_packaging"),
        })

    for key, value, prefix in _collect_packaging_fields(product):
        lowered = str(key).casefold()
        if "qty" in lowered or "quantity" in lowered or "pcs" in lowered or "items" in lowered:
            continue
        if not any(word in lowered for word in ("weight", "gross", "毛重", "含包装", "包装重量", "вес")):
            continue
        text = _scrub_evidence_text(value, limit=80)
        add(value, f"{prefix}{key}: {text}", "1688.packaging")
    for title, value in characteristics:
        if not _PACKAGING_TITLE_RE.search(title):
            continue
        if not _WEIGHT_TITLE_RE.search(title) and "weight" not in title.casefold() and "вес" not in title.casefold():
            continue
        unit = _unit_from_title(title)
        raw = value if _NUMBER_UNIT_RE.search(value) else f"{value} {unit}"
        add(raw, f"{title}: {value}", "1688.characteristics")
    distinct = {row["grams"] for row in rows}
    conflicts = [str(g) for g in sorted(distinct)] if len(distinct) > 1 else []
    return rows, conflicts


def _pack_qty_evidence(
    product: dict[str, Any],
    characteristics: list[tuple[str, str]],
) -> tuple[dict[str, Any] | None, list[str]]:
    candidates: list[dict[str, Any]] = []
    seen: set[int] = set()

    def add(raw: Any, quote: str, source: str) -> None:
        match = re.search(r"([0-9]{1,6})", _scrub_evidence_text(raw, limit=80))
        if not match:
            return
        try:
            qty = int(match.group(1))
        except ValueError:
            return
        if qty <= 0 or qty > 10000 or qty in seen:
            return
        seen.add(qty)
        candidates.append({"qty": qty, "quote": quote[:240], "source": source,
                           "sourceType": _SOURCE_TYPE_MAP.get(source, "1688_packaging")})

    for key, value, prefix in _collect_packaging_fields(product):
        lowered = str(key).casefold()
        if not any(word in lowered for word in ("qty", "quantity", "pcs", "items", "每包", "包装数量", "pack")):
            continue
        if "weight" in lowered:
            continue
        add(value, f"{prefix}{key}: {_scrub_evidence_text(value, limit=80)}", "1688.packaging")
    for title, value in characteristics:
        if not _PACK_QTY_TITLE_RE.search(title):
            continue
        add(value, f"{title}: {value}", "1688.characteristics")
    if len(candidates) == 1:
        return candidates[0], []
    if len(candidates) > 1:
        return None, [str(row["qty"]) for row in candidates]
    return None, []


def _set_contents_evidence(characteristics: list[tuple[str, str]]) -> dict[str, Any] | None:
    for title, value in characteristics:
        if not _SET_CONTENT_TITLE_RE.search(title):
            continue
        text = _scrub_evidence_text(value, limit=200)
        if not text or text.casefold() in {"нет", "无", "none", "n/a", "-"}:
            continue
        return {
            "text": text,
            "quote": f"{title}: {value}"[:240],
            "source": "1688.characteristics",
            "sourceType": "1688_characteristics",
        }
    return None


def _warranty_evidence(
    product: dict[str, Any],
    characteristics: list[tuple[str, str]],
) -> dict[str, Any] | None:
    extra = product.get("extra") if isinstance(product.get("extra"), dict) else {}
    for holder, prefix in ((product, ""), (extra, "extra.")):
        if not isinstance(holder, dict):
            continue
        for key in ("warranty", "warrantyText", "warranty_text", "supplierWarranty",
                    "supplier_warranty", "merchantWarranty", "merchant_warranty",
                    "warrantyOptionId", "warranty_option_id"):
            value = holder.get(key)
            if value in (None, "", 0) or isinstance(value, bool):
                continue
            if key in {"warrantyOptionId", "warranty_option_id"}:
                return {
                    "optionId": content_score.positive_int(value),
                    "text": "",
                    "quote": f"{prefix}{key}: {value}",
                    "source": "merchant_warranty",
                    "sourceType": "merchant_policy",
                }
            text = _scrub_evidence_text(value, limit=120)
            if text:
                return {
                    "text": text,
                    "quote": f"{prefix}{key}: {text}",
                    "source": "merchant_warranty",
                    "sourceType": "merchant_policy",
                }
    for title, value in characteristics:
        if not _WARRANTY_TITLE_RE.search(title):
            continue
        text = _scrub_evidence_text(value, limit=120)
        if text:
            return {
                "text": text,
                "quote": f"{title}: {value}"[:240],
                "source": "1688.characteristics",
                "sourceType": "1688_characteristics",
            }
    return None


def _collect_1688_evidence(product: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """构造发给 AI 的 1688 证据上下文与可引用 source 文本。

    只保留特征键值（含中文）、SKU 规格/名称、重量/包装尺寸与数量、媒体计数；
    明确排除价格/成本/币种/Cookie/凭证/内部 URL，全部内容截断。
    """
    characteristics = _iter_characteristic_rows(product)
    sku_rows = _sku_spec_rows(product)
    weight_rows, _ = _weight_evidence(product, characteristics)
    packaging_rows, _ = _packaging_weight_evidence(product, characteristics)
    pack_qty, _ = _pack_qty_evidence(product, characteristics)
    set_contents = _set_contents_evidence(characteristics)
    warranty = _warranty_evidence(product, characteristics)
    packaging_fields = [
        {"key": _scrub_evidence_text(key, limit=60), "value": _scrub_evidence_text(value, limit=120), "prefix": prefix}
        for key, value, prefix in _collect_packaging_fields(product)
    ][:20]
    media = {
        "image_count": len(content_score.image_urls(product)),
        "detail_image_count": len(content_score._url_list(product.get("detailImages"))),
        "video_count": 0,
        "has_video": content_score.has_video(product),
    }
    videos = content_score._url_list(product.get("videos")) + content_score._url_list(product.get("videoList"))
    if videos:
        media["video_count"] = len(dict.fromkeys(videos))
    elif product.get("coverVideoUrl") or product.get("videoUrl"):
        media["video_count"] = 1

    packaging = {
        "fields": packaging_fields,
        "weight_lines": [
            {"grams": row["grams"], "quote": row["quote"], "source": row["source"]}
            for row in packaging_rows
        ],
        "qty": pack_qty["qty"] if pack_qty else None,
        "qty_quote": pack_qty["quote"] if pack_qty else "",
    }
    context: dict[str, Any] = {
        "source": "1688" if (characteristics or sku_rows or weight_rows or packaging_fields) else "none",
        "characteristics": [{"title": t, "value": v} for t, v in characteristics[:40]],
        "sku_specs": [{"name": row["name"], "spec": row["spec"]} for row in sku_rows[:10]],
        "weight": [
            {"grams": row["grams"], "quote": row["quote"], "source": row["source"]}
            for row in weight_rows[:10]
        ],
        "weight_fields": {
            "weight": _scrub_evidence_text(product.get("weight"), limit=80),
            "weightValue": product.get("weightValue", product.get("weight_value")),
            "weightUnit": product.get("weightUnit", product.get("weight_unit")) or "",
            "length": product.get("length"),
            "width": product.get("width"),
            "height": product.get("height"),
        },
        "packaging": packaging,
        "set_contents": set_contents["text"] if set_contents else "",
        "media": media,
    }
    if warranty:
        # 质保政策涉及商业承诺：仅作为确定性字典匹配依据，不提示 AI 猜测
        context["warranty_policy_present"] = True
    sources: dict[str, str] = {}
    if characteristics:
        sources["1688.characteristics"] = _trim_source_text(
            "\n".join(f"{title}: {value}" for title, value in characteristics)
        )
    if sku_rows:
        sources["1688.specs"] = _trim_source_text(
            "\n".join(row["spec"] for row in sku_rows)
        )
    packaging_lines = [f"{row['quote']}" for row in packaging_rows]
    for field in packaging_fields:
        line = f"{field['prefix']}{field['key']}: {field['value']}"
        if line not in packaging_lines:
            packaging_lines.append(line)
    if pack_qty:
        packaging_lines.append(pack_qty["quote"])
    if packaging_lines:
        sources["1688.packaging"] = _trim_source_text("\n".join(dict.fromkeys(packaging_lines)))
    weight_lines = [row["quote"] for row in weight_rows]
    for raw, quote, _source in _collect_weight_fields(product):
        if quote not in weight_lines:
            weight_lines.append(quote)
    if weight_lines:
        sources["1688.weight"] = _trim_source_text("\n".join(dict.fromkeys(weight_lines)))
    return context, sources


def evidence_source_type(source_key: str) -> str:
    key = str(source_key or "").strip()
    if not key:
        return ""
    if key in _SOURCE_TYPE_MAP:
        return _SOURCE_TYPE_MAP[key]
    if key.startswith("1688."):
        return "1688_context"
    return "text_source"


def deterministic_model_name(product: dict[str, Any]) -> tuple[str, str]:
    """与 publish/payload.py 相同的型号默认规则：MOD-<md5(seed)[:8].upper()>。

    seed 优先级与 payload.build_ozon_product_item 保持一致：
    skus[0].skuCode → skus[0].offerId → product.id → "model"。
    """
    skus = product.get("skus") or []
    first_sku_code = ""
    if isinstance(skus, list) and skus and isinstance(skus[0], dict):
        first_sku_code = str(skus[0].get("skuCode") or skus[0].get("offerId") or "")
    seed = str(first_sku_code or product.get("id") or "model")
    digest = hashlib.md5(seed.encode("utf-8")).hexdigest()[:8].upper()
    return f"MOD-{digest}", seed


def _is_no_brand_value(value: Any) -> bool:
    text = str(value or "").strip().casefold()
    return not text or text in {"无品牌", "нет бренда", "none", "copy", "no brand"}


def _brand_evidence(product: dict[str, Any], unmapped: dict[str, list[str]]) -> list[str]:
    values: list[str] = []
    brand = str(product.get("brand") or "").strip()
    if brand:
        values.append(brand)
    for key, items in (unmapped or {}).items():
        if not _BRAND_TITLE_RE.match(key or ""):
            continue
        for item in items or []:
            text = str(item or "").strip()
            if text and text not in values:
                values.append(text)
    return values


def _country_evidence(unmapped: dict[str, list[str]]) -> list[tuple[str, bool]]:
    rows: list[tuple[str, bool]] = []
    for key, items in (unmapped or {}).items():
        if not _COUNTRY_TITLE_RE.search(key or ""):
            continue
        for item in items or []:
            text = str(item or "").strip()
            if not text:
                continue
            normalized = _norm_label(text)
            is_china = (
                normalized in {"китай", "china", "中国", "cn", "chn", "кнр", "prc"}
                or normalized.startswith("китай")
                or normalized.startswith("china")
                or normalized.startswith("中国")
            )
            rows.append((text, is_china))
    return rows


def _detect_platform_default_option(
    attr_id: int,
    option_id: int,
    *,
    type_id: int,
) -> dict[str, Any] | None:
    """平台发布基线常量的字典兜底（本地字典缺失/过旧时仍可校验）。"""
    if attr_id == 85 and option_id == 126745801:
        return {"value_id": 126745801, "value": "Нет бренда", "value_zh": "无品牌", "value_ru": "Нет бренда"}
    if attr_id == 4389 and option_id == 90296:
        return {"value_id": 90296, "value": "Китай", "value_zh": "中国", "value_ru": "Китай"}
    if attr_id == 8229 and option_id and option_id == type_id:
        return {"value_id": option_id, "value": "Тип", "value_zh": "类型", "value_ru": "Тип"}
    return None


def deterministic_default_candidate(
    product: dict[str, Any],
    attr: dict[str, Any],
    *,
    session: Session | None,
    options: list[dict[str, Any]],
    unmapped: dict[str, list[str]],
    desc_id: int,
    type_id: int,
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]] | None, str, list[dict[str, Any]], str, bool]:
    """P0-5 建议阶段确定性默认值。

    返回 (values, reason, evidence, source, should_fallback)。
    should_fallback=True 表示不适用默认值（如有真实品牌/相反国家证据），交回常规链路。
    """
    attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
    if attr_id == 85:
        evidence_values = _brand_evidence(product, unmapped)
        real_brand = [v for v in evidence_values if not _is_no_brand_value(v)]
        if real_brand:
            return None, "已有品牌证据，不默认无品牌", [], "rule", True
        no_brand = next((v for v in evidence_values if _is_no_brand_value(v)), "")
        if no_brand:
            quote = f"品牌证据「{no_brand}」→ 标准无品牌 126745801（Нет бренда）"
            source = "brand_evidence"
        else:
            quote = "默认无品牌：空品牌/无品牌证据 → 126745801（Нет бренда）"
            source = "default"
        try:
            validated = validate_attribute_values(
                session, attr,
                [{"dictionary_value_id": 126745801, "value": "Нет бренда"}],
                desc_id=desc_id, type_id=type_id, dict_cache=dict_cache,
            )
        except EnrichmentError as exc:
            return None, f"品牌默认值未通过校验：{exc.message}", [], "rule", False
        return (
            validated,
            "空品牌/无品牌证据：按发布基线默认无品牌（126745801）",
            [{"source": source, "quote": quote[:200]}],
            "rule",
            False,
        )
    if attr_id == 8229:
        if not type_id:
            return None, "缺少类目 typeId，无法默认类型属性", [], "rule", False
        quote = f"默认类型：类目 typeId={type_id} → 属性 8229=typeId"
        try:
            validated = validate_attribute_values(
                session, attr,
                [{"dictionary_value_id": type_id, "value": "Тип"}],
                desc_id=desc_id, type_id=type_id, dict_cache=dict_cache,
            )
        except EnrichmentError as exc:
            return None, f"类型默认值未通过校验：{exc.message}", [], "rule", False
        return (
            validated,
            "空类型属性：按类目 typeId 确定性预填（8229=typeId）",
            [{"source": "default", "quote": quote[:200]}],
            "rule",
            False,
        )
    if attr_id == 4389:
        countries = _country_evidence(unmapped)
        contrary = [text for text, is_china in countries if not is_china]
        if contrary:
            return None, f"存在相反原产国证据（{contrary[0]}），不默认中国，需人工核对", [], "rule", False
        china_evidence = next((text for text, is_china in countries if is_china), "")
        quote = (
            f"原产国证据「{china_evidence}」→ 90296（Китай）"
            if china_evidence
            else "默认原产国：为空且无相反证据 → 90296（Китай）"
        )
        try:
            validated = validate_attribute_values(
                session, attr,
                [{"dictionary_value_id": 90296, "value": "Китай"}],
                desc_id=desc_id, type_id=type_id, dict_cache=dict_cache,
            )
        except EnrichmentError as exc:
            return None, f"原产国默认值未通过校验：{exc.message}", [], "rule", False
        return (
            validated,
            "原产国为空且无相反证据：按发布基线默认中国（90296）",
            [{"source": "characteristics" if china_evidence else "default", "quote": quote[:200]}],
            "rule",
            False,
        )
    if attr_id == 9048:
        model, seed = deterministic_model_name(product)
        try:
            value = _validate_non_dict_value(attr, model)
        except EnrichmentError as exc:
            return None, f"型号默认值未通过校验：{exc.message}", [], "rule", False
        return (
            [{"value": value}],
            "空型号：按与发布 payload 相同的确定性规则生成 MOD-<md5前8位>（无随机）",
            [{"source": "default", "quote": f"确定性型号：MOD seed={seed or 'model'} → {model}"[:200]}],
            "rule",
            False,
        )
    return None, "", [], "rule", True


def _protected_evidence_candidate(
    product: dict[str, Any],
    attr: dict[str, Any],
    *,
    characteristics: list[tuple[str, str]],
    desc_text: str,
    unmapped: dict[str, list[str]],
    session: Session | None,
    options: list[dict[str, Any]],
    desc_id: int,
    type_id: int,
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]] | None, str, list[dict[str, Any]], str, bool]:
    """受保护白名单字段（4384/4383/8513/4497/10400）的证据化确定性补填。

    返回 (values, reason, evidence, source, has_evidence)。
    """
    attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
    dict_id = content_score.positive_int(attr.get("dictionary_id"))
    if attr_id == 4384:
        evidence = _set_contents_evidence(characteristics)
        if not evidence:
            return None, "缺少配套/套装内容证据，保留为空（不编造）", [], "rule", False
        text = evidence["text"]
        if dict_id > 0:
            if not options:
                return None, "本地字典缺失，无法校验字典值", [evidence], "dictionary", True
            matched, _ = _match_plan_labels_to_options([text], options)
            if not matched:
                return None, "配套证据未命中本地字典选项，需人工确认", [evidence], "dictionary", True
            try:
                validated = validate_attribute_values(
                    session, attr, matched, desc_id=desc_id, type_id=type_id, dict_cache=dict_cache
                )
            except EnrichmentError as exc:
                return None, exc.message, [evidence], "dictionary", True
            return validated, "从 1688 套装内容/配套证据匹配本地字典", [evidence], "dictionary", True
        try:
            value = _validate_non_dict_value(attr, text)
        except EnrichmentError as exc:
            return None, exc.message, [evidence], "source", True
        return (
            [{"value": value}],
            "从 1688 套装内容/配套证据提取（带原文引用）",
            [evidence],
            "source",
            True,
        )
    if attr_id in {4383, 4497}:
        packaging = attr_id == 4497
        rows, conflicts = (
            _packaging_weight_evidence(product, characteristics)
            if packaging else _weight_evidence(product, characteristics)
        )
        label = "包装重量" if packaging else "商品重量"
        if conflicts:
            return None, f"{label}证据存在多个不同数值（{', '.join(conflicts[:3])} g），需人工核对", [], "rule", True
        if not rows:
            reason = (
                "缺少包装重量/毛重证据，不用商品净重推断，保留为空"
                if packaging
                else "缺少商品重量证据（重量/g/кг），保留为空（不编造）"
            )
            return None, reason, [], "rule", False
        row = rows[0]
        if dict_id > 0:
            return None, f"{label}为字典属性，当前仅支持数值文本校验", [row], "rule", True
        try:
            value = _validate_non_dict_value(attr, _format_grams(row["grams"]))
        except EnrichmentError as exc:
            return None, exc.message, [row], "rule", True
        reason = (
            f"从包装重量证据换算为 {_format_grams(row['grams'])} g"
            if packaging
            else f"从商品重量证据换算为 {_format_grams(row['grams'])} g（kg→g 自动换算）"
        )
        return [{"value": value}], reason, [row], "source" if not packaging else "rule", True
    if attr_id == 8513:
        row, conflicts = _pack_qty_evidence(product, characteristics)
        if conflicts:
            return None, f"每包数量证据存在冲突（{', '.join(conflicts[:3])}），需人工核对", [], "rule", True
        if not row:
            return None, "缺少每包数量/包装规格证据，保留为空（不编造）", [], "rule", False
        if dict_id > 0:
            matched, _ = _match_plan_labels_to_options([str(row["qty"])], options) if options else ([], [])
            if not matched:
                return None, "每包数量证据未能匹配本地字典选项，需人工确认", [row], "dictionary", True
            try:
                validated = validate_attribute_values(
                    session, attr, matched, desc_id=desc_id, type_id=type_id, dict_cache=dict_cache
                )
            except EnrichmentError as exc:
                return None, exc.message, [row], "dictionary", True
            return validated, "从包装规格证据匹配每包数量字典值", [row], "dictionary", True
        try:
            value = _validate_non_dict_value(attr, str(row["qty"]))
        except EnrichmentError as exc:
            return None, exc.message, [row], "rule", True
        return [{"value": value}], "从 1688 包装规格/每包件数证据提取", [row], "rule", True
    if attr_id == 10400:
        evidence = _warranty_evidence(product, characteristics)
        if not evidence:
            return None, "缺少明确商家/供应商质保证据或卖家模板，保留为空（禁止 AI 猜测）", [], "rule", False
        if dict_id > 0:
            if evidence.get("optionId"):
                raw_candidate = [{"dictionary_value_id": evidence["optionId"]}]
            else:
                if not options:
                    return None, "本地字典缺失，无法校验质保字典值", [], "dictionary", True
                matched, _ = _match_plan_labels_to_options([evidence.get("text") or ""], options)
                if len(matched) != 1:
                    return None, "质保证据未唯一匹配本地字典选项，需人工确认", [], "dictionary", True
                raw_candidate = matched
            try:
                validated = validate_attribute_values(
                    session, attr, raw_candidate, desc_id=desc_id, type_id=type_id, dict_cache=dict_cache
                )
            except EnrichmentError as exc:
                return None, exc.message, [], "dictionary", True
            return (
                validated,
                "按明确商家/供应商质保证据/模板填写（非 AI 猜测）",
                [{"source": evidence["source"], "sourceType": evidence["sourceType"], "quote": evidence["quote"]}],
                "rule",
                True,
            )
        return None, "质保属性为字典字段，需可校验的字典值", [], "rule", True
    return None, "受保护字段，需人工核对", [], "rule", False


def _attr_has_evidence_context(
    attr: dict[str, Any],
    *,
    characteristics: list[tuple[str, str]],
    product: dict[str, Any],
    combined_text: str,
) -> bool:
    """受保护白名单字段是否有可供 AI 引用的证据上下文。"""
    attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
    # 注意：不能用 _norm_label（会剥离中文），这里需要同时保留中俄英关键词。
    text = str(combined_text or "").casefold().replace("ё", "е")
    if attr_id == 4384:
        if _set_contents_evidence(characteristics):
            return True
        return any(word in text for word in ("комплект", "набор", "配件", "套装", "清单", "содержим", "包清单"))
    if attr_id == 4383:
        rows, _ = _weight_evidence(product, characteristics)
        if rows:
            return True
        return any(word in text for word in ("вес", "масса", "weight", "重量"))
    if attr_id == 4497:
        rows, _ = _packaging_weight_evidence(product, characteristics)
        if rows:
            return True
        return any(word in text for word in ("упаков", "брутто", "gross", "毛重", "含包装", "包装重量", "packaging"))
    if attr_id == 8513:
        row, _ = _pack_qty_evidence(product, characteristics)
        if row:
            return True
        return any(word in text for word in ("упаков", "per pack", "每包", "包装数量", "pcs", "件数"))
    return False


# 属性语义相关性守卫（P1-3）：轻量 attr-ID/关键词规则，防「引用存在但语义错配」。
_SEMANTIC_GUARD_RULES: dict[int, dict[str, Any]] = {
    12748: {
        "label": "电池片数量",
        "require_any": ("аккумулятор", "акб", "батаре", "battery", "电池", "电芯", "литий", "li-ion", "18650"),
        "reason": "属性为电池片/电芯数量，但引用中没有电池/电芯语境（如冰格「4 ячейки」不等于电池片数）",
    },
    4383: {
        "label": "商品重量",
        "require_any": ("вес", "масса", "weight", "重量", "克", " кг", "g ", " г"),
        "reason": "属性为商品重量，但引用中没有重量/质量或单位语境",
    },
    4497: {
        "label": "含包装重量",
        "require_any": ("упаков", "брутто", "gross", "package", "packaging", "毛重", "含包装", "包装重量"),
        "reason": "属性为含包装重量，但引用中没有包装/毛重语境",
    },
    10400: {
        "label": "保修",
        "require_any": ("гарант", "warranty", "guarantee", "质保", "保修"),
        "reason": "属性为保修/质保，但引用中没有质保语境",
    },
    4384: {
        "label": "配套",
        "require_any": ("комплект", "набор", "配件", "套装", "清单", "содержим", "includes", "set "),
        "reason": "属性为配套清单，但引用中没有套装/配件/清单语境",
    },
    8513: {
        "label": "每包数量",
        "require_any": ("упаков", "per pack", "每包", "包装", "шт", "pcs", "pieces", "件", "个"),
        "reason": "属性为每包数量，但引用中没有包装/件数语境",
    },
}


def semantic_relevance_check(
    attr: dict[str, Any],
    *,
    quote: str,
    observed_values: list[str] | None = None,
) -> tuple[bool, str]:
    """轻量语义相关性守卫：仅对高风险属性拒绝明显语义错配，避免大规模误杀。

    局限：这是属性 ID/名称 + 关键词族的规则守卫，不是通用 NLU；未列出的属性仍依赖
    严格引用子串 + 字典/类型校验。规则表可后续按真实误填样本扩展。
    """
    attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
    names = " ".join(
        str(attr.get(key) or "")
        for key in ("name", "name_ru", "name_zh")
    ).casefold().replace("ё", "е")
    context = " ".join([str(quote or "")] + [str(v or "") for v in (observed_values or [])])
    context_low = context.casefold().replace("ё", "е")
    rule = _SEMANTIC_GUARD_RULES.get(attr_id)
    # 名称兜底：跨类目同名/相似属性（电池片数）即使 ID 不在表内也拦截
    if rule is None and ("аккумулятор" in names or "电池" in names) and ("ячейк" in names or "片数" in names or "数量" in names or "количество" in names):
        rule = _SEMANTIC_GUARD_RULES[12748]
    if rule is None:
        return True, ""
    keywords = [str(k).casefold().replace("ё", "е") for k in rule["require_any"]]
    if any(keyword in context_low for keyword in keywords):
        return True, ""
    # 带「ячейк/格子」但没有电池语境时，给出更具体原因
    return False, str(rule.get("reason") or "属性语义与引用内容不相关")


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
    evidence_context: dict[str, Any] | None = None,
    visual: dict[str, Any] | None = None,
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
        policy = _CatalogVisualPolicy()
        observations = [fact for fact in (visual or {}).get("facts") or []
                        if isinstance(fact, dict) and policy.supports(attr, fact)]
        if observations:
            entry["visual_observations"] = [
                {"fact_id": fact["id"], "kind": fact["kind"], "value": fact["value"],
                 "image_index": fact["imageIndex"], "evidence": fact["evidence"],
                 "confidence": fact["confidence"], "scope": fact["scope"]}
                for fact in observations[:4]
            ]
        pending.append(entry)
    if pending:
        outputs["attributes"] = True
    request: dict[str, Any] = {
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
    from ...capabilities.product_attribute_ai import source_links

    request["source_links"] = source_links(
        product.get("originalUrl"), product.get("sourceLink"), product.get("sourceLinks"),
    )
    if evidence_context:
        # 1688 证据上下文：仅结构化证据与计数，已剔除价格/凭证/URL。
        request["evidence_context"] = evidence_context
    if visual:
        request["visual_analysis"] = {"status": visual.get("status"),
                                       "facts": visual.get("facts") or [],
                                       "unknown": visual.get("unknown") or []}
    return request


def _ai_pending_attributes(
    scored_attrs: list[dict[str, Any]],
    *,
    session: Session | None,
    desc_id: int,
    type_id: int,
    dict_cache: dict[tuple[int, int, int], list[dict[str, Any]]],
    corpus: str,
    limit: int | None = None,
    notes: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """整理可送 AI 的属性（不再按 8 个硬截断；limit 仅作为显式总预算上限）。"""
    pending: list[dict[str, Any]] = []
    corpus_norm = _norm_label(corpus)
    for attr in scored_attrs:
        attr_id = content_score.normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
        policy = attribute_protected_policy(attr)
        if policy:
            # 仅证据白名单字段允许进入 AI 校验；10400/22232/8292/其他受保护字段不送 AI
            if policy.get("mode") not in {"evidence_allow", "evidence_optional"}:
                continue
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
                if notes is not None:
                    notes.append({
                        "scope": f"attribute:{attr_id}",
                        "reason": f"「{content_score.attribute_display_name(attr)}」本地字典缺失，未送 AI",
                    })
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
                    if notes is not None:
                        notes.append({
                            "scope": f"attribute:{attr_id}",
                            "reason": (
                                f"「{content_score.attribute_display_name(attr)}」字典选项超过 40 项"
                                "且与商品语料无匹配，未送 AI"
                            ),
                        })
                    continue
                option_rows = filtered
            prepared["_ai_options"] = option_rows
        pending.append(prepared)
        if limit is not None and len(pending) >= limit:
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
    visual: dict[str, Any] | None = None,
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
        source_type = evidence_source_type(source_key)
        if source_key == "visual" and raw_entry.get("vision_fact_id"):
            fact = next((row for row in (visual or {}).get("facts") or []
                         if row.get("id") == raw_entry.get("vision_fact_id") and row.get("usableForAttributes")), None)
            if not fact or raw_entry.get("image_index") != fact.get("imageIndex") or not quote:
                notes.append({"scope": f"attribute:{attr_id}", "reason": "视觉候选未链接到本次可信图像事实，已忽略"})
                continue
            try:
                dict_id = content_score.positive_int(attr.get("dictionary_id"))
                if dict_id:
                    ids = raw_entry.get("option_ids")
                    if not isinstance(ids, list) or not ids:
                        raise EnrichmentError("视觉字典候选为空", code="dictionary_missing")
                    validated = validate_attribute_values(
                        session, attr, [{"dictionary_value_id": value} for value in ids],
                        desc_id=desc_id, type_id=type_id, dict_cache=dict_cache,
                    )
                else:
                    value = raw_entry.get("value")
                    if not isinstance(value, str) or not value.strip():
                        raise EnrichmentError("视觉候选为空", code="value_missing")
                    validated = validate_attribute_values(
                        session, attr, [{"value": value}], desc_id=desc_id, type_id=type_id,
                        dict_cache=dict_cache,
                    )
            except EnrichmentError as exc:
                notes.append({"scope": f"attribute:{attr_id}", "reason": f"视觉属性未通过类目校验：{exc.message}"})
                continue
            display = ", ".join(str(value.get("value") or "") for value in validated)
            suggestion = _suggestion(
                key=f"attribute:{attr_id}", field="attribute", label=content_score.attribute_display_name(attr),
                before="", after=display, value=validated, source="ai",
                reason="共用 AI 将同一商品图像事实匹配到 Ozon 类目属性，待人工核对",
                evidence=[{"source": "image", "quote": quote[:240], "imageIndex": fact["imageIndex"],
                           "confidence": min(float(raw_entry["confidence"]), float(fact["confidence"])),
                           "factId": fact["id"]}], safe=False,
            )
            suggestion["attributeId"] = attr_id
            suggestion["evidenceSource"] = {
                "key": f"image:{fact['imageIndex']}", "type": "visual", "confidence": fact["confidence"],
                "imageIndex": fact["imageIndex"], "factId": fact["id"],
            }
            suggestions.append(suggestion)
            continue
        if source_key.startswith("image") or source_key in {"inference", "product_info", ""}:
            notes.append({
                "scope": f"attribute:{attr_id}",
                "reason": "AI 使用了图片/推断/空来源，仅接受原文或 1688 证据来源，已忽略",
            })
            continue
        if not source_type or source_key not in sources or not quote:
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
        observed_texts: list[str] = []
        if isinstance(observed, list):
            observed_texts = [str(v).strip() for v in observed if str(v).strip()]
            if observed_texts and not any(
                _norm_quote(v) in quote_norm
                or _norm_quote(quote) in _norm_quote(v)
                or _norm_label(v) in _norm_label(quote)
                for v in observed_texts
            ):
                notes.append({
                    "scope": f"attribute:{attr_id}",
                    "reason": "AI observed_values 未出现在引用原文中，已忽略",
                })
                continue
        semantic_ok, semantic_reason = semantic_relevance_check(
            attr, quote=quote, observed_values=observed_texts
        )
        if not semantic_ok:
            notes.append({
                "scope": f"attribute:{attr_id}",
                "reason": f"AI 属性语义不相关，已忽略：{semantic_reason}",
            })
            continue
        dict_id = content_score.positive_int(attr.get("dictionary_id"))
        evidence = [{
            "source": "ai",
            "sourceKey": source_key,
            "sourceType": source_type,
            "quote": f"{source_key}: {quote}"[:240],
        }]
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
                # 字典选项的文字必须能在 AI 引用的原文/observed_values 中找到依据；
                # 1688 中文证据可用 observed_values（已校验出现在 quote 中）+ 合法字典 ID 通过。
                quote_labels = _norm_label(quote)
                observed_labels = " ".join(_norm_label(v) for v in observed_texts)
                missing_evidence = [
                    v.get("value") for v in validated
                    if _norm_label(v.get("value")) not in quote_labels
                    and _norm_label(v.get("value")) not in observed_labels
                ]
                if missing_evidence:
                    translated_1688 = bool(
                        source_type.startswith("1688_")
                        and observed_texts
                        and all(_norm_quote(v) in quote_norm for v in observed_texts)
                    )
                    if not translated_1688:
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
            reason=(
                f"AI 从 {source_key}（{source_type}）提取，已通过字典/类型、引用与语义相关性校验"
            ),
            evidence=evidence,
            safe=False,
        )
        suggestion["attributeId"] = attr_id
        suggestion["evidenceSource"] = {"key": source_key, "type": source_type}
        suggestions.append(suggestion)
    return suggestions


class _CatalogVisualPolicy:
    """Visual evidence is mapped only to an explicitly matching visible attribute."""

    _LABELS = {
        "color": ("цвет", "color", "颜色", "色彩", "颜色名称"),
        "pattern": ("рисунок", "узор", "pattern", "图案", "花纹"),
        "style": ("стиль", "style", "款式"),
        "parts": ("комплект", "состав", "част", "component", "part", "包含", "组成", "部件"),
    }

    def field_kind(self, field: dict[str, Any]) -> str | None:
        attr_id = content_score.normalize_attribute_id(field.get("id") or field.get("attribute_id"))
        label = " ".join(_norm_label(value) for value in (
            field.get("name"), field.get("name_zh"), field.get("name_ru"),
        ) if isinstance(value, str) and value.strip())
        return next((kind for kind, words in self._LABELS.items()
                     if (attr_id in {10096, 10097} and kind == "color")
                     or any(token in label for word in words if (token := _norm_label(word)))), None)

    def supports(self, field: dict[str, Any], fact: dict[str, Any]) -> bool:
        return (self.field_kind(field) == fact.get("kind") and fact.get("scope") == "product"
                and fact.get("usableForAttributes") is True
                and type(fact.get("confidence")) in (int, float) and fact["confidence"] >= 0.85)

    def visual_value(self, field: dict[str, Any], fact: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any] | None:
        attr_id = content_score.normalize_attribute_id(field.get("id"))
        if not attr_id or attr_id == 85 or field.get("kind") == "url" or not fact:
            return None
        if not self.supports(field, fact):
            return None
        result = {"source": "visual", "fact_id": fact["id"], "image_index": fact["imageIndex"],
                  "quote": fact["value"] + " · " + fact["evidence"],
                  "confidence": min(float(fact["confidence"]), float(proposal.get("confidence", 0.85))),
                  "reason": "图像可见线索与该类目属性名称对应，待人工核对。"}
        if field.get("kind") == "dictionary":
            options = {row.get("id"): row for row in field.get("official_options") or []
                       if isinstance(row, dict) and type(row.get("id")) is int}
            raw_ids = proposal.get("option_ids")
            if (not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= (20 if field.get("multiple") else 1)
                    or any(type(option_id) is not int or option_id not in options for option_id in raw_ids)
                    or len(set(raw_ids)) != len(raw_ids)):
                return None
            result["option_ids"] = raw_ids
        elif field.get("kind") == "string":
            result["value"] = fact["value"]
        else:
            return None
        return result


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
    evidence_context: dict[str, Any] | None = None,
    visual: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """调用既有 AI 通道（按批），返回 {title?, description?, attributes, 统计}。

    - 标题/描述放在第一批，与最多 AI_ATTRIBUTE_BATCH_SIZE 个属性一起请求；
    - 其余属性按批继续请求，总预算 AI_MAX_ATTRIBUTE_CANDIDATES（4 批 × 8 项）；
    - 超过预算或失败/未返回的属性写入明确 note，绝不静默丢弃。
    """
    result: dict[str, Any] = {
        "title": None,
        "description": None,
        "attributes": [],
        "batchCount": 0,
        "pendingCount": len(pending),
        "skippedByBudget": 0,
    }
    want_title = need_title or rewrite_title
    want_desc = need_description or rewrite_description
    if not allow_ai or not (want_title or want_desc or pending):
        return result

    budgeted = list(pending[:AI_MAX_ATTRIBUTE_CANDIDATES])
    overflow = list(pending[AI_MAX_ATTRIBUTE_CANDIDATES:])
    for attr in overflow:
        attr_id = content_score.normalize_attribute_id(attr.get("id"))
        notes.append({
            "scope": f"attribute:{attr_id}",
            "reason": (
                f"超出单商品 AI 预算（最多 {AI_MAX_ATTRIBUTE_BATCHES} 批 × "
                f"{AI_ATTRIBUTE_BATCH_SIZE} 项 = {AI_MAX_ATTRIBUTE_CANDIDATES} 项），"
                "未送 AI，请人工核对或减少同商品缺口后重试"
            ),
        })
    result["skippedByBudget"] = len(overflow)

    batches: list[list[dict[str, Any]]] = []
    if budgeted:
        for index in range(0, len(budgeted), AI_ATTRIBUTE_BATCH_SIZE):
            batches.append(budgeted[index:index + AI_ATTRIBUTE_BATCH_SIZE])
    else:
        batches = [[]]  # 只生成标题/描述

    source_basis = [
        {"source": key, "quote": str(value)[:120]}
        for key, value in sources.items()
        if str(value or "").strip()
    ]
    total_batches = len(batches)
    for batch_index, batch in enumerate(batches):
        first = batch_index == 0
        batch_need_title = want_title and first
        batch_need_desc = want_desc and first
        batch_rewrite_title = rewrite_title and first
        batch_rewrite_desc = rewrite_description and first
        request = _build_ai_request(
            product,
            schema_attrs=schema_attrs,
            pending_attributes=batch,
            need_title=batch_need_title,
            need_description=batch_need_desc,
            rewrite_title=batch_rewrite_title,
            rewrite_description=batch_rewrite_desc,
            sources=sources,
            desc_id=desc_id,
            type_id=type_id,
            evidence_context=evidence_context,
            visual=visual,
        )
        result["batchCount"] += 1

        def _mark_batch_unprocessed(reason: str, *, indexes_from: int = batch_index) -> None:
            remaining_attrs: list[dict[str, Any]] = []
            for idx in range(indexes_from, total_batches):
                remaining_attrs.extend(batches[idx])
            for attr in remaining_attrs:
                attr_id = content_score.normalize_attribute_id(attr.get("id"))
                notes.append({"scope": f"attribute:{attr_id}", "reason": reason})

        try:
            from ...capabilities import product_attribute_ai

            reply = product_attribute_ai.generate(
                request, visual, _CatalogVisualPolicy(), call=ai_service.generate, parse=product_context.parse,
                params={"language": "ru", "purpose": "text", "max_tokens": 1200},
            )
        except Exception as exc:  # noqa: BLE001 - AI 不可用不阻断确定性补全
            notes.append({
                "scope": "ai",
                "reason": f"AI 调用未成功（第 {batch_index + 1}/{total_batches} 批），已跳过剩余 AI 请求：{str(exc)[:160]}",
            })
            _mark_batch_unprocessed(f"AI 调用失败，未处理：{str(exc)[:120]}")
            break
        try:
            if not isinstance(reply, dict):
                raise ValueError("AI 返回无效 JSON")
        except ValueError as exc:
            notes.append({"scope": "ai", "reason": f"AI 返回无效 JSON（第 {batch_index + 1} 批），已忽略：{exc}"})
            _mark_batch_unprocessed("AI 返回无效 JSON，未处理")
            continue
        if reply.get("status") == "no_evidence":
            notes.append({"scope": "ai", "reason": f"AI 判定资料不足（{reply.get('reason') or 'no_evidence'}），未生成内容"})

        if first:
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

        before_note_count = len(notes)
        before_suggestion_count = len(result["attributes"])
        batch_suggestions = _verify_ai_attributes(
            reply,
            pending_attributes=batch,
            sources=sources,
            session=session,
            desc_id=desc_id,
            type_id=type_id,
            dict_cache=dict_cache,
            notes=notes,
            visual=visual,
        )
        result["attributes"].extend(batch_suggestions)
        covered_ids = {
            content_score.normalize_attribute_id(s.get("attributeId") or str(s.get("key", "")).split(":", 1)[-1])
            for s in result["attributes"][before_suggestion_count:]
        }
        noted_scopes = {str(n.get("scope") or "") for n in notes[before_note_count:]}
        for attr in batch:
            attr_id = content_score.normalize_attribute_id(attr.get("id"))
            if attr_id in covered_ids:
                continue
            if f"attribute:{attr_id}" in noted_scopes:
                continue
            notes.append({
                "scope": f"attribute:{attr_id}",
                "reason": "AI 未返回该属性建议（no_evidence/未提及），未生成建议",
            })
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
    from ...capabilities import product_attribute_ai, product_vision

    image_urls = content_score.image_urls(product)
    variant_urls = []
    variant_rows = product.get("skuList") or product.get("sku_list") or product.get("skus") or product.get("variants") or []
    for variant in variant_rows[:30] if isinstance(variant_rows, list) else []:
        if isinstance(variant, dict):
            variant_urls.extend(variant.get("images") or [variant.get("image")])
    visual_candidates = product_vision.select_images(
        primary=image_urls[:1], gallery=image_urls[1:], details=product.get("detailImages"), variants=variant_urls,
    ) if optimize_attributes and allow_ai else []
    visual_report = product_vision.analyze(
        visual_candidates, title=str(product.get("title") or ""),
        category=str(product.get("categoryName") or product.get("categoryPath") or product.get("category") or ""),
        multiple_variants=bool(product.get("variants") or product.get("skus") or product.get("skuList")),
    ) if optimize_attributes and allow_ai else {"status": "not_requested", "facts": [], "images": [], "unknown": []}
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
    optional_attrs = content_score.optional_schema_attributes(schema_attrs)
    normalized_schema_attrs = content_score._normalized_schema_attributes(schema_attrs)
    schema_map = _schema_by_id(normalized_schema_attrs)
    scored_map = _schema_by_id(scored_attrs)
    optional_map = _schema_by_id(optional_attrs)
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
    # P1-1：1688 证据上下文（特征键值/中文、SKU 规格、重量/包装、媒体计数；无价格/凭证/URL）
    evidence_context, evidence_sources = _collect_1688_evidence(product)
    if evidence_context.get("source") != "1688":
        # 无 1688 数据时优雅降级：不向 AI 发送空 1688 上下文
        evidence_context = None
    for source_key, source_value in evidence_sources.items():
        if source_value and source_key not in ai_sources:
            ai_sources[source_key] = source_value
    # 统一清理所有送 AI 的 source 文本：禁止泄露价格/成本/币种/Cookie/凭证/内部 URL。
    ai_sources = {
        key: cleaned
        for key, value in ai_sources.items()
        if (cleaned := _scrub_source_block(value))
    }
    characteristics_rows = _iter_characteristic_rows(product)

    before_card = content_score.score_product(
        product, session=session, schema_cache=schema_cache, include_status=False
    )
    before_score = before_card["score"]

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

    # ---------------- 属性（确定性 / 受保护策略 / 候选分流） ----------------
    pending_ai_attrs: list[dict[str, Any]] = []
    optional_attribute_rows: list[dict[str, Any]] = []
    scoring_missing_ids: list[int] = []
    official_used = bool(before_card.get("officialGroupsUsed"))
    if not optimize_attributes:
        notes.append({"scope": "attributes", "reason": "评分缺口优化未选择属性模块，跳过属性建议"})
    elif schema_status != "ready" or not schema_map:
        notes.append({
            "scope": "attributes",
            "reason": f"{schema_note}，跳过属性补全；请先同步/完善本地类目属性定义",
        })
    else:
        filled_ids = {
            aid for aid, attr in schema_map.items()
            if content_score.is_attribute_filled(attr, present.get(aid))
        }
        duplicate_count = 0
        # 0) 已填单值属性重复清理（保持既有行为）
        for attr_id, attr in schema_map.items():
            if attr_id not in filled_ids:
                continue
            existing_values = present.get(attr_id) or []
            rows_for_attr = content_score.product_attribute_rows(product).get(attr_id) or []
            multiple = attribute_is_multiple(attr)
            if filled_ids and attr_id in filled_ids and not multiple:
                canonical_existing = _canonical_values(existing_values, dictionary=content_score.positive_int(attr.get("dictionary_id")) > 0)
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

        # 1) 候选优先级：官方 improve / 校准计分缺失 > 必填未填 > 发布默认 > 可选证据字段
        if official_used:
            official_improve_rows = (before_card.get("attributes") or {}).get("officialImproveAttributes") or []
            for row in official_improve_rows:
                oid = content_score.positive_int(row.get("id") if isinstance(row, dict) else row)
                if not oid:
                    continue
                if oid not in schema_map:
                    notes.append({
                        "scope": f"attribute:{oid}",
                        "reason": "官方 improve_attributes 提示该属性，但本地类目 schema 缺少定义，未处理",
                    })
                    continue
                if (
                    oid not in filled_ids
                    and oid not in scoring_missing_ids
                    and oid not in getattr(content_score, "CALIBRATED_BASELINE_ATTRIBUTE_IDS", frozenset())
                    and not content_score.calibrated_non_scoring({"id": oid})
                    and oid not in getattr(content_score, "_EXCLUDED_ATTRIBUTE_IDS", frozenset())
                ):
                    scoring_missing_ids.append(oid)
        else:
            baseline_ids = getattr(content_score, "CALIBRATED_BASELINE_ATTRIBUTE_IDS", frozenset())
            for attr_id in scored_map:
                if attr_id not in filled_ids and attr_id not in baseline_ids:
                    scoring_missing_ids.append(attr_id)
            # 稳定优先级：按属性 ID 升序，避免类目 schema 返回顺序/长尾自定义属性挤占首批 AI 预算
            scoring_missing_ids.sort()

        required_missing_ids = [
            aid for aid, attr in schema_map.items()
            if (attr.get("is_required") or attr.get("required"))
            and aid not in filled_ids
            and aid not in scoring_missing_ids
        ]
        default_missing_ids = [
            aid for aid in _DETERMINISTIC_DEFAULT_IDS
            if aid in schema_map and aid not in filled_ids
        ]
        candidate_ids: list[int] = []
        for aid in [*scoring_missing_ids, *required_missing_ids, *default_missing_ids, 4497]:
            if aid in schema_map and aid not in filled_ids and aid not in candidate_ids:
                candidate_ids.append(aid)

        # 2) 可选/信息完善属性（非计分长尾 + 官方未提示的剩余校准属性）
        optional_seen: set[int] = set()
        for attr in optional_attrs:
            aid = content_score.normalize_attribute_id(attr.get("id"))
            if not aid or aid in filled_ids or aid in optional_seen:
                continue
            optional_seen.add(aid)
            reason_meta = content_score.calibrated_non_scoring(attr) or {}
            opt_policy = attribute_protected_policy(attr)
            opt_name = content_score.attribute_display_name(attr)
            opt_reason = reason_meta.get("reason") or "非计分属性，仅作信息完善"
            if opt_policy and opt_policy.get("reason"):
                opt_reason = str(opt_policy["reason"])
            optional_attribute_rows.append({
                "id": aid,
                "name": opt_name,
                "required": bool(attr.get("is_required") or attr.get("required")),
                "group": reason_meta.get("group") or "optional",
                "reason": opt_reason,
            })
            if opt_policy and opt_policy.get("mode") in {"never_ai", "no_random_default"}:
                notes.append({
                    "scope": f"attribute:{aid}",
                    "reason": f"「{opt_name}」{opt_policy.get('reason')}",
                })
        if official_used:
            for attr_id in scored_map:
                if attr_id in filled_ids or attr_id in scoring_missing_ids or attr_id in optional_seen:
                    continue
                optional_seen.add(attr_id)
                optional_attribute_rows.append({
                    "id": attr_id,
                    "name": content_score.attribute_display_name(schema_map[attr_id]),
                    "required": bool(schema_map[attr_id].get("is_required") or schema_map[attr_id].get("required")),
                    "group": "info_completeness",
                    "reason": "官方评分未提示为缺口（已达标或不在本轮官方缺口），归为可选信息完善，不送 AI 计分补填",
                })

        evidence_text_all = " ".join(ai_sources.values())
        for attr_id in candidate_ids:
            attr = schema_map[attr_id]
            existing_values = present.get(attr_id) or []
            if content_score.is_attribute_filled(attr, existing_values):
                continue
            dict_id = content_score.positive_int(attr.get("dictionary_id"))
            options = _load_dict_options(session, dict_id, desc_id, type_id, dict_cache) if dict_id > 0 else []
            policy = attribute_protected_policy(attr)
            name = content_score.attribute_display_name(attr)

            # 2.1) P0-5 发布基线确定性默认（85/8229/4389/9048）
            if attr_id in _DETERMINISTIC_DEFAULT_IDS:
                values, reason, evidence, source_kind, should_fallback = deterministic_default_candidate(
                    product,
                    attr,
                    session=session,
                    options=options,
                    unmapped=unmapped,
                    desc_id=desc_id,
                    type_id=type_id,
                    dict_cache=dict_cache,
                )
                if values:
                    suggestion = _suggestion(
                        key=f"attribute:{attr_id}",
                        field="attribute",
                        label=name,
                        before="",
                        after=", ".join(str(v.get("value") or "") for v in values),
                        value=values,
                        source=source_kind,
                        reason=reason,
                        evidence=evidence,
                        safe=True,
                    )
                    suggestion["attributeId"] = attr_id
                    suggestion["default"] = True
                    suggestions.append(suggestion)
                    continue
                if not should_fallback:
                    notes.append({
                        "scope": f"attribute:{attr_id}",
                        "reason": f"「{name}」{reason}",
                    })
                    continue
                # fallback=True（如已有真实品牌证据）：交回常规确定性/字典校验链路
            elif policy and policy.get("mode") in {"evidence_allow", "evidence_optional"}:
                values, reason, evidence, source_kind, has_evidence = _protected_evidence_candidate(
                    product,
                    attr,
                    characteristics=characteristics_rows,
                    desc_text=desc_plain,
                    unmapped=unmapped,
                    session=session,
                    options=options,
                    desc_id=desc_id,
                    type_id=type_id,
                    dict_cache=dict_cache,
                )
                if values:
                    suggestion = _suggestion(
                        key=f"attribute:{attr_id}",
                        field="attribute",
                        label=name,
                        before="",
                        after=", ".join(str(v.get("value") or "") for v in values),
                        value=values,
                        source=source_kind,
                        reason=reason,
                        evidence=evidence,
                        safe=True,
                    )
                    suggestion["attributeId"] = attr_id
                    if attr_id == 4497 or attr_id in optional_map:
                        suggestion["optional"] = True
                    suggestions.append(suggestion)
                    continue
                notes.append({
                    "scope": f"attribute:{attr_id}",
                    "reason": f"「{name}」{reason}",
                })
                if _attr_has_evidence_context(
                    attr,
                    characteristics=characteristics_rows,
                    product=product,
                    combined_text=evidence_text_all,
                ):
                    pending_ai_attrs.append({**attr, "_optional": attr_id == 4497 or attr_id in optional_map})
                continue
            elif policy and policy.get("mode") == "manual_condition":
                # 10400 保修：仅明确商家/供应商质保政策或模板可填；无证据留空且不送 AI
                values, reason, evidence, source_kind, _has_evidence = _protected_evidence_candidate(
                    product,
                    attr,
                    characteristics=characteristics_rows,
                    desc_text=desc_plain,
                    unmapped=unmapped,
                    session=session,
                    options=options,
                    desc_id=desc_id,
                    type_id=type_id,
                    dict_cache=dict_cache,
                )
                if values:
                    suggestion = _suggestion(
                        key=f"attribute:{attr_id}",
                        field="attribute",
                        label=name,
                        before="",
                        after=", ".join(str(v.get("value") or "") for v in values),
                        value=values,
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
                        "reason": f"「{name}」{reason}",
                    })
                continue
            elif policy and policy.get("mode") in {"never_ai", "no_random_default"}:
                notes.append({
                    "scope": f"attribute:{attr_id}",
                    "reason": f"「{name}」{policy.get('reason')}",
                })
                continue
            elif policy:
                keyword = policy.get("keyword") or policy.get("label") or "受保护"
                notes.append({
                    "scope": f"attribute:{attr_id}",
                    "reason": f"「{name}」属于受保护字段（{keyword}），不自动补全，需人工核对",
                })
                continue

            if dict_id > 0 and not options:
                notes.append({
                    "scope": f"attribute:{attr_id}",
                    "reason": f"「{name}」本地字典缺失，无法校验，已跳过",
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
                    label=name,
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
                    "reason": f"「{name}」未生成建议：{reason}",
                })
                pending_ai_attrs.append(attr)

        if optional_attribute_rows:
            notes.append({
                "scope": "optional",
                "reason": (
                    f"另有 {len(optional_attribute_rows)} 个非计分/长尾属性归入「可选/信息完善」，"
                    "不计入提分缺口与 AI 请求"
                ),
            })

    # ---------------- AI（标题/描述/属性，按批请求） ----------------
    corpus = " ".join(ai_sources.values())
    pending_attrs = (
        _ai_pending_attributes(
            pending_ai_attrs,
            session=session,
            desc_id=desc_id,
            type_id=type_id,
            dict_cache=dict_cache,
            corpus=corpus,
            notes=notes,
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
        evidence_context=evidence_context,
        visual=visual_report,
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
        if attr_id and (attr_id in optional_map or (official_used and attr_id not in scoring_missing_ids)):
            ai_attr["optional"] = True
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
        "scoringSource": before_card.get("scoringSource") or "calibrated_estimate",
        "officialGroupsUsed": bool(before_card.get("officialGroupsUsed")),
        "estimated": bool((before_card.get("attributes") or {}).get("estimated")),
        "scoringBasis": before_card.get("scoringBasis") or {},
        "optionalAttributes": optional_attribute_rows,
        "aiBatches": ai_result.get("batchCount", 0),
        "aiPendingCount": ai_result.get("pendingCount", 0),
        "aiSkippedByBudget": ai_result.get("skippedByBudget", 0),
        "officialScoring": False,
        "visualAnalysis": visual_report,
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
