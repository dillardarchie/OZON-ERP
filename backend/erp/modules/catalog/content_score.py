"""采集箱（未上架）Ozon 内容评分只读预估。

口径复用 ``content_optimizer.scoring`` 的规则内核（media 45 + text 25 +
other_attributes 30，总分保留 1 位小数），只把「采集箱商品当前数据」适配成
评分输入；不调用 Ozon 官方评分接口、不写数据库、不触发 AI。

属性计分口径分两层：

1. **官方缓存优先**：采集箱商品可按 ``ozon_product_id``（其次 ``offer_id``）关联到
   ``online_products`` 时，读取其 ``content_groups`` 中 ``other_attributes`` 组的官方
   ``rating``/``weight``，并校验类目一致性与缓存新鲜度（默认 30 天）。命中时其他属性
   分直接采用官方评级换算，缺口候选使用官方 ``improve_attributes``；
2. **校准估算**：无官方缓存（未上架/未同步/关联不确认）时，使用本地类目 schema 减去
   「结构性非其他属性字段」与「校准非计分字段」后的估算计分集合，并标注
   ``estimated: true``。非计分字段不参与分母，也不进入提分缺口/AI 候选，只作为
   「可选/信息完善」提示。

本地缺类目 schema 且无官方缓存时明确降级为 ``schemaStatus="missing_schema"``（待补类目），
属性分按 0 计而不是瞎猜分母。预览只读、不改变商品。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from html import unescape
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..category import service as category_service
from ..content_optimizer.scoring import engine as scoring_engine
from ..content_optimizer.scoring import spec as scoring_spec
from ..online_products import service as online_products_service
from ..online_products.models import OnlineProduct
from . import attribute_status as attribute_status_module
from . import normalize as catalog_normalize
from .models import Product

PREVIEW_VERSION = f"collect-content-score/v1+{scoring_spec.RULE_VERSION}"
MAX_PREVIEW_ITEMS = 500
OFFICIAL_GROUPS_MAX_AGE_DAYS = 30

# 结构性非「其他属性」字段：媒体/文本/富内容/图片，本就不属于 other_attributes 组。
_EXCLUDED_ATTRIBUTE_IDS: frozenset[int] = frozenset({
    4191,   # 简介（文本）
    11254,  # 富内容（文本）
    21841,  # 视频：链接（媒体）
    21845,  # 视频封面：链接（媒体）
    4194,   # 图片
    4195,   # 图片（第 3 张起）
})

# 校准排除的非计分/系统/视频辅助/文档/服务/合规字段。
#
# 校准依据（2026-12 官方 content_groups 样本，详见报告）：
# - 对照官方 ``other_attributes.improve_attributes`` 全量出现频次与语义；
# - 对 17027907/92424 类目官方 rating=100 商品反推：保留 85/8229/9048/4389/23171/
#   4383/4384/8513/10400/10096/22211/23333 共 12 个字段，id_2fdfb1fccc 已填 9/12=75%>70%，
#   与官方 30 分对齐；若把下列字段计入分母则比例稀释为 10/28，系统性低估 22.5 分；
# - 这些字段语义上属于展示字段、媒体辅助、文档上传、服务/合规声明或跨类目长尾，
#   不是可稳定提分的商品特征；其中 4497 仅在包装重量证据明确时可作为可选信息补填，
#   22232 HS 编码仅人工/知识库确认，均不计入计分分母。
_CALIBRATED_NON_SCORING_ATTRIBUTES: dict[int, dict[str, str]] = {
    4180: {"group": "display", "reason": "名称展示字段（非计分；发布展示用）"},
    4497: {"group": "packaging", "reason": "含包装重量（官方样本未出现为提分项；仅包装证据明确时可选补填）"},
    8789: {"group": "document", "reason": "PDF 文件名（文档上传辅助字段）"},
    8790: {"group": "document", "reason": "PDF 文件（需真实文档上传）"},
    9024: {"group": "service", "reason": "卖家代码（服务/运营字段）"},
    9070: {"group": "compliance", "reason": "18+ 签名（合规声明）"},
    11619: {"group": "display", "reason": "印刷名称（展示/包装印刷字段）"},
    11650: {"group": "packaging", "reason": "原厂包装数量（包装长尾字段）"},
    12222: {"group": "display", "reason": "包括棍棒等随附说明长尾字段"},
    12748: {"group": "long_tail", "reason": "电池片数量（跨类目长尾字段，与本类目语义无关）"},
    21837: {"group": "media", "reason": "视频标题（媒体组辅助字段，随视频生成）"},
    22232: {"group": "compliance", "reason": "HS 编码（合规字段，禁止 AI 猜测，仅人工/知识库）"},
    22273: {"group": "media", "reason": "视频中的商品（媒体组辅助字段）"},
    22390: {"group": "long_tail", "reason": "组合成类似商品（跨类目长尾字段）"},
    23249: {"group": "compliance", "reason": "统一计量单位数量（合规/包装字段）"},
    23536: {"group": "compliance", "reason": "需要标记代码（合规标记字段）"},
}

# 发布基线/系统字段：计入校准分母（与官方样本 9/12=75% 对齐），但属于发布默认值
# 或系统标识，不作为「提分属性」展示，也不进入提分缺口/AI 候选；由 enrichment 的
# 确定性默认规则（P0-5）在空值时补齐，不当作可提分属性误导用户。
CALIBRATED_BASELINE_ATTRIBUTE_IDS: frozenset[int] = frozenset({85, 8229, 4389, 9048})

# 对未出现在明确 ID 清单中的类目，仅按语义非常明确的名称做保守排除，
# 避免反向误伤真正计分的商品特征（如 4383/4384/8513/10400）。
_NON_SCORING_NAME_PATTERNS: tuple[tuple[re.Pattern[str], dict[str, str]], ...] = (
    (re.compile(r"\bpdf\b|pdf[- ]?документ|pdf文件", re.I),
     {"group": "document", "reason": "PDF 文档字段（非计分）"}),
    (re.compile(r"^видео\b|^视频", re.I),
     {"group": "media", "reason": "视频辅助字段（媒体组）"}),
    (re.compile(r"тн\s*вэд|тнвэд|\bhs\s*(?:code|код)\b", re.I),
     {"group": "compliance", "reason": "HS 编码合规字段（非计分）"}),
)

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


def _normalized_schema_attributes(schema_attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for attr in schema_attrs or []:
        if not isinstance(attr, dict):
            continue
        attr_id = normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
        if not attr_id or attr_id in _EXCLUDED_ATTRIBUTE_IDS:
            continue
        result.append({**attr, "id": attr_id})
    return result


def calibrated_non_scoring(attr: dict[str, Any]) -> dict[str, str] | None:
    """返回非计分原因 {group, reason}；None 表示计入校准计分集合。"""
    attr_id = normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))
    explicit = _CALIBRATED_NON_SCORING_ATTRIBUTES.get(attr_id)
    if explicit:
        return explicit
    names = " ".join(
        str(attr.get(key) or "")
        for key in ("name", "name_ru", "name_zh")
    ).strip()
    for pattern, meta in _NON_SCORING_NAME_PATTERNS:
        if names and pattern.search(names):
            return meta
    return None


def scored_schema_attributes(schema_attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """校准后的估算计分属性集合（排除结构性字段与非计分/长尾字段）。"""
    result = []
    for attr in _normalized_schema_attributes(schema_attrs):
        if calibrated_non_scoring(attr):
            continue
        result.append(attr)
    return result


def optional_schema_attributes(schema_attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """非计分/长尾属性（仅作「可选/信息完善」，不进计分分母、不进提分缺口/AI）。"""
    result = []
    for attr in _normalized_schema_attributes(schema_attrs):
        reason = calibrated_non_scoring(attr)
        if not reason:
            continue
        result.append({
            **attr,
            "optionalReason": reason.get("reason") or "",
            "optionalGroup": reason.get("group") or "optional",
        })
    return result


def attribute_display_name(attr: dict[str, Any]) -> str:
    return str(attr.get("name_zh") or attr.get("name") or attr.get("name_ru") or attr.get("id") or "")


# ============================================================================
# 官方 content_groups 关联（只读）
# ============================================================================


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("/", "-")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    for candidate in (text, text.replace(" ", "T")):
        try:
            parsed = datetime.fromisoformat(candidate)
            return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            continue
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _normalize_category_path(value: Any) -> str:
    text = str(value or "").casefold().replace("ё", "е")
    text = re.sub(r"[\s>»>/\\|]+", " ", text)
    return text.strip()


def _category_compatible(product: dict[str, Any], online: OnlineProduct) -> tuple[bool, str]:
    product_path = _normalize_category_path(
        product.get("category") or product.get("categoryPath") or product.get("category_name") or ""
    )
    online_path = _normalize_category_path(online.category or "")
    if not product_path or not online_path:
        return True, "category_missing"
    if product_path == online_path or product_path in online_path or online_path in product_path:
        return True, "category_match"
    return False, "category_mismatch"


def _content_groups_fresh(
    content_groups: dict[str, Any],
    online: OnlineProduct,
    *,
    now: datetime | None = None,
) -> tuple[bool, datetime | None]:
    synced = _parse_datetime(content_groups.get("syncedAt"))
    if synced is None:
        synced = _parse_datetime(online.updated_at) or _parse_datetime(online.last_synced_at)
    if synced is None:
        return False, None
    current = now or datetime.now()
    if synced - current > timedelta(days=1):
        # 时钟偏差超过 1 天的未来时间不可信
        return False, synced
    return (current - synced) <= timedelta(days=OFFICIAL_GROUPS_MAX_AGE_DAYS), synced


def resolve_official_groups(
    session: Session | None,
    product: dict[str, Any],
    *,
    cache: dict[str, dict[str, Any] | None] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """尝试把采集箱商品关联到 online_products 官方评分缓存。

    返回 ``{"groups": [...], "rating": float, "syncedAt": str, "matchBy": ...,
    "onlineProductId": int, "categoryCheck": ...}``；任何一项不能确认时返回 None，
    由调用方降级为校准估算（不误用不相关/过期/缺类目的官方缓存）。
    """
    ozon_pid = str(product.get("ozonProductId") or product.get("ozon_product_id") or "").strip()
    offer_id = str(product.get("offerId") or product.get("offer_id") or "").strip()
    cache_key = f"{ozon_pid}|{offer_id}"
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    resolved: dict[str, Any] | None = None
    if session is not None and (ozon_pid or offer_id):
        try:
            rows: list[OnlineProduct] = []
            match_by = ""
            if ozon_pid:
                rows = list(session.scalars(
                    select(OnlineProduct).where(OnlineProduct.ozon_product_id == ozon_pid)
                ).all())
                match_by = "ozon_product_id"
            if not rows and offer_id:
                rows = list(session.scalars(
                    select(OnlineProduct).where(OnlineProduct.ozon_offer_id == offer_id)
                ).all())
                match_by = "offer_id"
            candidates: list[tuple[OnlineProduct, str]] = []
            for row in rows:
                if not isinstance(row.content_groups, dict):
                    continue
                groups = row.content_groups.get("groups")
                if not isinstance(groups, list) or not groups:
                    continue
                compatible, category_check = _category_compatible(product, row)
                if match_by == "ozon_product_id":
                    if not compatible:
                        continue
                else:
                    # offer 关联弱于 ozon_product_id：必须类目信息齐全且一致才采信
                    if category_check != "category_match":
                        continue
                fresh, synced = _content_groups_fresh(row.content_groups, row, now=now)
                if not fresh:
                    continue
                candidates.append((row, category_check))
            if candidates:
                if match_by == "offer_id" and len(candidates) > 1:
                    return None
                row, _ = candidates[0]
                normalized = online_products_service.normalize_content_groups(
                    row.content_groups.get("groups")
                )
                if normalized:
                    other_group = next(
                        (g for g in normalized if g.get("key") == "other_attributes"), None
                    )
                    raw_synced = row.content_groups.get("syncedAt") or ""
                    parsed_synced = _parse_datetime(raw_synced) or _parse_datetime(row.updated_at)
                    resolved = {
                        "groups": normalized,
                        "otherGroup": other_group,
                        "rating": row.content_groups.get("rating"),
                        "syncedAt": parsed_synced.isoformat(timespec="seconds") if parsed_synced else str(raw_synced or ""),
                        "matchBy": match_by,
                        "onlineProductId": row.id,
                        "onlineSku": row.sku,
                    }
        except Exception:  # noqa: BLE001 - 官方缓存不可用安全降级
            resolved = None
    if cache is not None:
        cache[cache_key] = resolved
    return resolved


def official_scoring_basis(resolved: dict[str, Any] | None) -> dict[str, Any]:
    if not resolved or not isinstance(resolved.get("otherGroup"), dict):
        return {
            "source": "calibrated_estimate",
            "officialGroupsUsed": False,
            "estimated": True,
            "note": "未上架预估（校准）：按类目属性定义校准属性计分集合，非 Ozon 官方评分",
        }
    group = resolved["otherGroup"]
    return {
        "source": "official_groups",
        "officialGroupsUsed": True,
        "estimated": False,
        "matchBy": resolved.get("matchBy") or "",
        "onlineProductId": resolved.get("onlineProductId"),
        "syncedAt": resolved.get("syncedAt") or "",
        "officialRating": group.get("rating"),
        "officialWeight": group.get("weight"),
        "note": "其他属性采用已同步的 Ozon 官方评分缓存（online_products.content_groups）；非官方实时评分",
    }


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
        "missingBaseline": [],
        "optionalMissing": [],
        "estimated": False,
        "scoringSource": "schema_unavailable",
        "basisNote": "",
        "officialRating": None,
        "officialWeight": None,
        "officialPoints": None,
        "officialImproveAttributes": [],
    }


def _has_attribute_id(attr: dict[str, Any]) -> int:
    return normalize_attribute_id(attr.get("id") or attr.get("attribute_id"))


def _missing_row(attr: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": _has_attribute_id(attr),
        "name": attribute_display_name(attr),
        "required": bool(attr.get("is_required") or attr.get("required")),
        "dictionary": positive_int(attr.get("dictionary_id")) > 0,
    }


def _official_improve_rows(
    official_group: dict[str, Any],
    schema_by_id: dict[int, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[int]]:
    raw_rows = official_group.get("improveAttributes")
    if raw_rows is None:
        raw_rows = official_group.get("improve_attributes")
    rows: list[dict[str, Any]] = []
    ids: list[int] = []
    seen: set[int] = set()
    for raw in raw_rows or []:
        if isinstance(raw, dict):
            attr_id = normalize_attribute_id(raw.get("id") or raw.get("attribute_id"))
            name = str(raw.get("name") or "").strip()
        else:
            attr_id = normalize_attribute_id(raw)
            name = ""
        if attr_id and attr_id in seen:
            continue
        if attr_id:
            seen.add(attr_id)
        schema_attr = schema_by_id.get(attr_id) if attr_id else None
        if schema_attr:
            name = attribute_display_name(schema_attr)
        if not name:
            name = f"属性 {attr_id}" if attr_id else str(raw or "").strip()
        if not attr_id and not name:
            continue
        rows.append({
            "id": attr_id,
            "name": name,
            "required": bool(schema_attr and (schema_attr.get("is_required") or schema_attr.get("required"))),
            "dictionary": bool(schema_attr and positive_int(schema_attr.get("dictionary_id")) > 0),
        })
        if attr_id:
            ids.append(attr_id)
    return rows, ids


def _evaluate_score_state(
    product: dict[str, Any],
    schema_status: str,
    scored_attrs: list[dict[str, Any]],
    optional_attrs: list[dict[str, Any]] | None = None,
    official_resolved: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (state, 评估明细)。"""
    images = image_urls(product)
    desc, desc_source = description_text(product)
    rich = has_rich_content(product)
    video = has_video(product)
    optional_attrs = optional_attrs or []

    attr_detail = _empty_attributes_detail()
    filled_ids: set[int] = set()
    present = product_attribute_map(product)
    all_schema = list(scored_attrs) + [
        {**attr, "id": _has_attribute_id(attr)} for attr in optional_attrs if _has_attribute_id(attr)
    ]
    schema_by_id = {_has_attribute_id(attr): attr for attr in all_schema if _has_attribute_id(attr)}

    if schema_status == "ready" and scored_attrs:
        total = len(scored_attrs)
        for attr in scored_attrs:
            attr_id = _has_attribute_id(attr)
            # 只按已落到 attributes 的结构化属性计分；未映射的原始特征不虚增分数，
            # 是否可转成正式属性由 enrichment 建议并审核应用。
            if is_attribute_filled(attr, present.get(attr_id)):
                filled_ids.add(attr_id)
        missing_required = [
            _missing_row(attr)
            for attr in all_schema
            if (attr.get("is_required") or attr.get("required")) and _has_attribute_id(attr) not in filled_ids
            and not is_attribute_filled(attr, present.get(_has_attribute_id(attr)))
        ]
        missing_scored = [
            _missing_row(attr)
            for attr in scored_attrs
            if _has_attribute_id(attr) not in filled_ids
            and _has_attribute_id(attr) not in CALIBRATED_BASELINE_ATTRIBUTE_IDS
        ]
        missing_baseline = [
            {**_missing_row(attr), "baseline": True, "reason": "发布默认/系统字段（不计作提分属性）"}
            for attr in scored_attrs
            if _has_attribute_id(attr) not in filled_ids
            and _has_attribute_id(attr) in CALIBRATED_BASELINE_ATTRIBUTE_IDS
        ]
        optional_missing = [
            _missing_row(attr)
            for attr in optional_attrs
            if _has_attribute_id(attr) and not is_attribute_filled(attr, present.get(_has_attribute_id(attr)))
        ]
        attr_detail.update({
            "filled": len(filled_ids),
            "total": total,
            "ratio": round(len(filled_ids) / total, 4) if total else 0.0,
            "missingRequired": missing_required,
            "missingScored": missing_scored,
            "missingBaseline": missing_baseline,
            "optionalMissing": optional_missing,
            "estimated": True,
            "scoringSource": "calibrated_estimate",
            "basisNote": (
                "未上架预估（校准）：按类目属性定义排除系统/媒体/文档/服务/合规等非计分字段，"
                "参考官方 other_attributes 样本校准；非 Ozon 官方评分，上架后以官方为准"
            ),
        })
    elif schema_status == "ready":
        # 有 schema 但校准后无计分属性：分母为 0，属性分按 0；必填/可选仍展示。
        missing_required = [
            _missing_row(attr)
            for attr in all_schema
            if (attr.get("is_required") or attr.get("required"))
            and not is_attribute_filled(attr, present.get(_has_attribute_id(attr)))
        ]
        optional_missing = [
            _missing_row(attr)
            for attr in optional_attrs
            if _has_attribute_id(attr) and not is_attribute_filled(attr, present.get(_has_attribute_id(attr)))
        ]
        attr_detail.update({
            "missingRequired": missing_required,
            "optionalMissing": optional_missing,
            "estimated": False,
            "scoringSource": "calibrated_estimate",
            "basisNote": "本地类目 schema 校准后无计分属性，属性分暂按 0 计",
        })

    official_group = (
        official_resolved.get("otherGroup")
        if isinstance(official_resolved, dict) and isinstance(official_resolved.get("otherGroup"), dict)
        else None
    )
    if official_group is not None:
        try:
            rating = min(100.0, max(0.0, float(official_group.get("rating") or 0.0)))
        except (TypeError, ValueError):
            rating = 0.0
        try:
            weight = float(official_group.get("weight") or 0.0)
        except (TypeError, ValueError):
            weight = 0.0
        if weight <= 0:
            weight = float(scoring_spec.MODULE_MAX_POINTS["other_attributes"])
        official_points = scoring_engine.round_half_up(rating * weight / 100.0, 1)
        raw_improve_rows, _raw_improve_ids = _official_improve_rows(official_group, schema_by_id)
        # 官方 improve_attributes 可能夹带 PDF/文档/服务/合规等非计分字段（以及系统基线默认字段）；
        # 这些字段不作为提分缺口/AI 候选，统一留在可选/信息完善或系统基线中。
        improve_rows = [
            row for row in raw_improve_rows
            if row.get("id") not in CALIBRATED_BASELINE_ATTRIBUTE_IDS
            and not calibrated_non_scoring({"id": row.get("id")})
            and row.get("id") not in _EXCLUDED_ATTRIBUTE_IDS
        ]
        improve_ids = [row["id"] for row in improve_rows if row.get("id")]
        ignored_improve_rows = [
            row for row in raw_improve_rows
            if row.get("id") in CALIBRATED_BASELINE_ATTRIBUTE_IDS
            or calibrated_non_scoring({"id": row.get("id")})
            or row.get("id") in _EXCLUDED_ATTRIBUTE_IDS
        ]
        baseline_rows = [
            {**row, "baseline": True, "reason": "发布默认/系统字段（不计作提分属性）"}
            for row in ignored_improve_rows
            if row.get("id") in CALIBRATED_BASELINE_ATTRIBUTE_IDS
        ]
        optional_missing = list(attr_detail.get("optionalMissing") or [])
        optional_ids = {row.get("id") for row in optional_missing}
        for row in ignored_improve_rows:
            if row.get("id") in optional_ids:
                continue
            optional_ids.add(row.get("id"))
            optional_missing.append({**row, "reason": "非计分/信息完善字段（不计入提分缺口）"})
        attr_detail.update({
            "missingScored": improve_rows,
            "missingBaseline": baseline_rows,
            "optionalMissing": optional_missing,
            "estimated": False,
            "scoringSource": "official_groups",
            "basisNote": (
                "其他属性采用已同步的 Ozon 官方评分缓存（online_products.content_groups "
                "other_attributes），缺口清单来自官方 improve_attributes（已剔除非计分/系统字段）"
            ),
            "officialRating": rating,
            "officialWeight": weight,
            "officialPoints": official_points,
            "officialImproveAttributes": improve_rows,
            "officialImproveIds": improve_ids,
        })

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
        "officialGroup": official_group,
    }
    return state, detail


def _build_gaps(
    state: dict[str, Any],
    schema_status: str,
    scored_attrs: list[dict[str, Any]],
    attr_detail: dict[str, Any],
    official_group: dict[str, Any] | None = None,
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
    attr_now = (
        float(attr_detail.get("officialPoints") or 0.0)
        if official_group is not None
        else scoring_engine.attribute_points(
            state["attributes_filled"], state["attributes_total"]
        )
    )
    if official_group is not None:
        rating = float(attr_detail.get("officialRating") or 0.0)
        weight = float(attr_detail.get("officialWeight") or 30.0)
        max_points = float(scoring_spec.MODULE_MAX_POINTS["other_attributes"])
        if rating < 100 and attr_now < max_points:
            conditions = official_group.get("conditions") or []
            unfulfilled_cost = 0.0
            for cond in conditions:
                if not isinstance(cond, dict):
                    continue
                if bool(cond.get("fulfilled")):
                    continue
                try:
                    unfulfilled_cost += max(0.0, float(cond.get("cost") or 0.0))
                except (TypeError, ValueError):
                    continue
            projected = min(100.0, rating + unfulfilled_cost) if unfulfilled_cost > 0 else 100.0
            delta = scoring_engine.round_half_up((projected - rating) * weight / 100.0, 1)
            if delta <= 0:
                delta = scoring_engine.round_half_up(max_points - attr_now, 1)
            improve_rows = list(attr_detail.get("missingScored") or [])
            improve_names = [row["name"] for row in improve_rows]
            if improve_names:
                label = (
                    f"属性不足（官方口径）：官方评级 {int(round(rating))}/100；"
                    f"补齐 {len(improve_names)} 项官方提示属性可 +{delta} 分"
                )
                action = "attribute_suggest"
                auto = True
            else:
                label = (
                    f"属性不足（官方口径）：官方评级 {int(round(rating))}/100，"
                    f"官方未返回具体缺失属性清单，需人工核对（潜在 +{delta} 分）"
                )
                action = "manual_review"
                auto = False
            gaps.append({
                "id": "other_attributes.fill",
                "module": "other_attributes",
                "code": "other_attributes.fill",
                "label": label,
                "current": int(round(rating)),
                "target": 100,
                "deltaPoints": delta,
                "action": action,
                "auto": auto,
                "attributes": improve_names[:20],
                "official": True,
                "officialRating": rating,
            })
    elif schema_status != "ready":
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
                    f"属性不足（校准估算）：已填 {filled}/{total}；再填 {max(0, need_filled - filled)} 项"
                    f"（达到 {need_filled}/{total}，{tier_label}）可 +{delta} 分"
                ),
                "current": filled,
                "target": need_filled,
                "deltaPoints": delta,
                "action": "attribute_suggest",
                "auto": True,
                "attributes": missing_names[:20],
                "official": False,
            })
    return gaps


def score_product(
    product: dict[str, Any],
    *,
    session: Session | None = None,
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
    evaluator: attribute_status_module.AttributeStatusEvaluator | None = None,
    include_status: bool = True,
    official_cache: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """单商品只读预估评分（不写库、不调 AI）。

    其他属性优先采用可确认关联的官方 content_groups；否则使用校准估算集合并标
    ``estimated: True``。``officialScoring`` 始终为 False（非官方实时总分）。
    """
    schema_status, schema_attrs, schema_note = load_schema_attributes(
        session, product, schema_cache
    )
    scored_attrs = scored_schema_attributes(schema_attrs)
    optional_attrs = optional_schema_attributes(schema_attrs)
    official_resolved = resolve_official_groups(session, product, cache=official_cache)
    official_group = (
        official_resolved.get("otherGroup")
        if isinstance(official_resolved, dict) and isinstance(official_resolved.get("otherGroup"), dict)
        else None
    )
    state, detail = _evaluate_score_state(
        product,
        schema_status,
        scored_attrs,
        optional_attrs=optional_attrs,
        official_resolved=official_resolved,
    )
    attr_detail = detail["attributes"]

    media_points = scoring_engine.round_half_up(
        scoring_engine.media_points(state["image_count"], state["has_video"]), 1
    )
    text_points = scoring_engine.round_half_up(
        scoring_engine.text_points(state["description_len"], state["has_rich_content"]), 1
    )
    if official_group is not None:
        attribute_points = scoring_engine.round_half_up(
            float(attr_detail.get("officialPoints") or 0.0), 1
        )
        total = scoring_engine.round_half_up(media_points + text_points + attribute_points, 1)
    else:
        attribute_points = scoring_engine.round_half_up(
            scoring_engine.attribute_points(state["attributes_filled"], state["attributes_total"]), 1
        )
        total = scoring_engine.total_points(state)
    grade = scoring_spec.grade_for(total)
    gaps = _build_gaps(
        state,
        schema_status,
        scored_attrs,
        attr_detail,
        official_group=official_group,
    )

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
    scoring_basis = official_scoring_basis(official_resolved)
    if official_group is not None:
        note = (
            "未上架预估：媒体/文本按 Ozon 内容评分规则本地估算；其他属性采用已同步的 "
            "Ozon 官方评分缓存（online_products.content_groups），非官方实时评分，上架后以官方评分为准"
        )
    else:
        note = (
            "未上架预估（校准）：按 Ozon 内容评分规则（媒体 45 + 文本 25 + 其他属性 30）本地估算，"
            "属性分母已按官方样本校准排除非计分字段，非 Ozon 官方评分；上架后以官方评分为准"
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
        "attributes": attr_detail,
        "schemaStatus": schema_status,
        "schemaNote": schema_note,
        "schemaAttributeCount": len(scored_attrs),
        "schemaRawAttributeCount": len(schema_attrs),
        "optionalAttributeCount": len(optional_attrs),
        "optionalAttributes": attr_detail.get("optionalMissing") or [],
        "scoringSource": scoring_basis.get("source"),
        "officialGroupsUsed": bool(scoring_basis.get("officialGroupsUsed")),
        "scoringBasis": scoring_basis,
        "gaps": gaps,
        "blockers": blockers,
        "mediaLimited": media_limited,
        **status_payload,
        "officialScoring": False,
        "note": note,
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
    official_cache: dict[str, dict[str, Any] | None] = {}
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
                official_cache=official_cache,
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
