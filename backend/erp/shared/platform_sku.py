"""Generate bounded merchant offer IDs independently of marketplace SKUs."""
from __future__ import annotations

import hashlib
import json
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

    def format_code(self, core, source, counter, *, token=""):
        lossy = False
        if self.mode == "custom_prefix_source_sku":
            clean = re.sub(r"[^A-Za-z0-9._]+", "-", unicodedata.normalize("NFKC", source)).strip("-_.")
            lossy = bool(clean and clean != source)
            core = clean or core
        head = self.prefix + self.separator if self.prefix else ""
        tail = self.separator + self.suffix if self.suffix else ""
        # A collision counter alone retains the legacy -2, -3 spelling.
        if token and (lossy or len(head) + len(core) + len(tail) > MAX_OFFER_LENGTH):
            tail = "-" + token + tail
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


OFFER_KEYS = ("skuCode", "offerId", "offer_id")


def is_generated(sku):
    marker = sku.get("offerProvenance")
    if not isinstance(marker, dict) or marker.get("origin") != "generated":
        return False
    # Editing any alias makes the new value manual. Never infer origin from OZ digits.
    codes = {str(sku.get(key) or "").strip() for key in OFFER_KEYS} - {""}
    return len(codes) == 1 and next(iter(codes)) == marker.get("value")


def restore_offer_provenance(saved, incoming):
    """The legacy editor rebuilds rows. Only recover marks from matching saved variants."""
    def source(row):
        return str(row.get("sourceSku") or row.get("source_sku") or row.get("sku") or "").strip()

    generated = {(source(row), _manual_offer(row)): row["offerProvenance"]
                 for row in saved or [] if isinstance(row, dict) and is_generated(row)}
    for row in incoming:
        if not isinstance(row, dict):
            continue
        row.pop("offerProvenance", None)
        for key in OFFER_KEYS:
            marker = generated.get((source(row), str(row.get(key) or "").strip()))
            if marker:
                row["offerProvenance"] = marker
                break


def valid_offer(value):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= MAX_OFFER_LENGTH
            and value.isascii() and value.isprintable())


def _variant_key(row):
    source = str(row.get('sourceSku') or row.get('source_sku') or row.get('sku') or '').strip()
    identifier = next((str(row[key]) for key in ('variantId', 'variant_id', 'skuId', 'sku_id', 'id', 'sourceId')
                       if row.get(key) not in (None, '')), '')
    traits = {key: row[key] for key in ('combo', 'attributes', 'specs', 'color', 'size', 'barcode')
              if row.get(key)}
    if traits:
        identifier = json.dumps([identifier, traits], sort_keys=True, separators=(',', ':'))
    return source, identifier


def _offer_token(product, variant, source):
    # During import the catalog ID may not exist yet. Persist the first generated value.
    identity = (product.get("id") or product.get("productId") or product.get("sourceId")
                or product.get("originalUrl") or product.get("title") or "")
    return hashlib.sha256(f"{identity}:{variant}:{source}".encode()).hexdigest()[:16]


def single_offer_id(product, rule=None):
    """Selection imports use top-level sku. Their offerId is a sourcing reference."""
    source = str(product.get("sku") or product.get("sourceSku") or "").strip()
    base = make_platform_offer_id(source or product.get("id") or "ITEM")
    token = _offer_token(product, 1, source)
    if source and not valid_offer(source):
        base = "OZ" + token
    return rule.format_code(base, source, 1, token=token) if rule else base


def prepare_store_offers(product, rule):
    """Apply rules only on a publication copy, reserving manual and unmarked legacy IDs."""
    rows = product.get("skus") or product.get("skuList") or product.get("variants") or []
    for sku in rows:
        if rule and isinstance(sku, dict) and is_generated(sku):
            for key in OFFER_KEYS:
                if key in sku:
                    sku[key] = ""
    return ensure_platform_sku_codes(product, rule=rule, strict=True)


def ensure_platform_sku_codes(product, now=None, *, rule: OfferRule | None = None, strict=False, marketplace=False):
    """Reserve later manual codes before filling gaps. Keep now for legacy callers."""
    skus = product.get("skus") or product.get("skuList") or product.get("variants") or []
    if not isinstance(skus, list):
        return []
    reserved = set()
    for sku in skus:
        if not isinstance(sku, dict):
            continue
        if strict or rule:
            values = {str(sku.get(key) or "").strip() for key in OFFER_KEYS} - {""}
            marker = sku.get("offerProvenance")
            if isinstance(marker, dict) and marker.get("origin") == "generated" and not is_generated(sku):
                values.discard(str(marker.get("value") or ""))
                sku.pop("offerProvenance", None)
                if len(values) == 1:
                    sku["skuCode"] = next(iter(values))
            if len(values) > 1 or any(not valid_offer(value) for value in values):
                raise ValueError("请修正变体货号，需一致且为可打印 ASCII，最多 50 字符")
            if values & reserved:
                raise ValueError("已有货号重复，请检查变体")
        reserved.add(_manual_offer(sku))
    used = set()
    # Allocate collision suffixes in canonical order, preserving the caller's display order.
    rows = [(_variant_key(row), row) for row in skus if isinstance(row, dict)]
    if strict:
        generated = [key for key, row in rows if not _manual_offer(row)]
        if len(set(generated)) != len(generated):
            raise ValueError('变体标识重复，请补充变体 ID、规格或独立手工货号')
    for (source, variant), sku in sorted(rows, key=lambda pair: pair[0]):
        if source and not sku.get("sourceSku"):
            sku["sourceSku"] = source
        code = _manual_offer(sku)
        if not code or code in used:
            identity = product.get("id") or product.get("productId") or product.get("sourceId") or product.get("title")
            fallback = hashlib.sha256(f"{identity}:{variant or 1}".encode()).hexdigest()[:16]
            base = make_platform_offer_id(source or sku.get("skuCode") or sku.get("offerId") or str(int(fallback, 16)))
            # Only compact sources that lose identity. Keep the legacy marketplace
            # spelling below for valid 1688 SKUs and preserve all prefilled offers.
            token = _offer_token(product, variant or 1, source)
            if source and (not valid_offer(source) or (identity and not source.isdecimal())):
                base = base[:MAX_OFFER_LENGTH - len(token) - 1] + "X" + token
            custom = rule and rule.mode != "system_default"
            code = rule.format_code(base, source, 1, token=token) if custom else base
            # Marketplace collection historically used the raw SKU as the initial offer.
            if marketplace:
                legacy = str(sku.get("sku") or source).strip()
                if valid_offer(legacy) and legacy not in reserved and legacy not in used:
                    code = legacy
            suffix = 1
            while code in reserved or code in used:
                suffix += 1
                if custom:
                    code = rule.format_code(base, source, suffix, token=token)
                else:
                    code = base[:MAX_OFFER_LENGTH - len(str(suffix))] + str(suffix)
            sku["offerProvenance"] = {"origin": "generated", "value": code}
        used.add(code)
        sku["skuCode"] = sku["offerId"] = code
        if "offer_id" in sku:
            sku["offer_id"] = code
    product["skus"] = skus
    return skus
