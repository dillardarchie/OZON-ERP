"""平台 SKU 编码生成。

为 ERP SKU 行补齐唯一、字母数字格式的平台 SKU，保留合法手工值并把源 SKU 语义写入默认生成值。
"""
from __future__ import annotations

import re
import hashlib

_COLOR_KEYS = ("颜色名称", "название цвета", "color name", "商品颜色", "цвет товара", "color", "colour", "颜色")


def _clean_part(value, fallback=""):
    text = str(value or "").strip()
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"[^0-9A-Za-z\u0400-\u04FF\u4e00-\u9fff._-]+", "-", text)
    return text.strip("-_.")[:48] or fallback


def _source_platform(product):
    source = product.get("sourceName") or product.get("platform") or ""
    source = re.sub(r"分销|代理|直供|批发", "", str(source), flags=re.IGNORECASE).strip()
    return _clean_part(source)


def _sku_color(sku):
    combo = sku.get("combo") or sku.get("attributes") or {}
    if not isinstance(combo, dict):
        return ""
    for expected in _COLOR_KEYS:
        for key, value in combo.items():
            if expected in str(key).strip().lower() and str(value or "").strip():
                return _clean_part(value)
    return ""


def make_platform_offer_id(source_value, fallback="ITEM"):
    semantic = str(source_value or fallback).strip()
    safe_semantic = re.sub(r"[^A-Za-z0-9]+", "", semantic).upper()
    digest = hashlib.sha1(semantic.encode("utf-8")).hexdigest()[:8].upper()
    return f"SKU{(safe_semantic or fallback)[:30]}{digest}"


def ensure_platform_sku_codes(product, now=None):
    skus = product.get("skus") or product.get("skuList") or product.get("variants") or []
    if not isinstance(skus, list):
        return []

    used: set[str] = set()
    for index, sku in enumerate(skus, start=1):
        if not isinstance(sku, dict):
            continue
        source_sku = str(sku.get("sourceSku") or sku.get("source_sku") or sku.get("sku") or "").strip()
        if source_sku:
            sku["sourceSku"] = source_sku
        existing = str(sku.get("skuCode") or sku.get("offerId") or sku.get("offer_id") or "").strip()
        if existing and len(existing) <= 50 and existing not in used:
            platform_sku = existing
        else:
            source_semantic = source_sku or _sku_color(sku) or _source_platform(product) or str(index)
            base = make_platform_offer_id(source_semantic)
            platform_sku = base
            suffix = index
            while platform_sku in used:
                suffix_text = str(suffix)
                platform_sku = f"{base[:50 - len(suffix_text)]}{suffix_text}"
                suffix += 1

        used.add(platform_sku)
        sku["skuCode"] = platform_sku
        sku["offerId"] = platform_sku
        sku["sku"] = platform_sku

    product["skus"] = skus
    return skus
