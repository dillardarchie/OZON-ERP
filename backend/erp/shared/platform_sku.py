"""Generate bounded merchant offer IDs independently of marketplace SKUs."""
from __future__ import annotations

import hashlib
import re

MAX_OFFER_LENGTH = 50


def make_platform_offer_id(source_value, fallback="ITEM"):
    source = str(source_value or fallback).strip()
    digits = re.sub(r"[^0-9]", "", source)
    if not digits or len(digits) > MAX_OFFER_LENGTH - 2:
        digits = str(int(hashlib.sha256(source.encode()).hexdigest()[:16], 16))
    return f"OZ{digits}"


def _manual_offer(sku):
    for field in ("skuCode", "offerId", "offer_id"):
        value = str(sku.get(field) or "").strip()
        if 0 < len(value) <= MAX_OFFER_LENGTH:
            return value
    return ""


def ensure_platform_sku_codes(product, now=None):
    """Reserve later manual codes before filling gaps. Keep now for legacy callers."""
    skus = product.get("skus") or product.get("skuList") or product.get("variants") or []
    if not isinstance(skus, list):
        return []
    reserved = {_manual_offer(sku) for sku in skus if isinstance(sku, dict)}
    used = set()
    for index, sku in enumerate(skus, start=1):
        if not isinstance(sku, dict):
            continue
        source = str(sku.get("sourceSku") or sku.get("source_sku") or sku.get("sku") or "").strip()
        if source and not sku.get("sourceSku"):
            sku["sourceSku"] = source
        code = _manual_offer(sku)
        if not code or code in used:
            identity = product.get("id") or product.get("productId") or product.get("sourceId") or product.get("title")
            fallback = hashlib.sha256(f"{identity}:{index}".encode()).hexdigest()[:16]
            base = make_platform_offer_id(source or sku.get("skuCode") or sku.get("offerId") or str(int(fallback, 16)))
            code = base
            suffix = 1
            while code in reserved or code in used:
                suffix += 1
                code = base[:MAX_OFFER_LENGTH - len(str(suffix))] + str(suffix)
        used.add(code)
        sku["skuCode"] = sku["offerId"] = code
        if "offer_id" in sku:
            sku["offer_id"] = code
    product["skus"] = skus
    return skus
