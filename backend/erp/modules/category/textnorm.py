"""类目文本清洗与归一化（P0-1 / P0-2 共用纯函数）。

只做确定性的字符串处理，不访问数据库/网络：
- 路径拆分（兼容 ``>`` / ``/`` / ``、`` / ``|`` / ``»`` / ``→``）；
- 大小写、``ё → е``、连字符/下划线转空格、空白折叠；
- 俄文简单词形归一（与旧 matcher 规则一致并扩展几个高频词尾）；
- 品牌/店铺尾段识别与剥离（例如 Ozon 买家面包屑最后一段 ``AUKKA``）；
- 中文来源类目提取（用于 P0-4 展示优先级第 ③ 层）。
"""
from __future__ import annotations

import re
from typing import Any

_PATH_SPLIT_RE = re.compile(r"[>/、|»→]+")
_PUNCT_RE = re.compile(r"[\(\)（）\[\]【】\"'`“”‘’]+")
_SPACE_RE = re.compile(r"\s+")
_LATIN_RE = re.compile(r"[a-zA-Z]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")


def has_cjk(text: Any) -> bool:
    return bool(_CJK_RE.search(str(text or "")))


def has_cyrillic(text: Any) -> bool:
    return bool(_CYRILLIC_RE.search(str(text or "")))


def has_latin(text: Any) -> bool:
    return bool(_LATIN_RE.search(str(text or "")))


def detect_language(text: Any) -> str:
    value = str(text or "")
    cyrillic = len(_CYRILLIC_RE.findall(value))
    cjk = len(_CJK_RE.findall(value))
    if cyrillic > 0 and cjk > 0:
        return "mixed"
    if cyrillic > 0:
        return "ru"
    if cjk > 0:
        return "zh"
    return "unknown"


def normalize_ru_word(word: str) -> str:
    """俄文简单词形归一（保持旧版行为，供匹配键使用）。"""
    w = str(word or "").lower().strip()
    if len(w) <= 2:
        return w
    # 高频形容词/名词词尾：игрушки → игрушка, товары → товар 等走原有规则。
    if w.endswith("ки"):
        return w[:-2] + "ка"
    if w.endswith("и") and len(w) > 3:
        return w[:-1] + "а"
    if w.endswith("ы") and len(w) > 3:
        return w[:-1]
    return w


def normalize_segment(text: Any) -> str:
    """单段归一化：小写、ё→е、连字符/下划线转空格、去括号引号、折叠空白。"""
    value = str(text or "").lower().replace("ё", "е")
    value = _PUNCT_RE.sub(" ", value)
    value = re.sub(r"[-_]+", " ", value)
    value = _SPACE_RE.sub(" ", value).strip()
    return value


def compact_segment(text: Any) -> str:
    """去掉空格的紧凑键（用于俄文词形变化/连字符差异）。"""
    value = normalize_segment(text)
    tokens = [normalize_ru_word(tok) for tok in value.split(" ") if tok]
    return "".join(tokens)


def segment_keys(text: Any) -> set[str]:
    """一段文本的全部可比对键：原归一化、空格紧凑、逐词词形归一紧凑。"""
    norm = normalize_segment(text)
    if not norm:
        return set()
    keys = {norm}
    keys.add(norm.replace(" ", ""))
    keys.add(" ".join(normalize_ru_word(tok) for tok in norm.split(" ")))
    keys.add(compact_segment(norm))
    return {key for key in keys if key}


def split_path_raw(text: Any) -> list[str]:
    """按路径分隔符拆段，保留原始大小写，去空、去重（保持原顺序）。"""
    if isinstance(text, (list, tuple)):
        parts = [str(item).strip() for item in text]
    else:
        parts = [part.strip() for part in _PATH_SPLIT_RE.split(str(text or ""))]
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        key = part.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(part)
    return out


def split_path_segments(text: Any) -> list[str]:
    """拆段并转小写（与旧 _split_path_segments 兼容）。"""
    return [part.strip().lower() for part in split_path_raw(text) if part.strip()]


def is_suspicious_brand_leaf(
    segments: list[str], brand: str = "", extra_values: tuple[str, ...] = ()
) -> bool:
    """判断最后一段是否像品牌/店铺而不是类目。

    规则（确定性、保守）：
    - 纯拉丁字母（可含数字/空格/连字符），不含中文/俄文；
    - 满足其一：与 brand 字段一致，或父级中至少有一段含中文/俄文。
    纯英文整条路径（如 ``Home > Storage > Box``）不会被误判。
    """
    if not segments:
        return False
    leaf = str(segments[-1] or "").strip()
    if not leaf:
        return False
    if has_cjk(leaf) or has_cyrillic(leaf):
        return False
    if not has_latin(leaf):
        return False
    leaf_keys = segment_keys(leaf)
    for candidate in (brand, *extra_values):
        candidate_str = str(candidate or "").strip()
        if candidate_str and leaf_keys & segment_keys(candidate_str):
            return True
    if len(segments) >= 2:
        parents = segments[:-1]
        if any(has_cjk(parent) or has_cyrillic(parent) for parent in parents):
            return True
    return False


def clean_category_path(
    raw_path: Any,
    *,
    brand: str = "",
    extra_brand_values: tuple[str, ...] = (),
) -> dict[str, Any]:
    """拆分并清洗来源类目路径，剥离尾部品牌/店铺段。"""
    segments = split_path_raw(raw_path)
    cleaned = list(segments)
    stripped: list[str] = []
    while cleaned and is_suspicious_brand_leaf(cleaned, brand, extra_brand_values):
        stripped.append(cleaned.pop())
    cleaned_path = " / ".join(cleaned)
    return {
        "rawPath": " / ".join(segments),
        "segments": segments,
        "cleanedSegments": cleaned,
        "cleanedPath": cleaned_path,
        "leaf": cleaned[-1] if cleaned else "",
        "strippedSegments": stripped,
        "brandSuspected": bool(stripped),
    }


def combine_matching_path(cleaned_segments: list[str], trusted_category: str) -> str:
    """把清洗后的来源路径与可信中文类目合并为匹配路径（去重、保序）。"""
    combined = list(cleaned_segments)
    seen = {compact_segment(part) for part in combined if compact_segment(part)}
    for part in split_path_raw(trusted_category):
        key = compact_segment(part)
        if key and key not in seen:
            seen.add(key)
            combined.append(part)
    return " / ".join(combined)


def chinese_source_display(*values: Any) -> str:
    """从来源字段中提取可展示的中文类目（只保留含中文的路径段）。"""
    for value in values:
        segments = split_path_raw(value)
        zh = [part for part in segments if has_cjk(part)]
        if zh:
            return " / ".join(zh)
    return ""
