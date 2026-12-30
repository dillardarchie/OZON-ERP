"""Resolve settings once. Never look up current bindings when replaying a task."""
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json

from ...shared.platform_sku import OfferRule, is_generated, prepare_store_offers, single_offer_id
from ..media import images
from ..template.listing import resolve


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def freeze(session, product, store_id):
    snapshot = {"version": 1, "productId": product["id"], "storeId": store_id}
    for kind in ("sku", "image", "video"):
        selection = asdict(resolve(session, store_id, kind))
        snapshot[kind] = {**selection, "hash": digest(selection["config"])}
    # Unbound global defaults historically required hosting. Freeze that decision too.
    image = snapshot["image"]
    image["apply"] = bool(image["config"]) and (image["source"] == "store" or images.has_public_hosting())
    config = snapshot["sku"]["config"]
    rule = OfferRule.model_validate(config) if config else None
    variants = prepare_store_offers(deepcopy(product), rule)
    snapshot["variants"] = variants
    if not variants:
        snapshot["singleOfferId"] = single_offer_id(product, rule)
    snapshot["warnings"] = [
        f"变体 {index} 保留手工或来源未知的历史货号"
        for index, row in enumerate(variants, 1) if isinstance(row, dict) and not is_generated(row)
    ]
    return {**snapshot, "hash": digest(snapshot)}


def verify(snapshot, product_id, store_id):
    if (not isinstance(snapshot, dict) or snapshot.get("version") != 1
            or snapshot.get("productId") != product_id or snapshot.get("storeId") != store_id
            or snapshot.get("hash") != digest({k: v for k, v in snapshot.items() if k != "hash"})):
        raise ValueError("发布快照损坏或目标不匹配，请重新创建任务")


def summary(snapshot):
    if not snapshot:
        return None
    return {key: snapshot[key] for key in ("version", "hash", "warnings") if key in snapshot}
