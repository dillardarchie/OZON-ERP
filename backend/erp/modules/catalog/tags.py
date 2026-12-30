"""商品主题标签（hashtags）唯一真源与 Ozon 属性 23171 同步工具。

字段契约（两条入口——导入采集箱 / 直接上架——共用同一套）：

- ``products.extra.hashtags``：业务唯一真源，**原始标签词条列表**，不带前导 ``#``，
  保留 enricher 产出的原始写法（例如 ``"Йо йо"``、``"Шар-трансформер"``）。
- ``products.extra.tags``：兼容镜像，内容始终与 ``hashtags`` 一致（旧代码/旧前端仍读取）。
- ``products.attributes[23171]``：Ozon 发布镜像，由 :func:`format_ozon_hashtags` 从标签
  词条生成（每个标签 ``#`` 开头、空白拆词、``-`` → ``_``、去重、最多 30 个），
  元素结构为 ``{"id": 23171, "name": "Хештеги", "value": str, "values": [{"value": str}]}``。

所有写入入口（采集箱导入、发布补全写回、编辑保存、重新导入合并、历史回填）必须通过
本模块的 :func:`sync_product_tags` / :func:`format_ozon_hashtags`，不要在别处手拼 23171。
"""
from __future__ import annotations

import re
from typing import Any

MAX_TAGS = 30
OZON_HASHTAG_ATTRIBUTE_ID = 23171
OZON_HASHTAG_ATTRIBUTE_NAME = "Хештеги"
# 读取兼容顺序：业务真源 → 镜像 → 旧字段别名
TAG_SOURCE_FIELDS = ("hashtags", "tags", "tagList", "labels")

_TAG_SPLIT_RE = re.compile(r"[\s,，;；]+")

# 显式广告/营销/节日促销词规则（确定性、可单测）。
# 匹配前统一转小写；对整条词条与拆分后的 token 两层都生效。
# 使用词根/边界而不是整句精确匹配，覆盖 подарок*、новогод*、скидка* 等变形。
MARKETING_TAG_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("подарок", re.compile(r"^подар")),
    ("новый год", re.compile(r"^новогод|^новыйгод")),
    ("скидка", re.compile(r"скид(?:к|оч)")),
    ("распродажа", re.compile(r"распродаж")),
    ("акция", re.compile(r"^акци")),
    ("купить", re.compile(r"^куп(?:ить|и|лю|ит|им|ите|ят)$")),
    ("хит", re.compile(r"^хит(?:ы|ов|ом|е)?$")),
    ("лучший", re.compile(r"^лучш")),
    ("дешево", re.compile(r"д[её]ш[её]в")),
    ("бесплатно", re.compile(r"бесплатн")),
    ("выгодно", re.compile(r"^выгод")),
    ("sale", re.compile(r"^sale")),
    ("discount", re.compile(r"^discount")),
    ("best", re.compile(r"^best")),
    ("cheap", re.compile(r"^cheap")),
    ("promo", re.compile(r"^(?:promo|промо)")),
    ("сейл", re.compile(r"^сейл")),
)

# "новый год" 可能被拆成两个相邻 token / 词条（例如旧 23171 解析结果 "#новый #год"）。
# 单看 "новый" 或 "год" 不判违规，必须相邻成对才过滤，避免误伤普通类目词。
_NEW_YEAR_FIRST = frozenset({
    "новый", "новая", "новое", "новые", "нового", "новому", "новым",
    "новом", "новую", "новой",
})
_NEW_YEAR_SECOND = frozenset({
    "год", "года", "году", "годом", "годе", "годы", "годов", "годам",
    "годами", "годах",
})

# 介词/连词等功能词：只在 format_ozon_hashtags 拆 token 后过滤，
# 避免生成 #на / #для 这类没有检索意义且容易被判营销/无意义的 token。
# 注意：这里刻意只放西里尔字母和少量英文功能词，避免误伤拉丁单字母测试标签 "a"/"b"。
TAG_STOPWORDS = frozenset({
    "на", "для", "с", "со", "в", "во", "и", "по", "от", "до", "под", "над",
    "из", "к", "ко", "о", "об", "у", "за", "при", "про", "без", "или", "а",
    "но", "не", "же", "ли", "бы",
    "for", "and", "the", "with", "of", "in", "on", "to",
})

_TOKEN_RE = re.compile(r"[0-9a-zа-яё]+")


def _attr_id(attr: Any) -> str:
    if not isinstance(attr, dict):
        return ""
    value = attr.get("id")
    if value in (None, ""):
        value = attr.get("attrId")
    if value in (None, ""):
        value = attr.get("attribute_id")
    return str(value or "").strip()


def is_tag_attribute(attr: Any) -> bool:
    """判断属性项是否为 Ozon 标签属性 23171。"""
    return _attr_id(attr) == str(OZON_HASHTAG_ATTRIBUTE_ID)


def _marketing_rule_for_token(token: str) -> str | None:
    lower = token.lower()
    for label, pattern in MARKETING_TAG_RULES:
        if pattern.search(lower):
            return label
    return None


def _collect_text_values(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        # 同时收集 value 与 values，避免 value 干净但 values 仍残留营销词的漏检。
        texts: list[str] = []
        for key in ("value", "name", "text"):
            if value.get(key) not in (None, ""):
                texts.extend(_collect_text_values(value.get(key)))
        if isinstance(value.get("values"), (list, tuple)):
            for entry in value.get("values") or []:
                texts.extend(_collect_text_values(entry))
        return texts
    if isinstance(value, (list, tuple, set)):
        texts = []
        for entry in value:
            texts.extend(_collect_text_values(entry))
        return texts
    return [str(value)]


def find_marketing_terms(value: Any) -> list[str]:
    """返回文本/标签中命中的广告营销词（保留原大小写、去重、按出现顺序）。

    覆盖整条词条与拆分 token 两层，以及相邻的 "новый год" 组合。
    """
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        text = str(term or "").strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            terms.append(text)

    for text in _collect_text_values(value):
        raw_tokens = re.findall(r"[0-9A-Za-zА-Яа-яЁё]+", text)
        lowered = [token.lower() for token in raw_tokens]
        index = 0
        while index < len(raw_tokens):
            lower = lowered[index]
            if (
                lower in _NEW_YEAR_FIRST
                and index + 1 < len(lowered)
                and lowered[index + 1] in _NEW_YEAR_SECOND
            ):
                add(f"{raw_tokens[index]} {raw_tokens[index + 1]}")
                index += 2
                continue
            if _marketing_rule_for_token(lower):
                add(raw_tokens[index])
            index += 1
    return terms


def is_marketing_tag(value: Any) -> bool:
    """判断任意标签/文本是否包含广告营销词。"""
    return bool(find_marketing_terms(value))


def _entry_has_marketing(text: str) -> bool:
    return bool(find_marketing_terms(text))


def normalize_tags(raw: Any) -> list[str]:
    """把任意来源的标签规范化为原始词条列表（不带 ``#``）。

    - 接受 ``list/tuple/set/str/None``（以及带 ``value/name/text`` 的 dict）；
    - 去掉前导 ``#``、首尾空白、空值；词条内部连续空白折叠为单个空格；
    - 在原始词条层与拆分 token 层过滤广告/营销/节日促销词（见 ``MARKETING_TAG_RULES``），
      命中整条词条时整条丢弃；相邻拆开的 "новый" + "год" 也成对丢弃；
    - 保留原始词条形式（如 ``"Йо йо"``、``"Шар-трансформер"``）；
    - 清洗完成后再按出现顺序去重（大小写敏感，与 Ozon 去重规则一致）并截断到 30 个。
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        raw = raw.get("value") or raw.get("name") or raw.get("text") or []
    if isinstance(raw, str):
        items: list[Any] = [part for part in _TAG_SPLIT_RE.split(raw.strip()) if part]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        items = [raw]

    candidates: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            item = item.get("value") or item.get("name") or item.get("text") or ""
        text = str(item or "").strip().lstrip("#").strip()
        text = re.sub(r"\s+", " ", text).strip()
        if not text or text in seen:
            continue
        # 原始词条层 + 拆分 token 层：命中任一营销/促销词则整条丢弃
        if _entry_has_marketing(text):
            continue
        seen.add(text)
        candidates.append(text)

    # 相邻单独词条组成的 "новый" + "год" 成对过滤（不误伤孤立的 "год"）
    skipped: set[int] = set()
    for index in range(len(candidates) - 1):
        first = candidates[index].strip().lower()
        second = candidates[index + 1].strip().lower()
        if first in _NEW_YEAR_FIRST and second in _NEW_YEAR_SECOND:
            skipped.add(index)
            skipped.add(index + 1)
    cleaned = [text for index, text in enumerate(candidates) if index not in skipped]
    return cleaned[:MAX_TAGS]


def format_ozon_hashtags(tags: Any) -> str:
    """生成 Ozon 23171 字符串（与旧 ``payload._format_ozon_hashtags`` 输出逐字符一致）。

    规则：每个标签以 ``#`` 开头；标签内按空白拆成多个 token；``-`` 转 ``_``；
    原始词条层与拆分 token 层均过滤广告/营销词，拆分后的介词/连词（``#на``/``#для``）
    与相邻 "новый год" token 也过滤；清洗完成后再去重（大小写敏感，``#Йо`` 与
    ``#йо`` 都保留）并截断最多 30 个 token。
    """
    if not tags:
        return ""
    if isinstance(tags, (list, tuple, set)):
        items = list(tags)
    elif isinstance(tags, str):
        items = tags.replace('\n', ' ').replace('，', ',').split(',') if ',' in tags else tags.split()
    else:
        items = [str(tags)]

    candidates: list[tuple[str, str]] = []  # (lower_token, clean_token)
    for item in items:
        raw = str(item or '').strip()
        if not raw:
            continue
        # 原始词条层：整条命中广告营销词/节日词时整条丢弃
        if _entry_has_marketing(raw):
            continue
        for token in raw.split():
            stripped = token.strip().lstrip('#')
            if not stripped:
                continue
            lower = stripped.lower()
            # token 层：再次检查营销词与 "новый_год" 等带连接符形式
            if _entry_has_marketing(lower.replace('_', ' ').replace('-', ' ')):
                continue
            if lower.strip('_-') in TAG_STOPWORDS:
                continue
            clean = stripped.replace(' ', '_').replace('-', '_')
            clean = ''.join(
                char for char in clean
                if char == '_' or char.isalnum()
            ).strip('_')
            if clean and clean.lower() not in TAG_STOPWORDS:
                candidates.append((lower.replace('-', '_'), clean))

    skipped: set[int] = set()
    for index in range(len(candidates) - 1):
        if (
            candidates[index][0] in _NEW_YEAR_FIRST
            and candidates[index + 1][0] in _NEW_YEAR_SECOND
        ):
            skipped.add(index)
            skipped.add(index + 1)

    formatted: list[str] = []
    for index, (_lower, clean) in enumerate(candidates):
        if index in skipped:
            continue
        formatted.append('#' + clean)

    return ' '.join(list(dict.fromkeys(formatted))[:MAX_TAGS])


def parse_ozon_hashtags(value: Any) -> list[str]:
    """把 Ozon 23171 字符串/属性值解析回原始词条列表。

    - ``"#Шар_трансформер #Йо #йо"`` → ``["Шар_трансформер", "Йо", "йо"]``；
    - 下划线保留（再格式化仍是 ``#Шар_трансформер``，与 Ozon 23171 一致）；
    - 兼容历史未格式化的裸词串（``"Сквиш Йо йо Шар-трансформер"``），再格式化会按
      统一规则输出 ``"#Сквиш #Йо #йо #Шар_трансформер"``；
    - 支持传入属性 dict（``value`` 或 ``values[].value``）。
    """
    if value is None:
        return []
    if isinstance(value, dict):
        if value.get("value"):
            return parse_ozon_hashtags(value.get("value"))
        nested = value.get("values")
        if isinstance(nested, list):
            tokens: list[str] = []
            for entry in nested:
                tokens.extend(parse_ozon_hashtags(entry))
            return normalize_tags(tokens)
        return []
    if isinstance(value, (list, tuple, set)):
        tokens = []
        for item in value:
            tokens.extend(parse_ozon_hashtags(item))
        return normalize_tags(tokens)
    if isinstance(value, str):
        return normalize_tags([token for token in _TAG_SPLIT_RE.split(value.strip()) if token])
    return normalize_tags(value)


def canonical_tags(product: Any) -> list[str]:
    """只从业务字段（hashtags/tags/tagList/labels）读取标签，不回退到 23171 属性。"""
    if not isinstance(product, dict):
        return []
    for field in TAG_SOURCE_FIELDS:
        tags = normalize_tags(product.get(field))
        if tags:
            return tags
    return []


def read_product_tags(product: Any) -> list[str]:
    """读取商品标签（业务字段优先，仅在都为空时回退 ``attributes[23171]``）。"""
    if not isinstance(product, dict):
        return []
    tags = canonical_tags(product)
    if tags:
        return tags
    for attr in product.get("attributes") or []:
        if is_tag_attribute(attr):
            tags = parse_ozon_hashtags(attr)
            if tags:
                return tags
    return []


def ozon_hashtag_attribute(tags: Any) -> dict[str, Any] | None:
    """构造标准 23171 属性项；无有效标签时返回 ``None``。"""
    clean = normalize_tags(tags)
    formatted = format_ozon_hashtags(clean)
    if not formatted:
        return None
    return {
        "id": OZON_HASHTAG_ATTRIBUTE_ID,
        "name": OZON_HASHTAG_ATTRIBUTE_NAME,
        "value": formatted,
        "values": [{"value": formatted}],
    }


def sync_product_tags(target: dict[str, Any], tags: Any) -> list[str]:
    """同步商品字典的 ``hashtags`` / ``tags`` / ``attributes[23171]``（纯内存、幂等）。

    - 总是替换而不是并列追加 23171，避免重复/过期标签；
    - ``tags`` 为空时移除旧 23171；
    - 保留已有 23171 在属性列表中的位置；若目标已存在 ``tagList`` 也一并镜像，
      防止旧别名在清空标签后复活。
    """
    if not isinstance(target, dict):
        return []
    clean = normalize_tags(tags)
    target["hashtags"] = list(clean)
    target["tags"] = list(clean)
    if "tagList" in target:
        target["tagList"] = list(clean)

    if "attributes" not in target and not clean:
        return clean

    attrs = target.get("attributes")
    attrs_list = list(attrs) if isinstance(attrs, list) else []
    first_index = next(
        (index for index, attr in enumerate(attrs_list) if is_tag_attribute(attr)),
        None,
    )
    remaining = [attr for attr in attrs_list if not is_tag_attribute(attr)]
    new_attr = ozon_hashtag_attribute(clean)
    if new_attr is not None:
        if first_index is None:
            remaining.append(new_attr)
        else:
            remaining.insert(min(first_index, len(remaining)), new_attr)
    target["attributes"] = remaining
    return clean


def dedupe_tag_attributes(product: dict[str, Any]) -> dict[str, Any]:
    """无业务标签时保留旧 23171 供发布回退，但去掉重复的 23171 属性项。"""
    if not isinstance(product, dict) or not isinstance(product.get("attributes"), list):
        return product
    seen = False
    cleaned: list[Any] = []
    for attr in product["attributes"]:
        if is_tag_attribute(attr):
            if seen:
                continue
            seen = True
        cleaned.append(attr)
    product["attributes"] = cleaned
    return product
