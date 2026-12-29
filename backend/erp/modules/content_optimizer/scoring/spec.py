"""内容评级评分内核的常量、官方档位表与动作类型（唯一真源）。

真源：``docs/research/ozonAI上品助手/V2.5.9/08-云端AI模块.md`` §7「内容评级」。
文档里的口径是 JS：

    total = Math.round((media + text + other_attributes) * 10) / 10
    dG(imageCount, hasVideo)   // media       满分 45
    fG(descLen, hasRichText)   // text        满分 25
    mG(filled, total)          // attributes  满分 30
    pG(total)                  // 等级文案

改档位必须先改文档、再改本文件；引擎（engine.py）与缺口推导（gaps.py）
都只从这里取值，任何“第二套口径”都是缺陷。
"""
from __future__ import annotations

from typing import Any

RULE_VERSION = "ozon-content-rating/§7+v2-media"

# ---------------------------------------------------------------- 三模块

MODULE_KEYS: tuple[str, ...] = ("media", "text", "other_attributes")
MODULE_NAMES: dict[str, str] = {
    "media": "图片和视频",
    "text": "描述和富文本描述",
    "other_attributes": "其他属性",
}
MODULE_ORDER = MODULE_KEYS
MODULE_MAX_POINTS: dict[str, float] = {"media": 45.0, "text": 25.0, "other_attributes": 30.0}
TOTAL_MAX_POINTS = 100.0

# ---------------------------------------------------------------- 官方属性/常量

ANNOTATION_ATTRIBUTE_ID = 4191        # 简介（描述正文）
RICH_CONTENT_ATTRIBUTE_ID = 11254     # 富文本描述
VIDEO_ATTRIBUTE_IDS: tuple[int, ...] = (21841, 21845)
RECOMMENDED_IMAGES = 8
RECOMMENDED_VIDEOS = 1
MEDIA_VIDEO_BASE_POINTS = 40.0        # 官方加和口径：有视频先加 40 分
MEDIA_IMAGE_MAX_POINTS = 60.0
RICH_TEXT_BONUS = 12.5
DESCRIPTION_MIN_CHARS = 101
DESCRIPTION_LONG_CHARS = 501
TEXT_MAX_POINTS = 25.0
ATTRIBUTE_TOP_RATIO = 0.70   # 严格大于
ATTRIBUTE_MID_RATIO = 0.50   # 含边界
ATTRIBUTE_LOW_RATIO = 0.15   # 严格大于

# ---------------------------------------------------------------- 官方档位表（逐字对齐 08 文档 §7.2 / §7.6）

# media：官方加和口径 media = min(100, (hasVideo ? 40 : 0) + imageTier) * 0.45。
# imageTier：8+ 张=60，5–7 张=50，3–4 张=30，1–2 张=10，0 张=0。
# 修正前旧实现把“有视频”当成 18 分保底（3–4 张+视频仍是 18），
# 现改为与官方逐档对齐的加和：5–7+视频=40.5、3–4+视频=31.5、1–2+视频=22.5、
# 仅视频=18、无视频档位不变。
MEDIA_IMAGE_TIER_TABLE: tuple[dict[str, Any], ...] = (
    {"minImages": 8, "maxImages": None, "imagePoints": 60.0, "condition": "≥8 张"},
    {"minImages": 5, "maxImages": 7, "imagePoints": 50.0, "condition": "5–7 张"},
    {"minImages": 3, "maxImages": 4, "imagePoints": 30.0, "condition": "3–4 张"},
    {"minImages": 1, "maxImages": 2, "imagePoints": 10.0, "condition": "1–2 张"},
    {"minImages": 0, "maxImages": 0, "imagePoints": 0.0, "condition": "0 张"},
)

# 10 种（图片档 × 是否有视频）组合的完整分表，供 UI/说明直接引用。
MEDIA_TIER_TABLE: tuple[dict[str, Any], ...] = (
    {"minImages": 8, "maxImages": None, "hasVideo": True, "points": 45.0,
     "condition": "≥8 张 + 视频", "label": "图片视频齐全"},
    {"minImages": 5, "maxImages": 7, "hasVideo": True, "points": 40.5,
     "condition": "5–7 张 + 视频", "label": "图片基本够且有视频"},
    {"minImages": 3, "maxImages": 4, "hasVideo": True, "points": 31.5,
     "condition": "3–4 张 + 视频", "label": "图片偏少但有视频"},
    {"minImages": 1, "maxImages": 2, "hasVideo": True, "points": 22.5,
     "condition": "1–2 张 + 视频", "label": "图片过少但有视频"},
    {"minImages": 0, "maxImages": 0, "hasVideo": True, "points": 18.0,
     "condition": "仅视频", "label": "仅视频"},
    {"minImages": 8, "maxImages": None, "hasVideo": False, "points": 27.0,
     "condition": "≥8 张", "label": "图片充足"},
    {"minImages": 5, "maxImages": 7, "hasVideo": False, "points": 22.5,
     "condition": "5–7 张", "label": "图片基本够"},
    {"minImages": 3, "maxImages": 4, "hasVideo": False, "points": 13.5,
     "condition": "3–4 张", "label": "图片偏少"},
    {"minImages": 1, "maxImages": 2, "hasVideo": False, "points": 4.5,
     "condition": "1–2 张", "label": "图片过少"},
    {"minImages": 0, "maxImages": 0, "hasVideo": False, "points": 0.0,
     "condition": "无图片且无视频", "label": "无媒体"},
)

# text：描述长度档 + 是否有富文本。两项叠加后封顶 25（文档 Math.min(25, …)）。
TEXT_TIER_TABLE: tuple[dict[str, Any], ...] = (
    {"minChars": 101, "maxChars": 500, "hasRichText": False, "points": 25.0,
     "condition": "101–500 字符且无富内容", "label": "描述达标"},
    {"minChars": 0, "maxChars": 100, "hasRichText": True, "points": 12.5,
     "condition": "有富内容（描述不足时按富内容计 12.5）", "label": "富内容保底"},
    {"minChars": 501, "maxChars": None, "hasRichText": False, "points": 12.5,
     "condition": "≥501 字符且无富内容", "label": "描述过长"},
    {"minChars": 0, "maxChars": 100, "hasRichText": False, "points": 0.0,
     "condition": "<101 字符且无富内容", "label": "描述缺失"},
)

# attributes：已填占比 → 分（严格大于 70%；50% 含边界；15% 不含边界）。
ATTRIBUTE_TIER_TABLE: tuple[dict[str, Any], ...] = (
    {"minRatio": 0.70, "maxRatio": 1.00, "strictMin": True, "points": 30.0,
     "condition": ">70%", "label": "属性齐全"},
    {"minRatio": 0.50, "maxRatio": 0.70, "strictMin": False, "points": 15.0,
     "condition": "50%–70%", "label": "属性过半"},
    {"minRatio": 0.15, "maxRatio": 0.50, "strictMin": True, "points": 7.5,
     "condition": "15%–50%", "label": "属性偏少"},
    {"minRatio": 0.00, "maxRatio": 0.15, "strictMin": False, "points": 0.0,
     "condition": "≤15%", "label": "属性缺失"},
)

# ---------------------------------------------------------------- 等级（文档 pG）

GRADE_TABLE: tuple[dict[str, Any], ...] = (
    {"level": "low", "label": "低", "color": "#f56c6c", "minScore": None, "maxScore": 40.0},
    {"level": "basic", "label": "基础", "color": "#e6a23c", "minScore": 40.0, "maxScore": 80.0},
    {"level": "high", "label": "高", "color": "#67c23a", "minScore": 80.0, "maxScore": None},
)


def grade_for(total: float | None) -> dict[str, Any] | None:
    """总分 → 等级文案；没有分就不给等级（不伪造）。"""
    if total is None or isinstance(total, bool):
        return None
    try:
        value = float(total)
    except (TypeError, ValueError):
        return None
    for row in GRADE_TABLE:
        low, high = row["minScore"], row["maxScore"]
        if (low is None or value >= low) and (high is None or value < high):
            return {"level": row["level"], "label": row["label"], "color": row["color"]}
    return None


# ---------------------------------------------------------------- 动作类型（文档 §8.3）

ACTION_TYPES: tuple[str, ...] = (
    "generate_images",
    "generate_video",
    "ai_write_description",
    "rich_text_builder",
    "attribute_suggest",
    "translate_attributes",
    "variant_fill",
    "manual_review",
)

ACTION_LABELS: dict[str, str] = {
    "generate_images": "生成/补充商品图",
    "generate_video": "生成商品视频",
    "ai_write_description": "AI 重写描述",
    "rich_text_builder": "生成富文本描述",
    "attribute_suggest": "AI 补填属性",
    "translate_attributes": "属性翻译/本地化",
    "variant_fill": "同款变体对齐",
    "manual_review": "人工确认",
}

# 每个动作默认是否可自动执行（“可自动”≠“本轮一定做”，最终由优化开关决定）。
AUTO_ACTIONS: frozenset[str] = frozenset({
    "generate_images", "generate_video", "ai_write_description",
    "rich_text_builder", "attribute_suggest", "translate_attributes", "variant_fill",
})


def module_name(key: str) -> str:
    return MODULE_NAMES.get(key, key)


def module_max_points(key: str) -> float:
    return MODULE_MAX_POINTS.get(key, 0.0)
