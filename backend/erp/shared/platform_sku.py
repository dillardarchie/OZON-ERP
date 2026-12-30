"""Generate bounded merchant offer IDs independently of marketplace SKUs."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_OFFER_LENGTH = 50


class OfferRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["system_default", "custom_prefix", "custom_prefix_source_sku", "custom_suffix"]
    prefix: str = Field(default="", max_length=24, pattern=r"^([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]|[A-Za-z0-9])?$")
    suffix: str = Field(default="", max_length=24, pattern=r"^([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]|[A-Za-z0-9])?$")
    separator: Literal["-", "_", ".", ""] = "-"

    @model_validator(mode="after")
    def check_affix(self):
        if bool(self.prefix) != self.mode.startswith("custom_prefix") or bool(self.suffix) != (self.mode == "custom_suffix"):
            raise ValueError("请按模式填写前缀或后缀")
        return self

    def format_code(self, core, source, counter):
        if self.mode == "custom_prefix_source_sku":
            clean = re.sub(r"[^A-Za-z0-9._]+", "-", unicodedata.normalize("NFKC", source)).strip("-_.")
            core = clean or core
        head = self.prefix + self.separator if self.prefix else ""
        tail = self.separator + self.suffix if self.suffix else ""
        if counter > 1:
            tail += f"-{counter}"
        budget = MAX_OFFER_LENGTH - len(head) - len(tail)
        return head + core[:budget].rstrip("-_.") + tail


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


def ensure_platform_sku_codes(product, now=None, *, rule: OfferRule | None = None):
    """Reserve later manual codes before filling gaps. Keep now for legacy callers."""
    skus = product.get("skus") or product.get("skuList") or product.get("variants") or []
    if not isinstance(skus, list):
        return []
    reserved = set()
    for sku in skus:
        if not isinstance(sku, dict):
            continue
        if rule:
            values = {str(sku.get(key) or "").strip() for key in ("skuCode", "offerId", "offer_id")} - {""}
            if len(values) > 1 or any(len(value) > MAX_OFFER_LENGTH for value in values):
                raise ValueError("已有货号冲突或超过 50 字符，请检查变体")
            if values & reserved:
                raise ValueError("已有货号重复，请检查变体")
        reserved.add(_manual_offer(sku))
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
            custom = rule and rule.mode != "system_default"
            code = rule.format_code(base, source, 1) if custom else base
            suffix = 1
            while code in reserved or code in used:
                suffix += 1
                if custom:
                    code = rule.format_code(base, source, suffix)
                else:
                    code = base[:MAX_OFFER_LENGTH - len(str(suffix))] + str(suffix)
        used.add(code)
        sku["skuCode"] = sku["offerId"] = code
        if "offer_id" in sku:
            sku["offer_id"] = code
    product["skus"] = skus
    return skus
