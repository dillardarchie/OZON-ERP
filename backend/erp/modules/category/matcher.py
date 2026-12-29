"""Ozon 类目匹配引擎（P0-2 / P1-1 修订版）。

分层、不短路（本地层无 AI，AI 只对未解决商品兜底）：
  层 1: 可信动态映射缓存（category_mappings，读取需版本/可信标记 + 双 ID 校验）
  层 2: 静态精确映射表（GENERAL_MAPPINGS，子串匹配）
  层 3: 语言感知的精确名称匹配（全路径任一段匹配 L3 / L2，父级一致性加权）
  层 4: 同义词扩展 + 关键词打分匹配（并列/分差不足不返回 medium，交给 AI/人工）
  层 5: AI 语义匹配（由调用方按 use_ai 控制；ai_service 统一通道 + 严格校验）

缓存写入不在匹配器内部发生：调用方在业务层 ``_accept_category_match`` 与
``validate_category_pair`` 通过后调用 ``cache_accepted_result``。
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from . import ai_matcher, service, sync as category_sync, textnorm

# 通用映射表（backend/data/category_mapping_general.py，纯数据文件直接复用）
from data.category_mapping_general import GENERAL_MAPPINGS, SYNONYM_MAP

# 区分度阈值：L4 第一名与第二名分差不足时视为不确定，不返回 matched
SCORE_MARGIN_THRESHOLD = 5


# ============================================================================
# 1. 语言检测与文本归一化
# ============================================================================


def _detect_language(text: str) -> str:
    return textnorm.detect_language(text)


def _normalize_ru_word(w: str) -> str:
    """俄文复数归一化（简单版）。例：газонокосилки → газонокосилка"""
    return textnorm.normalize_ru_word(w)


def _split_keywords(text: str) -> list[str]:
    """分类路径拆为关键词（含空格），用于层 4 打分。"""
    if not text:
        return []
    parts = textnorm._PATH_SPLIT_RE.split(str(text))
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        norm = textnorm.normalize_segment(part)
        if not norm:
            continue
        for token in [norm, *norm.split(" ")]:
            token = token.strip()
            if token and len(token) >= 2 and token not in seen:
                seen.add(token)
                out.append(token)
    return out


def _split_path_segments(text: str) -> list[str]:
    """分类路径拆为路径段（不拆空格），用于层 3 精确名称匹配。"""
    return textnorm.split_path_segments(text)


def _cleaned_segments(text: str, brand: str = "") -> list[str]:
    if not text:
        return []
    info = textnorm.clean_category_path(text, brand=brand)
    return [seg for seg in info["cleanedSegments"] if str(seg).strip()]


def _segment_equals(segment: str, name: str) -> tuple[bool, bool]:
    """返回 (是否匹配, 是否为仅归一化匹配)。"""
    seg_norm = textnorm.normalize_segment(segment)
    name_norm = textnorm.normalize_segment(name)
    if not seg_norm or not name_norm:
        return False, False
    if seg_norm == name_norm:
        return True, False
    if textnorm.segment_keys(seg_norm) & textnorm.segment_keys(name_norm):
        return True, True
    return False, False


# ============================================================================
# 2. 类目树扁平化
# ============================================================================


def _build_flat_categories(tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将三级嵌套树展开为列表，每个元素含 L1/L2/L3 中俄文名与归一化键。"""
    flat: list[dict[str, Any]] = []
    for l1 in tree:
        l1_zh = (l1.get("category_name_zh") or "").strip()
        l1_ru = (l1.get("category_name_ru") or "").strip().lower()
        for l2 in l1.get("children") or []:
            l2_id = l2.get("description_category_id")
            if not l2_id:
                continue
            l2_zh = (l2.get("category_name_zh") or "").strip()
            l2_ru = (l2.get("category_name_ru") or "").strip().lower()
            for l3 in l2.get("children") or []:
                type_id = l3.get("type_id")
                if not type_id:
                    continue
                l3_zh = (l3.get("type_name_zh") or "").strip()
                l3_ru = (l3.get("type_name_ru") or "").strip().lower()
                flat.append(
                    {
                        "description_category_id": l2_id,
                        "type_id": type_id,
                        "l1_name_zh": l1_zh,
                        "l1_name_ru": l1_ru,
                        "l2_name_zh": l2_zh,
                        "l2_name_ru": l2_ru,
                        "l3_name_zh": l3_zh,
                        "l3_name_ru": l3_ru,
                        "label": f"{l1_zh} / {l2_zh} / {l3_zh}",
                    }
                )
    return flat


def _parent_consistency_score(
    matched_index: int, segments: list[str], cat: dict[str, Any]
) -> float:
    """父级 L1/L2 与来源路径其他段的一致性加权分数。"""
    score = 0.0
    l1_names = [cat.get("l1_name_zh") or "", cat.get("l1_name_ru") or ""]
    l2_names = [cat.get("l2_name_zh") or "", cat.get("l2_name_ru") or ""]
    for idx, seg in enumerate(segments):
        if idx == matched_index:
            continue
        weight = 3.0 if idx < matched_index else 1.0
        if any(name and _segment_equals(seg, name)[0] for name in l2_names):
            score += 3.0 * weight
        elif any(name and _segment_equals(seg, name)[0] for name in l1_names):
            score += 2.0 * weight
    return score


# ============================================================================
# 3. 配件类排除（俄文）
# ============================================================================

_ACCESSORY_KEYWORDS_RU = {
    "для",
    "запчасть",
    "ограничитель",
    "механическая",
    "принадлежность",
    "аксессуар",
    "ремонт",
    "комплект",
}


def _is_accessory_name_ru(name: str) -> bool:
    n = name.lower()
    return any(kw in n for kw in _ACCESSORY_KEYWORDS_RU)


# ============================================================================
# 层 1: 动态映射缓存（只读；写入由业务层调用 cache_accepted_result）
# ============================================================================


def _try_cache(
    session: Session,
    source_category: str,
    source_platform: str = "",
    title: str = "",
) -> dict[str, Any] | None:
    try:
        if not str(source_category or "").strip():
            return None
        cached = service.get_mapping_cached(
            session, source_category or "", title or "", platform=source_platform or ""
        )
        if cached:
            cached["_source"] = "cache"
            cached["matched"] = True
            cached.setdefault("trusted", True)
            return cached
    except Exception as exc:
        print(f"[类目匹配] 缓存查询异常: {exc}")
    return None


def cache_accepted_result(
    session: Session,
    source_category: str,
    source_platform: str,
    result: dict[str, Any] | None,
) -> bool:
    """P0-2：仅在业务层接受 + 双 ID 校验通过后写入可信缓存。"""
    if not str(source_category or "").strip() or not result:
        return False
    if not result.get("matched"):
        return False
    confidence = str(result.get("confidence") or "low").lower()
    if confidence not in ("high", "medium"):
        return False
    desc_id = result.get("description_category_id")
    type_id = result.get("type_id")
    if desc_id in (None, "") or type_id in (None, ""):
        return False
    validation = service.validate_category_pair(session, desc_id, type_id)
    if not validation.get("valid") and validation.get("code") != "category_db_empty":
        return False
    try:
        service.set_mapping_cached(
            session, source_category, "", result, platform=source_platform or ""
        )
        return True
    except Exception as exc:
        print(f"[类目匹配] 缓存写入异常: {exc}")
        return False


def _save_to_cache(
    session: Session, source_category: str, result: dict[str, Any], source_platform: str = ""
) -> None:
    """兼容旧内部调用；实际仍走校验后的 cache_accepted_result。"""
    cache_accepted_result(session, source_category, source_platform, result)


# ============================================================================
# 层 2: 静态精确映射表
# ============================================================================


def _try_general_mappings(source_category: str) -> dict[str, Any] | None:
    """GENERAL_MAPPINGS 子串匹配，命中即返回高置信度结果。"""
    if not source_category:
        return None
    match_text = source_category.lower()
    for mapping in GENERAL_MAPPINGS:
        if not mapping.get("description_category_id") or not mapping.get("type_id"):
            continue
        for pattern in mapping.get("source_patterns", []):
            if pattern.lower() in match_text:
                return {
                    "matched": True,
                    "description_category_id": mapping["description_category_id"],
                    "type_id": mapping["type_id"],
                    "label": mapping.get("label", ""),
                    "confidence": "high",
                    "candidates": [],
                    "reason": f"命中通用类目映射: {pattern}",
                    "_source": "general",
                }
    return None


# ============================================================================
# 层 3: 语言感知的精确名称匹配
# ============================================================================


def _try_exact_name_match(
    source_category: str, flat_cats: list[dict[str, Any]], lang: str
) -> dict[str, Any] | None:
    if not source_category or not flat_cats:
        return None

    segments = _cleaned_segments(source_category)
    if not segments:
        return None
    normalized_segments = [textnorm.normalize_segment(seg) for seg in segments]
    meaningful = [seg for seg in segments if len(textnorm.normalize_segment(seg)) >= 1]
    if not meaningful:
        return None

    if lang == "ru":
        suffixes = ["_ru"]
    elif lang == "zh":
        suffixes = ["_zh"]
    else:
        suffixes = ["_ru", "_zh"]

    # === 优先级 1: L3 精确匹配（任意路径段，含俄文词形归一化）===
    exact_matches: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for seg_index, seg in enumerate(segments):
        for suffix in suffixes:
            l3_field = f"l3_name{suffix}"
            for cat in flat_cats:
                l3_name = (cat.get(l3_field) or "").strip()
                if not l3_name:
                    continue
                ok, normalized_only = _segment_equals(seg, l3_name)
                if not ok:
                    continue
                pair = (int(cat["description_category_id"]), int(cat["type_id"]))
                if pair in seen:
                    continue
                seen.add(pair)
                exact_matches.append(
                    {
                        "cat": cat,
                        "suffix": suffix,
                        "normalized_only": normalized_only,
                        "segment_index": seg_index,
                        "parent_score": _parent_consistency_score(seg_index, segments, cat),
                    }
                )

    if exact_matches:
        if len(exact_matches) > 1:
            exact_matches.sort(
                key=lambda item: (
                    -item["parent_score"],
                    -item["segment_index"],
                    0 if not item["normalized_only"] else 1,
                )
            )
        selected = None
        if len(exact_matches) == 1:
            selected = exact_matches[0]
        else:
            top = exact_matches[0]
            second = exact_matches[1]
            if top["parent_score"] > 0 and top["parent_score"] > second["parent_score"]:
                selected = top
            elif (
                top["parent_score"] > second["parent_score"] + 1
                and (top["segment_index"] > second["segment_index"] or top["parent_score"] >= 3)
            ):
                selected = top

        if selected:
            cat = selected["cat"]
            suffix = selected["suffix"]
            source_suffix = "ru_norm" if (suffix == "_ru" and selected["normalized_only"]) else suffix.lstrip("_")
            return {
                "matched": True,
                "description_category_id": cat["description_category_id"],
                "type_id": cat["type_id"],
                "label": cat["label"],
                "confidence": "high",
                "candidates": [
                    {
                        "description_category_id": cat["description_category_id"],
                        "type_id": cat["type_id"],
                        "label": cat["label"],
                        "score": round(100 + selected["parent_score"] * 5, 2),
                    }
                ],
                "reason": "L3 类目名称精确匹配",
                "_source": f"exact_l3_{source_suffix}",
            }

        candidates = [
            {
                "description_category_id": item["cat"]["description_category_id"],
                "type_id": item["cat"]["type_id"],
                "label": item["cat"]["label"],
                "score": round(100 + item["parent_score"] * 5, 2),
            }
            for item in exact_matches[:10]
        ]
        return {
            "matched": False,
            "confidence": "medium",
            "candidates": candidates,
            "reason": "存在多个同名 L3 类目，请根据完整父级路径选择",
            "_source": "ambiguous_exact_l3",
        }

    # === 优先级 2: L2 精确匹配（任意路径段）===
    for seg_index in range(len(segments) - 1, -1, -1):
        seg = segments[seg_index]
        for suffix in suffixes:
            l2_field = f"l2_name{suffix}"
            for cat in flat_cats:
                l2_name = (cat.get(l2_field) or "").strip()
                if not l2_name:
                    continue
                ok, _ = _segment_equals(seg, l2_name)
                if not ok:
                    continue
                l2_id = cat["description_category_id"]
                l3_candidates = []
                seen_types: set = set()
                for c in flat_cats:
                    if c["description_category_id"] == l2_id and c["type_id"] not in seen_types:
                        seen_types.add(c["type_id"])
                        l3_candidates.append(
                            {
                                "description_category_id": c["description_category_id"],
                                "type_id": c["type_id"],
                                "label": c["label"],
                            }
                        )
                        if len(l3_candidates) >= 10:
                            break
                parent_label = cat["label"].rsplit(" / ", 1)[0] if " / " in cat["label"] else cat["label"]
                return {
                    "matched": False,
                    "description_category_id": l2_id,
                    "label": parent_label,
                    "confidence": "medium",
                    "candidates": l3_candidates[:10],
                    "reason": "L2 类目精确匹配，请选择具体的 L3 类型",
                    "_source": f"exact_l2{suffix}",
                }

    # === 优先级 3: L3 包含匹配（排除配件类 + 比例阈值）===
    candidates_partial: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for seg_index in range(len(segments) - 1, -1, -1):
        seg = segments[seg_index]
        main_norm = textnorm.normalize_segment(seg)
        if len(main_norm) < 2:
            continue
        for suffix in suffixes:
            l3_field = f"l3_name{suffix}"
            for cat in flat_cats:
                raw_l3 = (cat.get(l3_field) or "").strip()
                if not raw_l3:
                    continue
                l3_name = textnorm.normalize_segment(raw_l3)
                if not l3_name:
                    continue
                if suffix == "_ru" and _is_accessory_name_ru(l3_name):
                    continue
                seg_in_l3 = main_norm in l3_name
                l3_in_seg = l3_name in main_norm
                if not (seg_in_l3 or l3_in_seg):
                    continue

                if seg_in_l3:
                    ratio = len(main_norm) / max(len(l3_name), 1)
                    if ratio < 0.5:
                        continue
                    score = int(60 + ratio * 30)
                else:
                    ratio = len(l3_name) / max(len(main_norm), 1)
                    if ratio < 0.4:
                        continue
                    score = int(50 + ratio * 20)

                cat_key = f"{cat['description_category_id']}_{cat['type_id']}"
                if cat_key in seen_keys:
                    continue
                seen_keys.add(cat_key)
                parent_score = _parent_consistency_score(seg_index, segments, cat)
                candidates_partial.append(
                    {
                        "description_category_id": cat["description_category_id"],
                        "type_id": cat["type_id"],
                        "label": cat["label"],
                        "score": round(score + parent_score * 3, 2),
                    }
                )
        if candidates_partial:
            break

    if candidates_partial:
        candidates_partial.sort(key=lambda x: -x["score"])
        best = candidates_partial[0]
        second_score = candidates_partial[1]["score"] if len(candidates_partial) > 1 else None
        ambiguous = second_score is not None and (best["score"] - second_score) < SCORE_MARGIN_THRESHOLD
        confidence = "high" if best["score"] >= 80 else ("medium" if best["score"] >= 60 else "low")
        if confidence == "low" or ambiguous:
            return {
                "matched": False,
                "confidence": "medium" if ambiguous else "low",
                "candidates": candidates_partial[:10],
                "reason": "L3 包含匹配存在多个相近候选，请选择具体类目"
                if ambiguous
                else "L3 包含匹配置信度低，请选择具体类目",
                "_source": "partial_l3",
            }
        return {
            "matched": True,
            "description_category_id": best["description_category_id"],
            "type_id": best["type_id"],
            "label": best["label"],
            "confidence": confidence,
            "candidates": candidates_partial[:5],
            "reason": "L3 类目名称包含匹配",
            "_source": "partial_l3",
        }

    return None


# ============================================================================
# 层 4: 同义词扩展 + 关键词打分匹配
# ============================================================================


def _try_keyword_scoring(
    source_category: str, flat_cats: list[dict[str, Any]], lang: str
) -> dict[str, Any] | None:
    if not source_category or not flat_cats:
        return None

    keywords = _split_keywords(source_category)
    if not keywords:
        return None

    expanded_keywords = list(keywords)
    if lang in ("zh", "mixed", "unknown"):
        for kw in keywords:
            if kw in SYNONYM_MAP:
                for syn in SYNONYM_MAP[kw].split():
                    syn_l = textnorm.normalize_segment(syn)
                    if syn_l and syn_l not in expanded_keywords:
                        expanded_keywords.append(syn_l)

    # 路径段也参与 L1/L2 recall（中文来源如「儿童用品/玩具」）
    path_segments = [
        textnorm.normalize_segment(seg)
        for seg in _cleaned_segments(source_category)
        if textnorm.normalize_segment(seg)
    ]

    scored: list[dict[str, Any]] = []
    for cat in flat_cats:
        l3_zh = textnorm.normalize_segment(cat.get("l3_name_zh") or "")
        l3_ru = textnorm.normalize_segment(cat.get("l3_name_ru") or "")
        l2_zh = textnorm.normalize_segment(cat.get("l2_name_zh") or "")
        l2_ru = textnorm.normalize_segment(cat.get("l2_name_ru") or "")
        l1_zh = textnorm.normalize_segment(cat.get("l1_name_zh") or "")
        l1_ru = textnorm.normalize_segment(cat.get("l1_name_ru") or "")
        l3_compact = textnorm.compact_segment(l3_zh) + " " + textnorm.compact_segment(l3_ru)

        search_text = " ".join(
            t for t in [l1_zh, l1_ru, l2_zh, l2_ru, l3_zh, l3_ru, l3_compact] if t
        )

        score = 0.0
        matched_original = 0
        matched_expanded = 0
        has_exact_l3 = False

        def _kw_in(kw: str, name: str) -> bool:
            return kw in name or textnorm.compact_segment(kw) in textnorm.compact_segment(name)

        for i, kw in enumerate(expanded_keywords):
            if len(kw) < 2:
                continue
            kw_compact = textnorm.compact_segment(kw)
            if kw not in search_text and (not kw_compact or kw_compact not in search_text):
                continue

            is_original = i < len(keywords)
            weight = 1.0 if is_original else 0.6

            if kw == l3_zh or kw == l3_ru:
                score += 25 * weight
                has_exact_l3 = True
            elif _kw_in(kw, l3_zh) or _kw_in(kw, l3_ru):
                l3_len = max(len(l3_zh), len(l3_ru))
                if l3_len > 0 and len(kw) / l3_len >= 0.5:
                    score += 12 * weight
                else:
                    score += 6 * weight
            elif kw == l2_zh or kw == l2_ru:
                score += 10 * weight
            elif _kw_in(kw, l2_zh) or _kw_in(kw, l2_ru):
                score += 5 * weight
            elif kw == l1_zh or kw == l1_ru:
                score += 4 * weight
            elif _kw_in(kw, l1_zh) or _kw_in(kw, l1_ru):
                score += 2 * weight
            else:
                score += 1 * weight

            if is_original:
                matched_original += 1
            else:
                matched_expanded += 1

        # 中文 L1/L2 路径段 recall（来源路径段显式命中父级）
        if path_segments:
            for seg in path_segments:
                if seg and (seg == l2_zh or seg == l2_ru):
                    score += 4
                elif seg and (seg == l1_zh or seg == l1_ru):
                    score += 3

        if has_exact_l3:
            score += 15
        if matched_original == len(keywords) and matched_original > 1:
            score += 10
        elif matched_original > 0 and matched_expanded > 0:
            score += 5

        if score > 0:
            cat_copy = dict(cat)
            cat_copy["score"] = round(score, 2)
            scored.append(cat_copy)

    if not scored:
        return None

    scored.sort(key=lambda x: (-x["score"], str(x["label"])))
    best = scored[0]
    second = scored[1] if len(scored) > 1 else None
    max_score = best["score"]
    margin = max_score - second["score"] if second else None
    unique_top = second is None or margin >= SCORE_MARGIN_THRESHOLD

    if max_score >= 20:
        confidence = "high"
    elif max_score >= 10:
        confidence = "medium"
    else:
        confidence = "low"

    candidates = []
    seen: set[str] = set()
    for item in scored[:10]:
        key = f"{item['description_category_id']}_{item['type_id']}"
        if key in seen:
            continue
        seen.add(key)
        candidates.append(
            {
                "description_category_id": item["description_category_id"],
                "type_id": item["type_id"],
                "label": item["label"],
                "score": item["score"],
            }
        )
        if len(candidates) >= 10:
            break

    # 并列 / 分差不足：不返回 medium+，标记 matched=False 交给 AI 或人工
    if confidence in ("high", "medium") and unique_top:
        return {
            "matched": True,
            "confidence": confidence,
            "description_category_id": best["description_category_id"],
            "type_id": best["type_id"],
            "label": best["label"],
            "candidates": candidates[:5],
            "reason": f"关键词评分匹配（得分 {max_score}，领先 {margin if margin is not None else '唯一'}）",
            "_source": "keyword",
        }

    if not unique_top:
        reason = "多个候选得分接近，需 AI 或人工确认"
    else:
        reason = "关键词打分未达到置信阈值"
    return {
        "matched": False,
        "confidence": "medium" if confidence in ("high", "medium") else "low",
        "candidates": candidates,
        "reason": reason,
        "_source": "keyword",
    }


# ============================================================================
# 层 5: AI 语义匹配（兜底）
# ============================================================================


def _try_ai_match(
    session: Session,
    source_category: str,
    tree: list[dict[str, Any]],
    title: str = "",
    description: str = "",
    images: list[str] | None = None,
    platform: str = "ozon",
) -> dict[str, Any] | None:
    try:
        return ai_matcher.ai_match_category(
            session,
            source_category=source_category,
            title=title or "",
            description=description or "",
            tree=tree,
            images=images,
            platform=platform,
        )
    except Exception as exc:
        print(f"[类目匹配] AI 匹配异常: {exc}")
        return {
            "matched": False,
            "candidates": [],
            "reason": f"AI 匹配异常: {exc}",
            "error_code": "internal_error",
            "retryable": True,
            "_source": "ai_error",
        }


# ============================================================================
# 候选合并
# ============================================================================


def _candidate_key(item: dict[str, Any]) -> str:
    return f"{item.get('description_category_id')}_{item.get('type_id')}"


def _merge_candidates(*results, max_count: int = 10) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for res in results:
        if not res:
            continue
        for c in res.get("candidates", []) or []:
            if not isinstance(c, dict):
                continue
            key = _candidate_key(c)
            if key in seen:
                continue
            seen.add(key)
            merged.append(
                {
                    "description_category_id": c.get("description_category_id"),
                    "type_id": c.get("type_id"),
                    "label": c.get("label", ""),
                    "score": c.get("score", 0),
                }
            )
            if len(merged) >= max_count:
                break
        if len(merged) >= max_count:
            break
    merged.sort(key=lambda item: -float(item.get("score") or 0))
    return merged


# ============================================================================
# 主入口
# ============================================================================


def is_accepted_match(result: dict[str, Any] | None, platform: str = "") -> bool:
    """业务层接受规则（P0-2/P1-2）：AI 仅 high 可自动写入；缓存需可信。"""
    if not isinstance(result, dict) or not result.get("matched"):
        return False
    confidence = str(result.get("confidence") or "low").lower()
    source = str(result.get("_source") or "keyword").lower()
    if confidence == "high":
        return True
    if confidence != "medium":
        return False
    if source in ("ai", "ai_text", "ai_vision", "ai_multi_signal"):
        return False
    if source == "cache":
        return bool(result.get("trusted", True))
    if str(platform or "").lower() == "ozon" and source == "keyword":
        return False
    return True


def _prepared_source(source_category: str, trusted_category: str = "", brand: str = "") -> str:
    raw = str(source_category or "")
    if not raw and not trusted_category:
        return ""
    cleaned = textnorm.clean_category_path(raw or trusted_category, brand=brand)
    if not cleaned["cleanedPath"]:
        # 全部被剥离时保留可信中文类目；否则退回原值（由后续层判定无匹配）
        return str(trusted_category or raw).strip()
    if trusted_category:
        return textnorm.combine_matching_path(cleaned["cleanedSegments"], trusted_category)
    return cleaned["cleanedPath"]


def match_category(
    session: Session,
    source_category: str,
    source_platform: str = "ozon",
    title: str = "",
    tree: list[dict[str, Any]] | None = None,
    description: str = "",
    *,
    use_ai: bool = True,
    images: list[str] | None = None,
    trusted_category: str = "",
    brand: str = "",
) -> dict[str, Any]:
    """根据采集的原始分类名称，自动匹配 Ozon 类目树中的类目。

    - 本地层（缓存/通用映射/精确/关键词）不使用 AI；
    - ``use_ai=False`` 时仅做本地匹配（供采集入库/自动任务先本地过滤）；
    - 缓存写入由调用方在业务层接受后调用 ``cache_accepted_result``。
    """
    source_raw = str(source_category or "").strip()
    prepared = _prepared_source(source_raw, trusted_category=trusted_category, brand=brand)
    if not prepared and (title or description):
        prepared = ""

    if not prepared:
        if not (title or "").strip() and not (description or "").strip():
            return {"matched": False, "candidates": [], "reason": "缺少产品类目信息", "confidence": "low", "_source": "no_match"}
        print(
            f"[类目匹配] source_category 为空，启用多信号 AI 匹配 "
            f"(title={title[:40]!r}, platform={source_platform})"
        )
        try:
            if tree is None:
                tree = category_sync.get_category_tree_bilingual(session, use_cache=True)
        except Exception as exc:
            print(f"[类目匹配] 加载类目树失败: {exc}")
            return {
                "matched": False,
                "candidates": [],
                "reason": f"加载类目树失败: {exc}",
                "confidence": "low",
                "_source": "no_match",
            }
        if not tree:
            return {
                "matched": False,
                "candidates": [],
                "reason": "类目树为空",
                "confidence": "low",
                "_source": "no_match",
            }
        if not use_ai:
            return {
                "matched": False,
                "candidates": [],
                "reason": "缺少来源类目，等待 AI 识别",
                "confidence": "low",
                "_source": "needs_ai",
                "needs_ai": True,
            }
        ai_result = _try_ai_match(
            session, "", tree, title=title, description=description,
            images=images, platform=source_platform,
        )
        if ai_result:
            ai_result.setdefault("_source", "ai_multi_signal")
            if ai_result.get("matched"):
                print(f"[类目匹配] 多信号 AI 匹配成功: {ai_result.get('label', '')}")
            return ai_result
        return {
            "matched": False,
            "candidates": [],
            "reason": "多信号 AI 匹配未找到候选",
            "confidence": "low",
            "_source": "no_match_multi_signal",
        }

    # === 层 1: 缓存查询（读取已含版本/可信标记/双 ID 校验）===
    cached = _try_cache(session, source_raw, source_platform, "")
    if cached:
        print(f"[类目匹配] 命中缓存: {cached.get('label', '')}")
        cached.setdefault("confidence", "medium")
        cached.setdefault("reason", "命中可信类目缓存")
        cached["candidates"] = cached.get("candidates") or [
            {
                "description_category_id": cached.get("description_category_id"),
                "type_id": cached.get("type_id"),
                "label": cached.get("label", ""),
                "score": 100,
            }
        ]
        return cached

    # === 层 2: 静态精确映射表 ===
    general_result = _try_general_mappings(prepared)
    if general_result and general_result.get("matched"):
        if service.pair_is_valid(
            session, general_result.get("description_category_id"), general_result.get("type_id")
        ):
            print(f"[类目匹配] 命中通用映射表: {general_result.get('label', '')}")
            return general_result

    # 加载类目树（层 3+ 需要）
    if tree is None:
        try:
            tree = category_sync.get_category_tree_bilingual(session, use_cache=True)
        except Exception as exc:
            print(f"[类目匹配] 加载类目树失败: {exc}")
            return {
                "matched": False,
                "candidates": [],
                "reason": f"加载类目树失败: {exc}",
                "confidence": "low",
                "_source": "no_match",
            }

    if not tree:
        return {
            "matched": False,
            "candidates": [],
            "reason": "类目树为空",
            "confidence": "low",
            "_source": "no_match",
        }

    flat_cats = _build_flat_categories(tree)
    if not flat_cats:
        return {
            "matched": False,
            "candidates": [],
            "reason": "类目列表为空",
            "confidence": "low",
            "_source": "no_match",
        }

    lang = _detect_language(prepared)
    print(f"[类目匹配] 源语言={lang}, platform={source_platform}, source={prepared[:60]!r}")

    # === 层 3: 语言感知的精确名称匹配 ===
    exact_result = _try_exact_name_match(prepared, flat_cats, lang)
    if (
        exact_result
        and exact_result.get("matched")
        and exact_result.get("confidence") in ("high", "medium")
    ):
        print(
            f"[类目匹配] 精确名称匹配成功: {exact_result.get('label', '')} "
            f"(置信度 {exact_result.get('confidence', '')}, 来源 {exact_result.get('_source', '')})"
        )
        return exact_result

    # === 层 4: 同义词扩展 + 关键词打分匹配 ===
    keyword_result = _try_keyword_scoring(prepared, flat_cats, lang)
    if keyword_result and keyword_result.get("matched"):
        print(
            f"[类目匹配] 关键词匹配成功: {keyword_result.get('label', '')} "
            f"(置信度 {keyword_result.get('confidence', '')})"
        )
        return keyword_result

    local_results = [exact_result, keyword_result]
    local_reason = ""
    for item in (exact_result, keyword_result):
        if item and item.get("reason"):
            local_reason = item["reason"]
            break

    # === 层 5: AI 语义匹配（兜底，仅 use_ai=True）===
    ai_result: dict[str, Any] | None = None
    if use_ai:
        print(
            f"[类目匹配] 前 4 层未成功，尝试 AI 匹配... "
            f"(附带 title={bool(title)}, description={bool(description)})"
        )
        ai_result = _try_ai_match(
            session, prepared, tree, title=title, description=description,
            images=images, platform=source_platform,
        )
        if ai_result and ai_result.get("matched"):
            merged = _merge_candidates(exact_result, keyword_result, max_count=3)
            ai_candidates = list(ai_result.get("candidates") or [])
            for c in merged:
                if not any(_candidate_key(x) == _candidate_key(c) for x in ai_candidates):
                    ai_candidates.append(c)
            ai_result["candidates"] = ai_candidates
            print(f"[类目匹配] AI 匹配成功: {ai_result.get('label', '')}")
            return ai_result

    all_candidates = _merge_candidates(*local_results, ai_result, max_count=10)

    reason = local_reason or "所有匹配层均未找到候选"
    if ai_result and ai_result.get("reason"):
        reason = ai_result["reason"]
    elif keyword_result and keyword_result.get("reason"):
        reason = keyword_result["reason"]
    elif exact_result and exact_result.get("reason"):
        reason = exact_result["reason"]

    print(f"[类目匹配] 全部未成功，返回 {len(all_candidates)} 个候选")
    result: dict[str, Any] = {
        "matched": False,
        "confidence": (ai_result or {}).get("confidence") or "low",
        "candidates": all_candidates,
        "reason": reason,
        "_source": "no_match",
    }
    if ai_result:
        for key in (
            "error_code", "retryable", "needs_review", "model",
            "prompt_version", "layer", "_source",
        ):
            if ai_result.get(key) not in (None, ""):
                result[key] = ai_result[key]
        if not result.get("_source"):
            result["_source"] = "no_match"
    if not use_ai:
        result.setdefault("needs_ai", True)
    return result
