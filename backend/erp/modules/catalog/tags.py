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


def normalize_tags(raw: Any) -> list[str]:
    """把任意来源的标签规范化为原始词条列表（不带 ``#``）。

    - 接受 ``list/tuple/set/str/None``（以及带 ``value/name/text`` 的 dict）；
    - 去掉前导 ``#``、首尾空白、空值；词条内部连续空白折叠为单个空格；
    - 保留原始词条形式（如 ``"Йо йо"``、``"Шар-трансформер"``）；
    - 按出现顺序去重（大小写敏感，与 Ozon 去重规则一致）；
    - 最多保留 30 个词条。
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

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            item = item.get("value") or item.get("name") or item.get("text") or ""
        text = str(item or "").strip().lstrip("#").strip()
        text = re.sub(r"\s+", " ", text).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
        if len(cleaned) >= MAX_TAGS:
            break
    return cleaned


def format_ozon_hashtags(tags: Any) -> str:
    """生成 Ozon 23171 字符串（与旧 ``payload._format_ozon_hashtags`` 输出逐字符一致）。

    规则：每个标签以 ``#`` 开头；标签内按空白拆成多个 token；``-`` 转 ``_``；
    去重（大小写敏感，``#Йо`` 与 ``#йо`` 都保留）；最多 30 个 token。
    """
    if not tags:
        return ""
    if isinstance(tags, (list, tuple, set)):
        items = list(tags)
    elif isinstance(tags, str):
        items = tags.replace('\n', ' ').replace('，', ',').split(',') if ',' in tags else tags.split()
    else:
        items = [str(tags)]

    formatted: list[str] = []
    for item in items:
        raw = str(item or '').strip()
        if not raw:
            continue
        for token in raw.split():
            clean = token.strip().lstrip('#').replace(' ', '_').replace('-', '_').strip('_')
            if clean:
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
