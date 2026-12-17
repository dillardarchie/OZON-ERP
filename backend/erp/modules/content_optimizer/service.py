"""content_optimizer 编排服务：体检 → 计划 → AI → 回写 → 记录。

属性建议根据 Ozon 评分缺口和可核对的商品资料生成，走属性专用接口并验证读回。
标题、描述和媒体沿用商品导入；两类写入顺序执行，防止整卡导入覆盖新属性。
写入确认与平台评分回读分开记账。
"""
from __future__ import annotations

import os
import tempfile

import json
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...shared import ozon_client
from ...shared.ozon_client import OzonAPIError
from ..online_products import reverse, service as op_service
from . import attribute_review, attributes as attribute_plan, listing_status, media_plan, product_context, rating, rich_content_ai, rule_engine, score_sync
from .models import ContentOptimizeDraft, ContentOptimizeRecord
from .scoring import adapter as scoring_adapter, contract as scoring_contract, engine as scoring_engine

VALID_FLAGS = {
    "optimizeTitle", "optimizeDescription", "optimizeAttributes",
    "optimizeRichContent", "optimizeImages", "completeImageSet", "generateVideo", "skipOptimized",
}
# 7 个内容动作开关：逐商品独立生效，组级 flags 不承载动作。
ACTION_FLAG_KEYS = frozenset(VALID_FLAGS - {"skipOptimized"})
# 组级共享策略键：可应用到每个商品，但不得扩大动作集合。
SHARED_FLAG_KEYS = frozenset({"skipOptimized", "retouchTemplateId"})


def _template_id(raw: Any) -> int:
    template = rating.positive_id(raw)
    return template if template <= 2**31 - 1 else 0


def shared_flags(raw: dict[str, Any] | None) -> dict[str, Any]:
    """只保留组级共享策略（跳过历史/模板），剥离全部内容动作键。"""
    raw = raw or {}
    flags: dict[str, Any] = {"skipOptimized": bool(raw.get("skipOptimized"))}
    if template := _template_id(raw.get("retouchTemplateId")):
        flags["retouchTemplateId"] = template
    return flags


def normalize_flags(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw or {}
    flags: dict[str, Any] = {key: bool(raw.get(key)) for key in VALID_FLAGS}
    # 普通补图或 1–3 张 AI 套图任一开启时都保留模板选择，确保套图路径也能套用指定模板。
    if (flags["optimizeImages"] or flags["completeImageSet"]) and (template := _template_id(raw.get("retouchTemplateId"))):
        flags["retouchTemplateId"] = template
    return flags


def fetch_product_data(session: Session, item: dict[str, Any]) -> dict[str, Any]:
    """拉取单商品 Ozon 数据：info + attributes + description。"""
    selected_store = attribute_plan.positive_id(item.get("storeId"))
    if not selected_store:
        raise PermissionError("在线商品未绑定有效店铺")
    client_id, api_key, _, resolved_id = op_service.get_store_info(session, selected_store)
    if not client_id or not api_key or resolved_id != selected_store:
        raise PermissionError("未配置 Ozon API 凭证")
    product_id = item.get("ozonProductId") or item.get("productId")
    if not product_id:
        raise ValueError("该商品无 Ozon 商品 ID")
    # info / attributes / description 三个接口互不依赖，并发取数：Ozon 单次 2–8s，
    # 串行会逼近 30s 超时（实测 29.8s），并发后整体压到最慢一路。
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=3) as pool:
        fut_info = pool.submit(ozon_client.get_product_info, product_id=product_id,
                               client_id=client_id, api_key=api_key)
        fut_attrs = pool.submit(ozon_client.get_product_attributes, product_id,
                                client_id=client_id, api_key=api_key)
        fut_desc = pool.submit(ozon_client.get_product_description,
                               product_id, client_id=client_id, api_key=api_key)
        info = fut_info.result() or {}
        rows = fut_attrs.result()
        try:
            description = fut_desc.result() or {}
        except OzonAPIError:
            description = {}
    if (str(info.get("id") or info.get("product_id") or "") != str(product_id)
            or not item.get("ozonOfferId") or info.get("offer_id") != item["ozonOfferId"]):
        raise ValueError("Ozon 返回的商品标识与当前店铺商品不一致")
    matches = [row for row in rows if isinstance(row, dict)
               and str(row.get("id") or row.get("product_id")) == str(product_id)
               and row.get("offer_id") == item["ozonOfferId"]]
    attr_info = matches[0] if len(matches) == 1 else {}
    attrs = attr_info.get("attributes", info.get("attributes")) or []
    return {
        "client_id": client_id, "api_key": api_key,
        "info": info, "attr_info": attr_info, "description": description,
        "attrs": attrs, "catalog_dims": _catalog_dimensions(session, item),
        "package_dims": _package_dimensions(attr_info),
    }


def _package_dimensions(attr_info: dict[str, Any]) -> dict[str, Any]:
    """Ozon 卡片自带的包裹重量/尺寸（编辑弹窗里看到的那份数据），统一换算成克/毫米。

    `/v3/product/info/list` 的 info 不带尺寸，但 `/v1/product/info/attributes` 的
    attr_info 带 weight/weight_unit/depth/width/height/dimension_unit —— 编辑器就是读它，
    优化时也必须一起喂给模型，否则模型只能看图片猜。
    """
    if not isinstance(attr_info, dict) or not attr_info:
        return {}

    def number(value: Any) -> float:
        try:
            return float(str(value).replace(",", ".").strip())
        except (TypeError, ValueError):
            return 0.0

    weight = number(attr_info.get("weight"))
    weight_unit = str(attr_info.get("weight_unit") or "g").strip().lower()
    if weight > 0 and weight_unit in {"kg", "кг", "kilogram"}:
        weight *= 1000
    unit = str(attr_info.get("dimension_unit") or "mm").strip().lower()
    factor = {"mm": 1.0, "мм": 1.0, "cm": 10.0, "см": 10.0, "m": 1000.0, "м": 1000.0,
              "in": 25.4, "inch": 25.4}.get(unit, 1.0)
    dims = {"weight_g": round(weight) if weight > 0 else 0}
    for key, field in (("length_mm", "depth"), ("width_mm", "width"), ("height_mm", "height")):
        mm = number(attr_info.get(field)) * factor
        dims[key] = round(mm, 1) if mm > 0 else 0
    return dims if any(dims.values()) else {}


def _linked_product(session: Session, item: dict[str, Any]) -> Any | None:
    """在线商品 → 采集箱商品行：只认「单 offer 已完成发布」证明出来的唯一关联。

    采集箱的 Product.offer_id/store_id 常常是空的（老数据），所以不能只按 offer 查；
    PublishRecord/PublishTask 记录了「哪个商品行发布了哪个 Ozon product_id」，
    这条链才是可信关联，且必须唯一、且商品不支持多变体，否则宁可返回 None。
    """
    from ..catalog.models import Product
    from ..publish.models import PublishRecord, PublishTask

    pid = str(item.get("ozonProductId") or item.get("productId") or "")
    store = attribute_plan.positive_id(item.get("storeId"))
    offer = str(item.get("ozonOfferId") or "")
    if not (pid and store and offer):
        return None
    rows = session.execute(
        select(Product, PublishTask).join(PublishRecord, PublishRecord.product_id == Product.id)
        .join(PublishTask, PublishTask.id == PublishRecord.publish_task_id)
        .where(PublishRecord.ozon_product_id == pid, PublishRecord.store_id == store,
               PublishRecord.platform == "ozon", PublishRecord.status == "published",
               PublishTask.store_id == store, PublishTask.platform == "ozon", PublishTask.status == "published",
               PublishTask.product_id == Product.id, Product.offer_id == offer)
        .limit(10)
    ).all()
    if len(rows) == 10:
        return None  # Truncated provenance is not unique.
    matches = {p.id: p for p, task in rows if [str(value) for value in (task.ozon_product_ids or [])] == [pid]}
    if len(matches) != 1:
        return None
    product = next(iter(matches.values()))
    if product.variants:
        return None  # Product-wide values cannot assert facts about a specific variant.
    return product


def _catalog_dimensions(session: Session, item: dict[str, Any]) -> dict[str, Any]:
    """采集箱里已录入的重量/长宽高，统一换算成克/毫米后喂给模型。

    尺寸类属性（объем/диаметр/вес/габариты）靠图片比例猜出来的是估算值，
    后台本来就录过实物尺寸时应当直接用真实值，避免模型编数字。
    """
    product = _linked_product(session, item)
    if product is None:
        # 商品库里发布成功后会回写 ozon_product_id，这条比发布记录更直接；
        # 仍要求唯一命中，避免多变体/重复行把别人的尺寸喂给模型。
        from ..catalog.models import Product

        pid = str(item.get("ozonProductId") or item.get("productId") or "")
        if not pid:
            return {}
        rows = session.execute(
            select(Product).where(Product.ozon_product_id == pid).limit(2)
        ).scalars().all()
        if len(rows) != 1:
            return {}
        product = rows[0]
    if product is None:
        return {}

    def number(value: Any) -> float:
        try:
            return float(str(value).replace(",", ".").strip())
        except (TypeError, ValueError):
            return 0.0

    weight = number(product.weight_value) or number(product.weight)
    unit = str(product.weight_unit or "g").strip().lower()
    if weight > 0 and unit in {"kg", "кг", "kilogram"}:
        weight *= 1000
    dims = {"weight_g": round(weight) if weight > 0 else 0}
    for key, field in (("length_mm", "length"), ("width_mm", "width"), ("height_mm", "height")):
        mm = number(getattr(product, field, None))
        dims[key] = round(mm, 1) if mm > 0 else 0
    return dims if any(dims.values()) else {}


def _same_product_source(session: Session, item: dict[str, Any]) -> dict[str, Any]:
    """Include collector facts only if a completed single-offer publication proves the link."""
    from ..catalog.models import Product
    from ..publish.models import PublishRecord, PublishTask

    pid = str(item.get("ozonProductId") or item.get("productId") or "")
    store = attribute_plan.positive_id(item.get("storeId"))
    offer = item.get("ozonOfferId")
    if not (pid and store and offer):
        return {}
    rows = session.execute(
        select(Product, PublishTask).join(PublishRecord, PublishRecord.product_id == Product.id)
        .join(PublishTask, PublishTask.id == PublishRecord.publish_task_id)
        .where(PublishRecord.ozon_product_id == pid, PublishRecord.store_id == store,
               PublishRecord.platform == "ozon", PublishRecord.status == "published",
               PublishTask.store_id == store, PublishTask.platform == "ozon", PublishTask.status == "published",
               PublishTask.product_id == Product.id, Product.offer_id == offer)
        .limit(10)
    ).all()
    if len(rows) == 10:
        return {}  # Truncated provenance is not unique.
    matches = {p.id: p for p, task in rows if [str(value) for value in (task.ozon_product_ids or [])] == [pid]}
    if len(matches) != 1:
        return {}
    product = next(iter(matches.values()))
    if product.variants:
        return {}  # Product-wide values cannot assert facts about a specific variant.
    return {"title": product.title, "description": product.description, "attributes": product.attributes or []}


def _previous_copy_fields(session: Session, item: dict[str, Any]) -> frozenset[str]:
    """Earlier generated copy is not independent proof of a product specification."""
    rows = session.execute(select(ContentOptimizeRecord).where(
        ContentOptimizeRecord.store_id == item.get("storeId"),
        ContentOptimizeRecord.ozon_product_id == str(item.get("ozonProductId") or item.get("productId") or ""),
        ContentOptimizeRecord.offer_id == item.get("ozonOfferId"),
        ContentOptimizeRecord.session_id != "",
    ).order_by(ContentOptimizeRecord.id.desc()).limit(20)).scalars()
    fields: set[str] = set()
    for row in rows:
        card = _platform_state(row).get("card") or {}
        if card.get("status") not in {"done", "partial", "pending_submission"}:
            continue
        names = card.get("changedCopyFields")
        if isinstance(names, list):
            fields.update(name for name in names if name in ("title", "description"))
        else:
            for name, note in (("title", "标题已改"), ("description", "描述已写")):
                if note in (row.result_note or ""):
                    fields.add(name)
    return frozenset(fields)


_GROUP_LABELS = {"media": "图片和视频", "text": "描述和富文本描述", "other_attributes": "其他属性"}


def fetch_official_rating(data: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """拿官方评级行；网络/凭据异常一律当作「没有官方评分」。"""
    credentials = {"client_id": data["client_id"], "api_key": data["api_key"]}
    sku = rating.primary_sku(data["info"], item.get("sku") or item.get("ozonProductId") or item.get("productId"))
    try:
        return rating.fetch(sku, credentials) or {}
    except (OzonAPIError, PermissionError, ValueError):
        return {}


def build_score_card(item: dict[str, Any], data: dict[str, Any], official: dict[str, Any], *,
                     info: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """官方分组 → 评分卡（含 state / gaps）；同时返回证据快照。"""
    payload = data if info is None else {**data, "info": info}
    snapshot = scoring_adapter.build_snapshot(item, payload, official or None)
    card = scoring_engine.score(snapshot)
    card.update({
        "itemId": item.get("id"),
        "offerId": item.get("ozonOfferId") or "",
        "title": (info or data["info"]).get("name") or item.get("title") or "",
        "image": item.get("image") or "",
    })
    return card, snapshot


def report_from_card(item: dict[str, Any], data: dict[str, Any], official: dict[str, Any],
                     card: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    """评分卡派生成旧 RuleCheckReport 字段（一个都不能少）+ scoreCard。"""
    media = snapshot.get("media") or {}
    text = snapshot.get("text") or {}
    attrs = snapshot.get("attributes") or {}
    modules = card.get("modules") or []
    gaps = card.get("gaps") or []
    image_row = next((row for row in gaps if row.get("code") == "media.images_min"), None)
    image_count = int(media.get("image_count") or 0)
    image_target = int(image_row.get("target") or image_count) if image_row else image_count

    improve: set[str] = set()
    for gap in gaps:
        for row in gap.get("attributes") or []:
            if isinstance(row, dict) and row.get("id") not in (None, ""):
                improve.add(str(row["id"]))
    for module in modules:
        for row in module.get("improveAttributes") or []:
            if isinstance(row, dict) and row.get("id") not in (None, ""):
                improve.add(str(row["id"]))

    groups = []
    for module in modules:
        key = str(module.get("key") or "")
        name = module.get("name") or _GROUP_LABELS.get(key, key)
        groups.append({
            "key": key, "name": name, "label": name,
            "weight": module.get("weight"), "rating": module.get("rating"),
            "points": module.get("points"),
            "conditions": [
                {"key": row.get("key"),
                 "label": row.get("description") or row.get("label") or row.get("key"),
                 "cost": row.get("cost"), "fulfilled": bool(row.get("fulfilled"))}
                for row in module.get("conditions") or []
            ],
        })

    total = card.get("total")
    media_module = next((row for row in modules if row.get("key") == "media"), None) or {}
    text_module = next((row for row in modules if row.get("key") == "text"), None) or {}
    video_done = bool(media.get("has_video")) or any(
        str(row.get("key") or "") == "video" and row.get("fulfilled")
        for row in media_module.get("conditions") or [])
    rich_done = bool(text.get("has_rich_content")) or any(
        str(row.get("key") or "") == "rich" and row.get("fulfilled")
        for row in text_module.get("conditions") or [])
    return {
        "overall": round(float(total), 1) if isinstance(total, (int, float)) else None,
        "image_count": image_count,
        "image_target": image_target,
        "image_gap": max(0, image_target - image_count),
        "annotation_length": int(rule_engine._annotation_length(data.get("info") or {}, data.get("description") or {}) or 0),
        "rich_content": rich_done,
        "video": video_done,
        "attributes_filled": int(attrs.get("required_filled") or 0),
        "attributes_total": int(attrs.get("required_total") or 0),
        "improve_attributes": sorted(
            improve, key=lambda value: (not value.isdigit(), int(value) if value.isdigit() else 0, value)),
        "suggestions": [str(gap.get("label") or gap.get("code")) for gap in gaps],
        "groups": groups,
        "scoreCard": scoring_contract.score_item(card),
        "scoreSource": "official" if card.get("source") == "official" else "unrated",
        "syncedAt": card.get("syncedAt") or snapshot.get("fetchedAt") or "",
    }


def check_one(session: Session, item: dict[str, Any], *, preview_attributes: bool = False) -> dict[str, Any]:
    """纯体检（零 AI 成本）：返回 RuleCheckReport + 商品基础信息。"""
    data = fetch_product_data(session, item)
    official = fetch_official_rating(data, item)
    card, snapshot = build_score_card(item, data, official)
    if card.get("ready"):
        report = report_from_card(item, data, official, card, snapshot)
    else:
        report = rule_engine.check_product(data["info"], data["attrs"], data["description"])
        report["scoreCard"] = scoring_contract.score_item(card)
        report["scoreSource"] = "unrated"
    if preview_attributes:
        try:
            creds = {"client_id": data["client_id"], "api_key": data["api_key"]}
            _, report["attribute_completion"] = attribute_plan.build_plan(
                data, official, creds, source=_same_product_source(session, item),
                historical_copy=_previous_copy_fields(session, item),
            )
        except (OzonAPIError, ValueError) as exc:
            report["attribute_completion"] = {"status": "unavailable", "message": str(exc), "fields": []}
    return {
        "id": item.get("id"),
        "sku": item.get("sku") or "",
        "offerId": item.get("ozonOfferId") or "",
        "title": data["info"].get("name") or item.get("title") or "",
        "image": item.get("image") or "",
        "currentScore": item.get("contentScore"),
        "report": report,
    }


def check_batch(session: Session, items: list[dict[str, Any]], *, preview_attributes: bool = False) -> list[dict[str, Any]]:
    out = []
    for item in items:
        try:
            out.append(check_one(session, item, preview_attributes=preview_attributes))
        except (OzonAPIError, PermissionError, ValueError) as exc:
            out.append({
                "id": item.get("id"), "sku": item.get("sku") or "",
                "error": str(getattr(exc, "message", exc) or exc),
            })
    return out


# ---------------------------------------------------------------- AI 补全

IMAGE_OBSERVE_PROMPT = (
    "你是 Ozon 商品属性观测员。只根据附图里确实可见的内容回报事实，不要猜测。"
    "输出严格 JSON：{\"observations\":[{\"fact\":\"<中文或俄文短语>\",\"field_hint\":\"材质|用途|安装方式|颜色|尺寸|结构\",\"image\":<图序号从1开始>}]}。"
    "图片看不到任何可确认事实时输出 {\"observations\":[]}。"
)


VISION_PICK_PROMPT = (
    "你是 Ozon 属性填单员。看图，只在图片里能明确确认时才回答。"
    "从每个属性的官方选项里挑出与图片一致的一项，只许用给定选项 id。"
    "严格输出 JSON：{\"picks\":{\"<属性id>\":[<选项id>]},\"quote\":\"<图里看到的俄文或中文依据>\"}；"
    "某个属性看不出来就不要写它；全都看不出来输出 {\"picks\":{}}。属性与选项如下：\n"
)


def _vision_picks(urls: list[str], candidates: list[dict[str, Any]]) -> dict[str, Any]:
    payload = [{"id": candidate.get("id"), "name": candidate.get("name"),
                "options": [{"id": option.get("id"), "label": option.get("value")}
                            for option in (candidate.get("official_options") or [])[:80]]}
               for candidate in candidates if candidate.get("official_options")]
    if not payload:
        return {}
    reply = _call_ai("product_optimization", VISION_PICK_PROMPT + json.dumps(payload, ensure_ascii=False),
                     {"purpose": "vision", "image_urls": urls[:4]})
    text = (reply or "").strip()
    try:
        open(os.path.join(tempfile.gettempdir(), "vision-picks-raw.txt"), "a", encoding="utf-8").write(
            "=== %d chars, candidates=%s\n%s\n" % (len(text), [p["id"] for p in payload], text[:4000]))
    except OSError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        parsed = json.loads(text[start:end + 1])
    except ValueError:
        return {}
    picks = parsed.get("picks") if isinstance(parsed, dict) else None
    quote = parsed.get("quote") if isinstance(parsed, dict) else ""
    out: dict[str, Any] = {}
    for key, value in (picks or {}).items():
        if isinstance(value, list) and value:
            out[str(key)] = {"source": "image:1", "quote": quote if isinstance(quote, str) else "",
                             "option_ids": [v for v in value if isinstance(v, (int, str))]}
    return out


def _observe_images(urls: list[str]) -> str:
    reply = _call_ai("product_optimization", IMAGE_OBSERVE_PROMPT, {"purpose": "vision", "image_urls": urls[:4]})
    text = (reply or "").strip()
    return text if text.startswith("{") else ""


def _call_ai(content_type: str, text: str, params: dict[str, Any] | None = None) -> str:
    """统一 AI 文本入口（走 purpose=text 槽位）。"""
    from ...shared import ai_service
    return ai_service.generate(content_type, text, {"purpose": "text", **(params or {})})



# ---------------------------------------------------------------- diff + 回写

def _attr_key(entry: dict[str, Any]) -> tuple[str, Any]:
    return (str(entry.get("id") or entry.get("attribute_id")), entry.get("complex_id") or entry.get("complexId") or 0)


def _attr_values_key(entry: dict[str, Any]) -> str:
    values = entry.get("values") or []
    return json.dumps([
        {
            "value": v.get("value"),
            "dictionary_value_id": v.get("dictionary_value_id"),
        }
        for v in values if isinstance(v, dict)
    ], ensure_ascii=False, sort_keys=True)


def diff_attributes(baseline: list[dict[str, Any]],
                    updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只保留与基线不同的属性项（bcserp editOnlineProduct「只改变化项」）。"""
    base_map = {_attr_key(e): _attr_values_key(e) for e in baseline if isinstance(e, dict)}
    changed = []
    for entry in updates:
        if not isinstance(entry, dict):
            continue
        key = _attr_key(entry)
        if base_map.get(key) != _attr_values_key(entry):
            changed.append(entry)
    return changed


def write_back(session: Session, item: dict[str, Any], changed_attrs: list[dict[str, Any]],
               new_title: str | None, new_description: str | None,
               additional_images: list[str] | None = None, new_video: str | None = None,
               source_gallery: list[str] | None = None, *,
               allow_rich_overwrite: bool = False,
               rich_state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Apply the selected copy/media changes to the exact current listing."""
    if not (changed_attrs or new_title or new_description or additional_images or new_video):
        return {"changed": False}

    from ..media.images import is_public_media_url

    data = fetch_product_data(session, item)
    snapshot, info = data["attr_info"], data["info"]
    expected_id = rating.positive_id(item.get("ozonProductId") or item.get("productId"))
    expected_offer = item.get("ozonOfferId")
    if not expected_id or not expected_offer or any(
        rating.positive_id(row.get("id") or row.get("product_id")) != expected_id
        or row.get("offer_id") != expected_offer for row in (snapshot, info)
    ) or not isinstance(snapshot.get("attributes"), list):
        raise ValueError("未取得同一 Ozon 商品的完整属性快照，本次未提交整卡。")

    gallery = media_plan.gallery_urls(snapshot, info)
    added: list[str] = []
    warnings: list[str] = []
    same_gallery = bool(source_gallery and set(source_gallery).issubset(gallery))
    if additional_images:
        if not same_gallery:
            warnings.append("补图参考原图已变化，保留当前图集。")
        else:
            added = [url for url in dict.fromkeys(additional_images)
                     if is_public_media_url(url) and url not in gallery][:max(0, media_plan.IMAGE_TARGET - len(gallery))]
            if not added:
                warnings.append("线上图集已达到目标或没有新的有效图片，保留当前图集。")
    if new_video:
        if _known_video(data):
            warnings.append("线上已有视频，保留原视频。")
            new_video = None
        elif not same_gallery or not is_public_media_url(new_video):
            warnings.append("视频参考原图已变化或托管链接无效，未提交视频。")
            new_video = None
    all_attrs = data["attrs"] + media_plan.complex_fields(snapshot)
    live_rich = rich_state if isinstance(rich_state, dict) else rich_content_ai.inspect_rich_content(
        info, all_attrs, data["description"])
    rich_exists = bool(live_rich.get("exists"))
    rich_fields = [attr for attr in changed_attrs if str(attr.get("id")) == "11254"]
    if rich_fields and ((rich_exists and not allow_rich_overwrite) or not same_gallery):
        warnings.append(
            ("线上已有富内容，保留原内容。" if rich_exists and not allow_rich_overwrite else "")
            + ("富内容参考原图已变化，未提交富内容。" if not same_gallery else "")
        )
        rich_fields = []
    if not (rich_fields or new_title or new_description or added or new_video):
        return {"changed": False, "mediaWarning": "；".join(part for part in warnings if part)}

    result = reverse.submit_optimizer_update(
        session, item, info, snapshot, data["description"],
        client_id=data["client_id"], api_key=data["api_key"],
        title=new_title, annotation=new_description[:6000] if new_description else None,
        rich_fields=rich_fields, gallery=gallery, added_images=added, video=new_video,
    )
    return {"changed": True, "taskId": result.get("taskId"), "ozon": result.get("ozon"),
            "addedImages": added, "beforeImageCount": len(gallery), "videoChanged": bool(new_video),
            "richChanged": bool(rich_fields), "mediaWarning": "；".join(warnings)}


def _import_outcome(rows: list[Any]) -> tuple[list[str], list[str], list[str]]:
    """把 Ozon import 结果拆成「状态 / 阻断性错误 / 提示性警告」。

    Ozon 的 `errors[]` 里混着 `level: "warning"` 与 `level: "error"`：
    前者（如属性值区间提示）不影响上架，后者表示该字段被平台拒绝。
    """
    statuses: list[str] = []
    hard: list[str] = []
    soft: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        statuses.append(str(row.get("status") or "").lower())
        for err in row.get("errors") or []:
            if not isinstance(err, dict):
                hard.append(str(err))
                continue
            level = str(err.get("level") or "").lower()
            message = str(err.get("message") or err.get("description") or err.get("code") or "").strip()
            if not message:
                continue
            name = str(err.get("attribute_name") or "").strip()
            text = f"{name}: {message}" if name else message
            (soft if level == "warning" else hard).append(text)
    return statuses, hard, soft


def confirm_import_task(task_id: str, client_id: str, api_key: str,
                       timeout_seconds: int = 24, settle_seconds: int = 5) -> dict[str, Any]:
    """Poll Ozon's asynchronous product import task and return an explicit terminal state.

    `imported` 会先于字段校验结果返回，因此进入成功态后再多等 `settle_seconds`
    收集 `level=error` 的驳回项，避免把「平台已收单但字段被拒」误判为 done。
    """
    if not task_id:
        return {"status": "failed", "note": "Ozon 未返回 import task_id。", "warnings": []}
    deadline = time.monotonic() + max(0, timeout_seconds)
    settle_deadline: float | None = None
    last: dict[str, Any] = {}
    bad = {"error", "failed", "rejected", "declined"}
    good = {"imported", "active", "completed", "processed", "updated", "success"}
    while True:
        try:
            last = ozon_client.get_import_info(task_id, client_id=client_id, api_key=api_key) or {}
        except OzonAPIError as exc:
            return {"status": "pending_submission",
                    "note": f"Ozon 已接收任务 {task_id}，查询结果失败：{exc.message}",
                    "warnings": [], "response": last}
        rows = (last.get("result") or {}).get("items") or []
        statuses, hard, soft = _import_outcome(rows)
        rejected = [status for status in statuses if status in bad]
        if rejected:
            return {"status": "failed",
                    "note": "Ozon 导入被拒绝：" + ("；".join(hard[:3]) or ", ".join(statuses)),
                    "warnings": soft[:3], "response": last}
        accepted = bool(statuses) and all(status in good for status in statuses)
        if hard:
            return {"status": "partial" if accepted else "failed",
                    "note": "Ozon 返回错误：" + "；".join(hard[:3]),
                    "warnings": soft[:3], "response": last}
        if accepted:
            if settle_deadline is None:
                settle_deadline = time.monotonic() + max(0, settle_seconds)
            if time.monotonic() >= settle_deadline:
                return {"status": "done", "note": "Ozon 已确认导入。", "warnings": soft[:3], "response": last}
        if time.monotonic() >= deadline:
            return {"status": "pending_submission",
                    "note": f"Ozon 已接收任务 {task_id}，平台尚未返回终态。",
                    "warnings": soft[:3], "response": last}
        time.sleep(min(2, max(0.1, deadline - time.monotonic())))


# ---------------------------------------------------------------- 主编排

def _product_images(info: dict[str, Any]) -> list[str]:
    """Return unique product image URLs from the Ozon info payload."""
    urls: list[str] = []
    candidates: list[Any] = []
    for key in ("primary_image", "images", "color_image", "media_files", "photos"):
        value = info.get(key) or []
        candidates.extend(value if isinstance(value, list) else [value])
    for row in candidates:
        if isinstance(row, dict):
            value = row.get("url") or row.get("file_name") or row.get("src")
        else:
            value = row
        if isinstance(value, str) and value.startswith(("http://", "https://")) and value not in urls:
            urls.append(value)
    return urls


def _known_video(data: dict[str, Any]) -> bool:
    flat = data["attrs"] + media_plan.complex_fields(data["attr_info"])
    return rule_engine._video_present(data["info"], flat)


def _result_note(report: dict[str, Any], flags: dict[str, Any],
                 done: dict[str, bool]) -> str:
    """bcserp 风格逐项完成说明。"""
    parts: list[str] = []
    if done.get("title"):
        parts.append("标题已改")
    elif flags.get("optimizeTitle"):
        parts.append("标题保持原文（AI 未产出更优结果）")
    if done.get("description"):
        parts.append("描述已写")
    elif flags.get("optimizeDescription"):
        parts.append("描述保持原文")
    if done.get("attributes"):
        parts.append("类目属性已回读确认")
    elif flags.get("optimizeAttributes"):
        parts.append("本次未确认新增类目属性")
    else:
        parts.append("类目属性未勾选")
    if report.get("image_gap") and not (flags.get("optimizeImages") or flags.get("completeImageSet")):
        parts.append("图片不足（媒体内容项未勾选）")
    if report.get("video") is False and not flags.get("generateVideo", False):
        parts.append("缺视频（媒体内容项未勾选）")
    return "；".join(parts) + "。"


def new_record(item: dict[str, Any]) -> ContentOptimizeRecord:
    return ContentOptimizeRecord(
        store_id=item.get("storeId"), sku=item.get("sku") or "",
        offer_id=item.get("ozonOfferId") or "", title=item.get("title") or "",
        ozon_product_id=str(item.get("ozonProductId") or item.get("productId") or ""),
    )


# ---------------------------------------------------------------- draft workflow

def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def rich_content_auto_write_enabled() -> bool:
    """Default-protection switch: rich content 11254 is draft-only unless explicitly enabled."""
    return _env_flag("RICH_CONTENT_AUTO_WRITE", False)


class DraftError(ValueError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _digest_json(value: Any) -> str:
    import hashlib

    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _compact_delivered(delivered: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = ("image_id", "index", "originalUrl", "thumbSha256", "thumbBytes", "sha256", "bytes", "mime", "source")
    return [{key: row.get(key) for key in keys if row.get(key) not in (None, "")} for row in delivered or []]


def _snapshot_template(session: Session, template_id: int) -> dict[str, Any]:
    template_id = int(template_id or 0)
    try:
        opts, name = media_plan.template_options(session, template_id)
    except ValueError as exc:
        return {"id": template_id, "name": "", "version": "", "config": {}, "configHash": "", "error": str(exc)}
    return {"id": template_id, "name": name, "version": name or (f"template-{template_id}" if template_id else "default"),
            "config": opts, "configHash": _digest_json(opts)}


def _rich_original_snapshot(data: dict[str, Any], rich_state: dict[str, Any], template_meta: dict[str, Any]) -> dict[str, Any]:
    info = data.get("info") or {}
    snapshot = data.get("attr_info") or {}
    attrs = list(data.get("attrs") or []) + media_plan.complex_fields(snapshot)

    def attr_values(aid: int) -> list[Any]:
        result = []
        for row in attrs:
            if isinstance(row, dict) and str(row.get("id") or row.get("attribute_id") or "") == str(aid):
                result = [v for v in (row.get("values") or []) if isinstance(v, dict)]
                break
        return json.loads(json.dumps(result, ensure_ascii=False))

    return {
        "richContent": {
            "exists": bool(rich_state.get("exists")), "valid": bool(rich_state.get("valid")),
            "status": rich_state.get("status") or "", "reason": rich_state.get("reason") or "",
            "raw": rich_state.get("raw"), "digest": rich_state.get("digest") or "",
        },
        "title": info.get("name") or "",
        "description": (data.get("description") or {}).get("description") or info.get("description") or "",
        "images": media_plan.gallery_urls(snapshot, info),
        "primaryImage": info.get("primary_image"),
        "colorImage": info.get("color_image"),
        "attributeValues": {"4191": attr_values(4191), "4195": attr_values(4195),
                            "21841": attr_values(21841), "21845": attr_values(21845)},
        "templateId": template_meta.get("id") or None,
        "templateVersion": template_meta.get("version") or "",
        "templateConfigHash": template_meta.get("configHash") or "",
    }


def _model_meta(meta: dict[str, Any] | None, model_status: dict[str, Any] | None, purpose: str,
                delivered: list[dict[str, Any]], degrade_reason: str = "", fallback_calls: int = 0) -> dict[str, Any]:
    meta = dict(meta or {})
    cfg = (model_status or {}).get(purpose) or {}
    return {
        "provider": str(meta.get("provider") or cfg.get("resolved_provider") or cfg.get("provider") or ""),
        "model": str(meta.get("model") or cfg.get("model") or ""),
        "protocol": str(meta.get("protocol") or cfg.get("api_protocol") or ""),
        "usage": meta.get("usage") if isinstance(meta.get("usage"), dict) else {},
        "maxTokens": meta.get("max_tokens"),
        "promptVersion": str(meta.get("prompt_version") or ("paired_v1" if delivered else "text_only")),
        "actualImageCount": len(delivered or []),
        "degradeReason": str(meta.get("degrade_reason") or degrade_reason or ""),
        "fallbackCalls": int(fallback_calls or 0),
    }


def _generate_rich_draft_material(session: Session, item: dict[str, Any], *, flags_raw: dict[str, Any],
                                  record: ContentOptimizeRecord | None, data: dict[str, Any] | None = None,
                                  image_filters: list[Any] | None = None, layout: str | None = None,
                                  overwrite_existing: bool = False,
                                  overwrite_requested: bool = False) -> dict[str, Any]:
    from ...shared import ai_service
    from ...shared.ai_config import get_purposes_summary
    from ..rich_content.service import RichContentError

    data = data or fetch_product_data(session, item)
    snapshot = data["attr_info"]
    info = data["info"]
    gallery = media_plan.gallery_urls(snapshot, info)
    all_attrs = list(data.get("attrs") or []) + media_plan.complex_fields(snapshot)
    rich_state = rich_content_ai.inspect_rich_content(info, all_attrs, data.get("description") or {})
    if rich_state["exists"] and rich_state["valid"] and not overwrite_existing:
        raise DraftError("线上已有有效富内容，默认锁定不覆盖；如确需覆盖请显式选择重新生成（overwriteExisting=true）。", 409)
    try:
        model_status = get_purposes_summary() if any(flags_raw.get(k) for k in ("optimizeRichContent",)) else {}
    except (RuntimeError, OSError, ValueError):
        model_status = {}
    selection = product_context.select_original_images(info, all_attrs, gallery, max_images=4)
    selected = list(selection["selected"])
    if image_filters:
        wanted = [str(value).strip() for value in image_filters if str(value).strip()]
        if wanted:
            by_key: dict[str, dict[str, Any]] = {}
            for row in selected:
                by_key[row["url"]] = row
                by_key[row["image_id"]] = row
                by_key[row["id"]] = row
                by_key[str(row["index"])] = row
            filtered: list[dict[str, Any]] = []
            bad: list[str] = []
            for key in wanted:
                row = by_key.get(key)
                if row is None:
                    bad.append(key)
                elif row not in filtered:
                    filtered.append(row)
            if bad:
                raise DraftError("imageIds 不属于当前 SKU 的有效原图集合：" + ", ".join(bad[:3]), 422)
            selected = filtered
            selection = {**selection, "selected": selected, "validCount": len(selected),
                         "manualReview": 1 <= len(selected) <= 2}
    if not selected:
        note = (selection.get("notes") or ["缺少可用商品原图，请补充清晰原图后再生成图文。"])[0]
        raise DraftError(note, 422)
    delivered: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    degrade_reason = ""
    if product_context.configured(model_status.get("vision")):
        delivery = ai_service.deliver_images([row["url"] for row in selected], limit=4,
                                             allow_remote_fallback=False, use_thumbnails=True)
        delivered = list(delivery["delivered"])
        parts = list(delivery["parts"])
        excluded = list(delivery["excluded"])
        if not delivered:
            degrade_reason = "image_delivery_failed"
    else:
        degrade_reason = "vision_not_configured"
    purpose = "vision" if delivered else "text"
    if not product_context.configured(model_status.get(purpose)):
        raise DraftError("未配置可用的文本模型（或读图模型），无法生成富内容草稿。", 422)
    source = _same_product_source(session, item)
    basis = product_context.fact_basis(data, source)
    flags = normalize_flags({**flags_raw, "optimizeRichContent": True})
    outputs = {"rich_blocks": {"minBlocks": 1, "maxBlocks": 4,
                               "format": "paired_v1" if delivered else "text_only"}}

    def build_request(active_delivered: list[dict[str, Any]]) -> dict[str, Any]:
        request = product_context.request(data, source, {}, flags, outputs, gallery)
        request["outputs"] = outputs
        request["fact_basis"] = basis
        request["product_info"]["vision_image_count"] = len(active_delivered)
        request["product_info"]["attached_images"] = [
            {"image_id": row.get("image_id"), "index": row.get("index")} for row in active_delivered
        ]
        return request

    current_delivered = list(delivered)
    current_parts = list(parts)
    used_meta: dict[str, Any] = {}
    reply: dict[str, Any] = {}
    fallback_calls = 0
    for attempt in range(2):
        request = build_request(current_delivered)
        params: dict[str, Any] = {
            "purpose": purpose if attempt == 0 else "text", "language": "ru",
            "max_tokens": 2200 if (current_delivered and attempt == 0) else 1400,
        }
        if current_delivered and attempt == 0:
            params.update({
                "image_urls": [row["originalUrl"] for row in current_delivered],
                "image_parts": current_parts, "delivered_images": current_delivered,
                "excluded_images": excluded, "output_protocol": "paired_v1",
            })
        try:
            if hasattr(ai_service, "_reset_meta"):
                ai_service._reset_meta()
            raw_text = _call_ai("product_optimization", json.dumps(request, ensure_ascii=False), params)
        except (RuntimeError, OSError, ValueError) as exc:
            raise DraftError(f"富内容模型调用失败：{exc}", 502) from exc
        if hasattr(ai_service, "consume_generation_meta"):
            meta = ai_service.consume_generation_meta()
            if isinstance(meta, dict) and meta:
                used_meta.update(meta)
        try:
            reply = product_context.parse(raw_text)
        except ValueError as exc:
            if attempt == 0 and current_delivered:
                if not product_context.configured(model_status.get("text")):
                    raise DraftError("读图模型返回无效 JSON，且未配置文本降级模型。", 502) from exc
                fallback_calls = 1
                degrade_reason = "vision_parse_failed_text_fallback"
                current_delivered = []
                current_parts = []
                purpose = "text"
                continue
            raise DraftError(f"富内容模型未返回有效 JSON：{exc}", 502) from exc
        break
    delivered = current_delivered
    parts = current_parts
    try:
        if delivered:
            parsed = product_context.parse_paired_rich_blocks(
                reply.get("rich_blocks"), delivered, basis, omitted=reply.get("omitted"))
            blocks, omitted = parsed["blocks"], parsed["omitted"]
            layout_use = layout or "chess"
        else:
            blocks = product_context.parse_text_rich_blocks(reply.get("rich_blocks"), basis)
            omitted = []
            layout_use = "text"
        document = rich_content_ai.build_paired_rich_content(blocks, delivered, meta={"layout": layout_use})
    except (ValueError, RichContentError) as exc:
        raise DraftError(f"富内容校验未通过：{exc}", 422) from exc
    meta_final = _model_meta(used_meta, model_status, purpose, delivered, degrade_reason, fallback_calls)
    template_id = rating.positive_id((flags_raw or {}).get("retouchTemplateId") or flags.get("retouchTemplateId") or 0)
    template_meta = _snapshot_template(session, template_id)
    template_block = {"id": template_meta.get("id") or None, "name": template_meta.get("name") or "",
                      "version": template_meta.get("version") or "",
                      "configHash": template_meta.get("configHash") or ""}
    original = _rich_original_snapshot(data, rich_state, template_block)
    identity = attribute_plan.identity(snapshot)
    content_hash = _digest_json(document)
    source_hash = _digest_json({
        "identity": list(identity), "gallery": gallery,
        "delivered": [row["originalUrl"] for row in delivered],
        "rich": {"exists": rich_state["exists"], "valid": rich_state["valid"], "digest": rich_state["digest"]},
        "title": original["title"], "description": original["description"],
        "template": template_block["configHash"],
    })
    validation_warnings = list(selection.get("notes") or [])
    if rich_state["exists"] and not rich_state["valid"]:
        validation_warnings.append(rich_state["reason"])
    if degrade_reason:
        validation_warnings.append(f"视觉降级：{degrade_reason}")
    if any(not block.get("image_id") for block in blocks) and delivered:
        validation_warnings.append("部分已送达图片被模型省略，未进入图文块。")
    requires_overwrite = bool(rich_state["exists"])
    payload = {
        "kind": "rich_content",
        "item": {"id": item.get("id"), "storeId": item.get("storeId"),
                 "ozonProductId": str(item.get("ozonProductId") or item.get("productId") or ""),
                 "ozonOfferId": str(item.get("ozonOfferId") or ""), "sku": str(item.get("sku") or "")},
        "identity": {"productId": identity[0], "offerId": identity[1],
                     "categoryId": identity[2], "typeId": identity[3]},
        "document": document,
        "documentVersion": document.get("version"),
        "blocks": [{key: block.get(key) for key in ("image_id", "url", "title", "text", "fact_ids", "role")
                    if block.get(key) not in (None, "")} for block in blocks],
        "omitted": omitted,
        "deliveredImages": _compact_delivered(delivered),
        "excludedImages": excluded[:20],
        "selection": {"targetCount": selection.get("targetCount", 4), "validCount": len(selected),
                      "manualReview": bool(selection.get("manualReview")),
                      "notes": selection.get("notes") or [], "skipped": selection.get("skipped") or []},
        "model": meta_final,
        "template": template_block,
        "validation": {"valid": True, "schema": "Draft7", "layout": layout_use,
                       "blockCount": len(blocks), "warnings": validation_warnings},
        "original": original,
        "diff": {
            "beforeRichDigest": rich_state.get("digest") or "",
            "afterRichDigest": media_plan.rich_digest(document),
            "changes": [{"field": "11254", "action": "replace" if rich_state["exists"] else "add",
                         "before": rich_state.get("status"), "after": "V03 paired rich content"}],
            "preserved": ["4191", "4195", "21841", "21845", "other attributes", "primary image order"],
            "summary": "仅准备修改 11254 富内容；普通描述 4191、视频字段、其它属性与主图顺序保持不变。",
        },
        "requiresExplicitOverwrite": requires_overwrite,
        "overwriteRequested": bool(overwrite_requested or overwrite_existing),
        "requestedActions": ["rich_content"],
    }
    return {"payload": payload, "source_hash": source_hash, "content_hash": content_hash,
            "meta": meta_final, "template_meta": template_block, "rich_state": rich_state,
            "document": document, "blocks": blocks, "omitted": omitted, "delivered": delivered,
            "excluded": excluded, "selection": selection, "original": original}


def _create_draft_row(session: Session, record: ContentOptimizeRecord | None, generated: dict[str, Any], *,
                      create_request_id: str = "", create_request_hash: str = "",
                      status: str = "pending_review", version: int | None = None) -> ContentOptimizeDraft:
    meta = generated["meta"]
    template = generated["template_meta"]
    if version is None:
        latest = None
        if record is not None and record.id:
            latest = session.query(ContentOptimizeDraft).filter(
                ContentOptimizeDraft.record_id == record.id).order_by(ContentOptimizeDraft.version.desc()).first()
        version = (latest.version + 1) if latest else 1
    draft = ContentOptimizeDraft(
        record_id=record.id if record is not None else None,
        version=version,
        source_hash=generated["source_hash"],
        content_hash=generated["content_hash"],
        status=status,
        payload=generated["payload"],
        template_id=(template.get("id") or None),
        template_version=template.get("version") or "",
        prompt_version=meta.get("promptVersion") or "",
        provider=meta.get("provider") or "",
        model=meta.get("model") or "",
        protocol=meta.get("protocol") or "",
        usage=meta.get("usage") or {},
        actual_image_count=int(meta.get("actualImageCount") or 0),
        degrade_reason=meta.get("degradeReason") or "",
        create_request_id=create_request_id or "",
        create_request_hash=create_request_hash or "",
    )
    session.add(draft)
    session.flush()
    return draft


def _draft_payload(draft: ContentOptimizeDraft) -> dict[str, Any]:
    payload = draft.payload
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    return payload if isinstance(payload, dict) else {}


def draft_summary(draft: ContentOptimizeDraft, *, idempotent: bool = False) -> dict[str, Any]:
    payload = _draft_payload(draft)
    result = {
        "id": draft.id, "draftId": draft.id, "recordId": draft.record_id,
        "version": draft.version, "status": draft.status,
        "sourceHash": draft.source_hash, "contentHash": draft.content_hash,
        "templateId": draft.template_id, "templateVersion": draft.template_version,
        "promptVersion": draft.prompt_version, "provider": draft.provider,
        "model": draft.model, "protocol": draft.protocol, "usage": draft.usage or {},
        "actualImageCount": draft.actual_image_count, "degradeReason": draft.degrade_reason,
        "taskId": draft.task_id or "",
        "createdAt": draft.created_at.strftime("%Y-%m-%d %H:%M:%S") if draft.created_at else "",
        "reviewedBy": draft.reviewed_by or "",
        "reviewedAt": draft.reviewed_at.strftime("%Y-%m-%d %H:%M:%S") if draft.reviewed_at else "",
        "requiresExplicitOverwrite": bool(payload.get("requiresExplicitOverwrite")),
        "canConfirm": draft.status == "pending_review",
    }
    if idempotent:
        result["idempotent"] = True
    return result


def create_rich_draft(session: Session, item_id: int, actions: Any = None, *,
                      image_ids: list[Any] | None = None, request_id: str = "",
                      overwrite_existing: bool = False, base_draft_id: int | None = None,
                      layout: str | None = None, created_by: str = "") -> dict[str, Any]:
    """POST /drafts: generate a preview-only rich content draft; never writes online."""
    item = op_service.find_by_id(session, item_id)
    if not item:
        raise DraftError("在线商品不存在。", 404)
    if isinstance(actions, dict):
        flags_raw = dict(actions)
    elif isinstance(actions, list):
        aliases = {"rich_content": "optimizeRichContent", "richContent": "optimizeRichContent",
                   "optimizeRichContent": "optimizeRichContent", "rich": "optimizeRichContent",
                   "regenerateRichContent": "regenerateRichContent",
                   "overwriteRichContent": "overwriteRichContent"}
        other = {"images", "optimizeImages", "completeImageSet", "video", "generateVideo",
                 "attributes", "optimizeAttributes", "title", "optimizeTitle",
                 "description", "optimizeDescription"}
        names = {str(value).strip() for value in actions}
        flags_raw = {aliases[name]: True for name in names if name in aliases}
        if (names & other) and not flags_raw.get("optimizeRichContent"):
            raise DraftError("首版草稿仅支持富内容（rich_content）生成，其他动作未实现。", 422)
    elif actions is None:
        flags_raw = {"optimizeRichContent": True}
    else:
        raise DraftError("actions 格式不正确。", 422)
    if not flags_raw.get("optimizeRichContent"):
        raise DraftError("至少选择一个草稿动作：首版支持 rich_content（富内容）。", 422)
    requested_overwrite = bool(overwrite_existing or flags_raw.get("regenerateRichContent")
                               or flags_raw.get("overwriteRichContent"))
    if requested_overwrite:
        flags_raw["regenerateRichContent"] = True
    overwrite_existing = requested_overwrite
    request_id = str(request_id or "").strip()
    request_hash = _digest_json({"itemId": int(item_id), "actions": flags_raw,
                                 "imageIds": list(image_ids or []), "layout": layout or "",
                                 "overwriteExisting": bool(overwrite_existing),
                                 "baseDraftId": base_draft_id or None})
    if request_id:
        existing = session.query(ContentOptimizeDraft).filter(
            ContentOptimizeDraft.create_request_id == request_id).order_by(ContentOptimizeDraft.id.desc()).first()
        if existing is not None:
            if existing.create_request_hash and existing.create_request_hash != request_hash:
                raise DraftError("requestId 已用于不同的草稿请求。", 409)
            return {**draft_summary(existing, idempotent=True), "payloadSummary": _payload_summary(existing)}
    base = None
    record: ContentOptimizeRecord | None = None
    version = None
    if base_draft_id:
        base = session.get(ContentOptimizeDraft, int(base_draft_id))
        if base is None:
            raise DraftError("基准草稿不存在。", 404)
        if base.status not in {"pending_review", "failed"}:
            raise DraftError("已确认或提交中的草稿不能继续追加版本。", 409)
        if base.record_id:
            record = session.get(ContentOptimizeRecord, base.record_id)
            if record is not None:
                version = int(base.version) + 1
    if record is None:
        record = new_record(item)
        record.status = "draft"
        record.flags = json.dumps(normalize_flags(flags_raw), ensure_ascii=False)
        record.started_at = datetime.now()
        session.add(record)
        session.flush()
        score_sync.supersede_older(session, record)
    generated = _generate_rich_draft_material(
        session, item, flags_raw=flags_raw, record=record, image_filters=image_ids,
        layout=layout, overwrite_existing=overwrite_existing,
        overwrite_requested=bool(overwrite_existing or flags_raw.get("regenerateRichContent")),
    )
    draft = _create_draft_row(session, record, generated, create_request_id=request_id,
                              create_request_hash=request_hash, version=version)
    record.status = "pending_review"
    record.result_note = "富内容草稿已生成，待人工确认后提交 Ozon；未修改线上 11254。"
    record.finished_at = datetime.now()
    record.report_after = json.dumps({
        "version": 1, "draft": {"id": draft.id, "version": draft.version, "status": draft.status,
                                "contentHash": draft.content_hash},
        "richContent": generated["payload"].get("validation"),
    }, ensure_ascii=False)
    session.commit()
    summary = draft_summary(draft)
    return {**summary, "draft": summary, "payloadSummary": _payload_summary(draft)}


def _payload_summary(draft: ContentOptimizeDraft) -> dict[str, Any]:
    payload = _draft_payload(draft)
    return {
        "kind": payload.get("kind"),
        "documentVersion": payload.get("documentVersion"),
        "blockCount": len(payload.get("blocks") or []),
        "omittedCount": len(payload.get("omitted") or []),
        "blocks": payload.get("blocks") or [],
        "deliveredImages": payload.get("deliveredImages") or [],
        "excludedImages": payload.get("excludedImages") or [],
        "validation": payload.get("validation") or {},
        "diff": payload.get("diff") or {},
        "model": payload.get("model") or {},
        "selection": payload.get("selection") or {},
        "originalRichContent": (payload.get("original") or {}).get("richContent") or {},
        "template": payload.get("template") or {},
        "requiresExplicitOverwrite": bool(payload.get("requiresExplicitOverwrite")),
    }


def get_draft_detail(session: Session, draft_id: int) -> dict[str, Any]:
    draft = session.get(ContentOptimizeDraft, int(draft_id))
    if draft is None:
        raise DraftError("草稿不存在。", 404)
    payload = _draft_payload(draft)
    summary = draft_summary(draft)
    blocker = ""
    if draft.status != "pending_review":
        if draft.status == "unknown":
            blocker = "草稿提交结果未知，系统不会自动重发；请人工查证 Ozon 任务状态。"
        elif draft.status == "failed":
            blocker = "上次提交被拒绝或提交前校验失败；核对后可重新确认生成新的提交请求。"
        else:
            blocker = f"草稿当前状态为 {draft.status}，不可再次确认提交。"
    elif payload.get("requiresExplicitOverwrite") and not payload.get("overwriteRequested"):
        blocker = "线上已有 11254 富内容（有效或无法解析），确认时需显式传 overwriteExisting=true。"
    return {
        **summary,
        "payload": payload,
        "document": payload.get("document"),
        "validation": payload.get("validation") or {},
        "preview": {
            "blocks": payload.get("blocks") or [],
            "omitted": payload.get("omitted") or [],
            "deliveredImages": payload.get("deliveredImages") or [],
            "excludedImages": payload.get("excludedImages") or [],
            "selection": payload.get("selection") or {},
            "document": payload.get("document"),
            "documentVersion": payload.get("documentVersion"),
            "model": payload.get("model") or {},
            "validation": payload.get("validation") or {},
            "diff": payload.get("diff") or {},
        },
        "diff": payload.get("diff") or {},
        "confirmBlocker": blocker,
        "confirmed": draft.status not in {"pending_review", "failed"},
    }


def _safe_confirm_result(draft: ContentOptimizeDraft, idempotent: bool = False) -> dict[str, Any]:
    stored = draft.submit_result if isinstance(draft.submit_result, dict) else {}
    result = {**stored}
    result.update({"draftId": draft.id, "version": draft.version, "contentHash": draft.content_hash,
                   "status": draft.status if draft.status != "submitting" else "submitting",
                   "taskId": draft.task_id or stored.get("taskId") or ""})
    if idempotent:
        result["idempotent"] = True
    return result


def confirm_draft(session: Session, draft_id: int, *, version: int, content_hash: str,
                  request_id: str, overwrite_existing: bool = False,
                  reviewed_by: str = "") -> dict[str, Any]:
    """Confirm a reviewed draft and perform exactly one Ozon whole-card import."""
    request_id = str(request_id or "").strip()
    if not request_id or len(request_id) > 128:
        raise DraftError("缺少有效的 requestId（1–128 字符）。", 422)
    if not isinstance(content_hash, str) or len(content_hash) != 64:
        raise DraftError("contentHash 格式不正确。", 422)
    draft = session.get(ContentOptimizeDraft, int(draft_id), with_for_update=True)
    if draft is None:
        raise DraftError("草稿不存在。", 404)
    if int(version) != int(draft.version) or content_hash != draft.content_hash:
        raise DraftError("草稿版本或内容摘要已过期，请刷新后重新确认。", 409)
    # Same requestId replay returns the original outcome (including failed/unknown); never resend.
    if draft.submit_request_id == request_id:
        return _safe_confirm_result(draft, idempotent=True)
    if draft.status in {"pending_readback", "submitted", "verified", "platform_normalized", "unknown", "submitting"}:
        if draft.status == "unknown" and draft.submit_request_id != request_id:
            raise DraftError("草稿提交结果未知，系统不会自动重发；请先人工查证 Ozon 任务状态。", 409)
        raise DraftError("草稿已提交或正在提交，不能重复提交。", 409)
    if draft.status not in {"pending_review", "failed"}:
        raise DraftError(f"草稿状态 {draft.status} 不允许确认提交。", 409)
    other = session.query(ContentOptimizeDraft).filter(
        ContentOptimizeDraft.submit_request_id == request_id,
        ContentOptimizeDraft.id != draft.id).first()
    if other is not None:
        raise DraftError("requestId 已用于其他草稿的提交。", 409)
    payload = _draft_payload(draft)
    if payload.get("kind") != "rich_content" or not isinstance(payload.get("document"), dict):
        raise DraftError("草稿缺少可确认的富内容文档。", 422)
    validation = payload.get("validation") or {}
    if not validation.get("valid"):
        raise DraftError("草稿校验未通过，不能确认提交。", 422)
    from ..rich_content.service import RichContentError, validate_rich_schema

    try:
        validate_rich_schema(payload["document"])
    except RichContentError as exc:
        raise DraftError(f"草稿文档未通过 Ozon Schema 校验：{exc}", 422) from exc
    original = payload.get("original") or {}
    original_rich = original.get("richContent") or {}
    if ((original_rich.get("exists") or payload.get("requiresExplicitOverwrite"))
            and not (overwrite_existing or payload.get("overwriteRequested"))):
        raise DraftError("线上已有 11254 富内容（有效或无法解析），默认不覆盖；请显式传 overwriteExisting=true 确认覆盖。", 409)
    item_snapshot = payload.get("item") or {}
    if not item_snapshot.get("ozonProductId") or not item_snapshot.get("ozonOfferId"):
        raise DraftError("草稿缺少商品身份快照。", 422)
    item = None
    if item_snapshot.get("id") is not None:
        item = op_service.find_by_id(session, int(item_snapshot["id"]))
    if item is None:
        item = {**item_snapshot, "ozonProductId": item_snapshot["ozonProductId"],
                "ozonOfferId": item_snapshot["ozonOfferId"]}
        item["productId"] = item_snapshot["ozonProductId"]
    else:
        # Reject a listing whose identity changed since the draft was generated.
        if (str(item.get("ozonProductId") or item.get("productId") or "") != str(item_snapshot["ozonProductId"])
                or str(item.get("ozonOfferId") or "") != str(item_snapshot["ozonOfferId"])
                or int(item.get("storeId") or 0) != int(item_snapshot.get("storeId") or 0)
                or (str(item.get("sku") or "") and str(item_snapshot.get("sku") or "")
                    and str(item.get("sku")) != str(item_snapshot.get("sku")))):
            raise DraftError("在线商品身份已变化，请重新生成草稿后再确认。", 409)
    data = fetch_product_data(session, item)
    snapshot = data["attr_info"]
    info = data["info"]
    identity = payload.get("identity") or {}
    expected_identity = (int(identity.get("productId") or 0), str(identity.get("offerId") or ""),
                         int(identity.get("categoryId") or 0), int(identity.get("typeId") or 0))
    if any(not item for item in expected_identity) or attribute_plan.identity(snapshot) != expected_identity:
        raise DraftError("线上商品身份或类目已变化，请重新生成草稿后再确认。", 409)
    live_gallery = media_plan.gallery_urls(snapshot, info)
    if live_gallery != list(original.get("images") or []):
        raise DraftError("线上源图集合或顺序已变化，请重新生成草稿后再确认。", 409)
    all_attrs = list(data.get("attrs") or []) + media_plan.complex_fields(snapshot)
    current_rich = rich_content_ai.inspect_rich_content(info, all_attrs, data.get("description") or {})
    if bool(current_rich.get("exists")) != bool(original_rich.get("exists")):
        raise DraftError("线上 11254 富内容状态已变化，请重新生成草稿后再确认。", 409)
    if original_rich.get("exists") and (current_rich.get("digest") != original_rich.get("digest")
                                        or bool(current_rich.get("valid")) != bool(original_rich.get("valid"))):
        raise DraftError("线上 11254 富内容已变化，请重新生成草稿后再确认。", 409)
    # Persist the write intent before calling Ozon; one requestId maps to one import.
    draft.status = "submitting"
    draft.submit_request_id = request_id
    draft.reviewed_by = reviewed_by or "manual"
    draft.reviewed_at = datetime.now()
    draft.submit_result = {"draftId": draft.id, "version": draft.version,
                           "contentHash": draft.content_hash, "status": "submitting", "taskId": ""}
    session.commit()
    rich_fields = [{"id": "11254", "complex_id": 0,
                    "values": [{"value": json.dumps(payload["document"], ensure_ascii=False)}]}]
    try:
        write_result = write_back(
            session, item, rich_fields, None, None,
            source_gallery=list(original.get("images") or []),
            allow_rich_overwrite=True, rich_state=current_rich,
        )
    except OzonAPIError as exc:
        definite = exc.status_code in {400, 401, 403, 404, 422, 429}
        status = "failed" if definite else "unknown"
        message = ("提交被 Ozon 拒绝：" if definite else "提交结果未知（可能超时/无回执），系统不会自动重发，请人工查证：") + exc.message
        result = {"draftId": draft.id, "version": draft.version, "contentHash": draft.content_hash,
                  "status": status, "taskId": "", "message": message, "idempotent": False}
        draft.status = status
        draft.submit_result = result
        session.commit()
        return result
    except (ValueError, PermissionError) as exc:
        message = f"提交前校验未通过，未写入 Ozon：{exc}"
        result = {"draftId": draft.id, "version": draft.version, "contentHash": draft.content_hash,
                  "status": "failed", "taskId": "", "message": message, "idempotent": False}
        draft.status = "failed"
        draft.submit_result = result
        session.commit()
        return result
    except Exception as exc:  # noqa: BLE001 - after write intent, never auto-resend
        message = f"提交结果未知（{type(exc).__name__}），系统不会自动重发，请人工查证 Ozon 状态：{str(exc)[:200]}"
        result = {"draftId": draft.id, "version": draft.version, "contentHash": draft.content_hash,
                  "status": "unknown", "taskId": "", "message": message, "idempotent": False}
        draft.status = "unknown"
        draft.submit_result = result
        session.commit()
        return result
    if not write_result.get("changed"):
        message = "提交未产生整卡变更：" + str(write_result.get("mediaWarning") or "线上状态已变化")
        result = {"draftId": draft.id, "version": draft.version, "contentHash": draft.content_hash,
                  "status": "failed", "taskId": "", "message": message, "idempotent": False}
        draft.status = "failed"
        draft.submit_result = result
        session.commit()
        return result
    task_id = str(write_result.get("taskId") or "")
    message = "富内容整卡已单次提交 Ozon，等待回读；页面与回读以任务号为准。"
    result = {"draftId": draft.id, "version": draft.version, "contentHash": draft.content_hash,
              "status": "pending_readback", "taskId": task_id, "message": message, "idempotent": False}
    draft.status = "pending_readback"
    draft.task_id = task_id
    draft.submit_result = result
    record = session.get(ContentOptimizeRecord, draft.record_id) if draft.record_id else None
    if record is None:
        record = new_record(item)
        record.flags = json.dumps({"optimizeRichContent": True}, ensure_ascii=False)
        session.add(record)
        session.flush()
        score_sync.supersede_older(session, record)
        draft.record_id = record.id
    try:
        platform = _platform_state(record)
    except Exception:  # noqa: BLE001
        platform = {}
    platform = platform if isinstance(platform, dict) and platform else {"version": 1}
    platform.update(version=1, sku=str(platform.get("sku") or record.sku or ""))
    platform["card"] = {"status": "pending_submission", "taskId": task_id, "changedCopyFields": []}
    platform["media"] = {"richContent": {
        "status": "submitted", "digest": media_plan.rich_digest(payload["document"]),
        "semantics": media_plan.rich_semantics(payload["document"]),
        "message": "富内容已提交，待 Ozon 回读。",
    }}
    platform["draft"] = {"id": draft.id, "version": draft.version,
                         "status": result["status"], "contentHash": draft.content_hash,
                         "taskId": task_id, "confirmed": True}
    record.status = "pending_submission"
    record.session_id = task_id
    record.result_note = (record.result_note or "") + " 富内容草稿已人工确认并通过整卡单次提交 Ozon，待回读。"
    record.error = ""
    record.finished_at = datetime.now()
    record.report_after = json.dumps(platform, ensure_ascii=False)
    session.commit()
    return result


class OptimizeCancelled(Exception):
    """Cooperative cancellation at a safe point before any Ozon write."""


def optimize_one(session: Session, item: dict[str, Any], flags_raw: dict[str, Any] | None,
                 record: ContentOptimizeRecord | None = None, *,
                 on_stage: Callable[[str, float | None], None] | None = None,
                 on_checkpoint: Callable[[str, float | None], None] | None = None,
                 should_cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Plan and execute one optimization, recording platform confirmations separately.

    Default protection: rich content 11254 is generated as a reviewable draft
    (``pending_review``) and is never written to Ozon unless the explicit
    ``RICH_CONTENT_AUTO_WRITE`` switch is enabled for isolated tests/release.

    ``should_cancel`` is polled only at safe points before AI generation, media
    generation and ``write_back``; once an Ozon write has started the item must
    finish so it never leaves an ambiguous half-submitted state.
    """
    flags = normalize_flags(flags_raw)
    raw_flags = dict(flags_raw or {})
    regenerate_requested = bool(raw_flags.get("regenerateRichContent") or raw_flags.get("overwriteRichContent"))
    record = record or new_record(item)
    record.flags = json.dumps(flags, ensure_ascii=False)
    record.started_at = datetime.now()
    record.status = "checking"
    session.add(record)
    session.flush()
    score_sync.supersede_older(session, record)
    # Release the write transaction before long external reads/AI calls so
    # parallel workers (and SQLite tests) do not serialize on the record row.
    session.commit()

    def _raise_if_cancelled() -> None:
        if should_cancel is None:
            return
        try:
            requested = bool(should_cancel())
        except Exception:  # noqa: BLE001 - a status probe failure must not abort work
            requested = False
        if requested:
            raise OptimizeCancelled("任务已取消，未写入 Ozon。")

    try:
        _raise_if_cancelled()
        data = fetch_product_data(session, item)
    except (OzonAPIError, PermissionError, ValueError) as exc:
        record.status = "failed"
        record.error = str(getattr(exc, "message", exc) or exc)
        record.finished_at = datetime.now()
        return {"status": "failed", "note": record.error}

    gallery = media_plan.gallery_urls(data["attr_info"], data["info"])
    credentials = {"client_id": data["client_id"], "api_key": data["api_key"]}
    sku = rating.primary_sku(data["info"], record.sku)
    try:
        ozon_rating = rating.fetch(sku, credentials)
    except OzonAPIError:
        ozon_rating = {}
    media_info = {**data["info"], "primary_image": [], "color_image": "", "images": gallery}
    all_attrs = list(data.get("attrs") or []) + media_plan.complex_fields(data["attr_info"])
    rich_state = rich_content_ai.inspect_rich_content(data["info"], all_attrs, data["description"])
    card, snapshot = build_score_card(item, data, ozon_rating, info=media_info)
    report = (report_from_card(item, data, ozon_rating, card, snapshot) if card.get("ready")
              else rule_engine.check_product(media_info, all_attrs, data["description"]))
    report["richContentState"] = {key: rich_state.get(key) for key in ("exists", "valid", "status", "reason", "digest")}
    if rich_state["valid"]:
        report["rich_content"] = True
    elif rich_state["exists"] or not report.get("rich_content"):
        report["rich_content"] = False
    record.report_before = json.dumps(report, ensure_ascii=False)
    record.rating_before = None

    def stage(name: str) -> None:
        if on_stage:
            on_stage(name, record.rating_before)
        if on_checkpoint:
            on_checkpoint(name, record.rating_before)

    record.rating_before = rating.score(ozon_rating)
    platform: dict[str, Any] = {"version": 1, "sku": str(sku) if sku else ""}
    if flags.get("optimizeAttributes"):
        platform["attributeGroup"] = {"before": rating.attribute_snapshot(ozon_rating), "status": "checking"}
        _checkpoint(record, platform)
    score_groups = {}
    if any(flags.get(k) for k in ("optimizeImages", "completeImageSet", "generateVideo")):
        score_groups["media"] = {"before": rating.group_snapshot(ozon_rating, "media"), "status": "not_written"}
    if any(flags.get(k) for k in ("optimizeTitle", "optimizeDescription", "optimizeRichContent")):
        score_groups["text"] = {"before": rating.group_snapshot(ozon_rating, "text"), "status": "not_written"}
    if score_groups:
        platform["scoreGroups"] = score_groups
        _checkpoint(record, platform)
    stage("planning")
    history_skip = flags.get("skipOptimized") and has_successful_history(session, record.sku, record.store_id)
    if history_skip and not flags.get("optimizeAttributes"):
        record.status = "skipped"
        record.result_note = "已优化过（历史记录存在），跳过。"
        record.finished_at = datetime.now()
        return {"status": "skipped", "note": record.result_note}

    suggestions = set(report.get("suggestions") or [])
    card_gaps = (report.get("scoreCard") or {}).get("gaps")

    def wants(code: str, legacy: bool) -> bool:
        """旧字段要动，或官方卡里有该可自动缺口，都动手——只增不减。"""
        if legacy:
            return True
        if card_gaps is None:
            return False
        row = next((gap for gap in card_gaps if gap.get("code") == code), None)
        if row is None:
            return False
        return bool(row.get("auto")) and not row.get("blocked")

    def gap_wants(code: str) -> bool | None:
        """只认官方卡缺口：卡片可用时以平台条件为准，卡不可用返回 None。"""
        if card_gaps is None:
            return None
        row = next((gap for gap in card_gaps if gap.get("code") == code), None)
        return bool(row and row.get("auto") and not row.get("blocked"))

    def wants_media(code: str, legacy: bool) -> bool:
        """媒体动作以官方缺口为准：卡里有条件说已满足，就不再补。"""
        decided = gap_wants(code)
        return legacy if decided is None else decided

    def wants_prefix(prefix: str, legacy: bool) -> bool:
        if legacy:
            return True
        if card_gaps is None:
            return False
        return any(gap.get("auto") and not gap.get("blocked")
                   and str(gap.get("code") or "").startswith(prefix + ".")
                   for gap in card_gaps)

    annotation_length = int(report.get("annotation_length") or 0)
    improve_ids = {str(value) for value in report.get("improve_attributes") or []}
    for key in ("text", "media"):
        group = rating.get_group(ozon_rating, key) or {}
        improve_ids.update(str(field.get("id")) for field in group.get("improve_attributes") or [] if isinstance(field, dict))
    rich_workload = bool(
        flags.get("optimizeRichContent") and gallery and (
            regenerate_requested
            or (not rich_state["valid"] and (rich_state["exists"] or wants("text.rich_content", not report.get("rich_content"))))
        )
    )
    workloads = {
        "title": flags.get("optimizeTitle"),
        "description": flags.get("optimizeDescription") and (annotation_length < 500 or bool(improve_ids & {"4191", "4195"})),
        "attributes": flags.get("optimizeAttributes") and wants_prefix("other_attributes", bool(improve_ids)),
        "rich_content": rich_workload,
    }
    if history_skip:
        # A previous title/media import says nothing about the current platform attribute gaps.
        workloads = {key: key == "attributes" for key in workloads}
    media: dict[str, Any] = {}
    if not history_skip:
        if (flags.get("optimizeImages") or flags.get("completeImageSet")) and wants_media(
                "media.images_min", bool(report.get("image_gap"))):
            media["images"] = media_plan.image_status(flags, len(gallery))
        if flags.get("generateVideo") and wants_media("media.video", not _known_video(data)):
            media["video"] = ({"status": "skipped", "message": "已有视频，保留原视频。"} if _known_video(data)
                              else {"status": "planned", "sourceCount": len(gallery)} if gallery
                              else {"status": "skipped", "message": "缺少商品原图，跳过视频。"})
        if flags.get("optimizeRichContent"):
            if not gallery:
                media["richContent"] = {"status": "skipped", "message": "缺少商品原图，跳过图文富内容。"}
            elif rich_workload:
                media["richContent"] = {
                    "status": "planned",
                    "existingRich": {"exists": rich_state["exists"], "valid": rich_state["valid"],
                                     "status": rich_state["status"], "reason": rich_state["reason"]},
                    "requiresExplicitOverwrite": bool(rich_state["exists"]),
                    "message": ("线上已有 11254 富内容，默认不自动覆盖；仅生成草稿待人工确认。"
                                if rich_state["exists"] else "将按实际送达原图生成图文富内容草稿。"),
                }
            elif rich_state["valid"]:
                media["richContent"] = {"status": "skipped",
                                        "message": "已有有效富内容，保留原内容；如需重新生成请显式选择覆盖。"}
            else:
                media["richContent"] = {"status": "skipped",
                                        "message": "已有富内容，保留原内容。" if report.get("rich_content")
                                        else "缺少商品原图，跳过图文富内容。"}
    if media:
        report["media"] = platform["media"] = media
    image_work = media.get("images", {}).get("status") == "planned"
    video_work = media.get("video", {}).get("status") == "planned"
    if not any(workloads.values()) and not (image_work or video_work):
        record.status = "skipped"
        messages = [row["message"] for row in media.values() if row.get("message")]
        record.result_note = "；".join(messages) or "所选项目无缺口，无需提交 Ozon。"
        record.finished_at = datetime.now()
        _checkpoint(record, platform)
        return {"status": "skipped", "note": record.result_note, "report": report}

    record.status = "ai_running"
    session.flush()
    title_val = data["info"].get("name") or ""
    done: dict[str, bool] = {}
    settled: set[str] = set()
    notes: list[str] = ["已有成功记录，本次仅复查并补全仍为空的属性"] if history_skip else []
    warnings: list[str] = []
    changed_attrs: list[dict[str, Any]] = []
    media_urls = gallery

    from ...shared import ai_service
    from ...shared.ai_config import get_purposes_summary

    try:
        model_status = get_purposes_summary() if any(workloads.values()) else {}
    except (RuntimeError, OSError, ValueError):
        model_status = {}
    need_vision = bool((workloads["rich_content"] or workloads["attributes"])
                       and product_context.configured(model_status.get("vision")) and media_urls)
    selection_info: dict[str, Any] = {}
    actual_delivered: list[dict[str, Any]] = []
    current_parts: list[dict[str, Any]] = []
    current_excluded: list[dict[str, Any]] = []
    degrade_reason = ""
    if need_vision:
        selection_info = product_context.select_original_images(data["info"], all_attrs, media_urls, max_images=4)
        selected_urls = [row["url"] for row in selection_info.get("selected") or []]
        if selected_urls:
            delivery = ai_service.deliver_images(selected_urls, limit=4, allow_remote_fallback=False, use_thumbnails=True)
            actual_delivered = list(delivery["delivered"])
            current_parts = list(delivery["parts"])
            current_excluded = list(delivery["excluded"])
            if not actual_delivered:
                degrade_reason = "image_delivery_failed"
        else:
            degrade_reason = "no_eligible_original_images"
    elif workloads["rich_content"] and not product_context.configured(model_status.get("vision")):
        degrade_reason = "vision_not_configured"
    rich_skip_reason = ""
    if workloads["rich_content"] and need_vision and selection_info and not selection_info.get("selected"):
        # 0 eligible original images: skip with an actionable suggestion, never fabricate blocks.
        rich_skip_reason = (selection_info.get("notes") or ["缺少可用于图文的清晰原图，请补充原图后再生成。"])[0]
        workloads["rich_content"] = False
        if "richContent" in media:
            media["richContent"] = {"status": "skipped", "message": rich_skip_reason}
        report["media"] = platform["media"] = media
        if not any(workloads.values()) and not (image_work or video_work):
            record.status = "skipped"
            record.result_note = rich_skip_reason
            record.finished_at = datetime.now()
            _checkpoint(record, platform)
            return {"status": "skipped", "note": record.result_note, "report": report}
    model_purpose = "vision" if actual_delivered else "text"
    model_ready = product_context.configured(model_status.get(model_purpose))
    source = _same_product_source(session, item) if any(workloads.values()) else {}
    need = 500 if annotation_length >= 100 else 100
    copy_outputs = {key: value for key, value, enabled in (
        ("title", {"maxChars": 200}, workloads["title"]),
        ("description", {"minChars": need}, workloads["description"]),
    ) if enabled}
    if workloads["rich_content"]:
        copy_outputs["rich_blocks"] = {"minBlocks": 1, "maxBlocks": 4,
                                       "format": "paired_v1" if actual_delivered else "text_only"}
    model_reply: dict[str, Any] = {}
    model_error = ""
    model_attempted = False
    used_meta: dict[str, Any] = {}
    fallback_calls = 0

    def _build_request(outputs: dict[str, Any], delivered_now: list[dict[str, Any]], pending: list[dict[str, Any]]) -> dict[str, Any]:
        request = product_context.request(data, source, ozon_rating, flags, outputs, media_urls)
        request["pending_attributes"] = pending
        request["sources"].update({})
        request["product_info"]["vision_image_count"] = len(delivered_now)
        request["product_info"]["attached_images"] = [
            {"image_id": row.get("image_id"), "index": row.get("index")} for row in delivered_now
        ]
        request["fact_basis"] = product_context.fact_basis(data, source)
        known = {row["id"]: row for row in request["known_facts"]}
        request["known_facts"] = list(known.values())[:120]
        return request

    def compose(plan: dict[str, Any]) -> dict[str, Any]:
        nonlocal model_reply, model_attempted, model_error, actual_delivered, current_parts
        nonlocal model_purpose, degrade_reason, used_meta, fallback_calls
        _raise_if_cancelled()
        model_attempted = True
        stage("ai")
        outputs = dict(copy_outputs)
        if plan.get("pending_attributes"):
            outputs["attributes"] = True
        pending = plan.get("pending_attributes") or []
        vision_extras = (bool(actual_delivered) and _env_flag("RICH_CONTENT_ENABLE_EXTRA_VISION", False)
                         and not os.environ.get("PYTEST_CURRENT_TEST"))
        image_note = ""
        if vision_extras and pending:
            for _attempt in range(2):
                try:
                    image_note = _observe_images([row["originalUrl"] for row in actual_delivered])
                except (RuntimeError, OSError, ValueError):
                    image_note = ""
                if image_note:
                    break
        try:
            for attempt in range(2):
                request = _build_request(outputs, actual_delivered, pending)
                if image_note:
                    request["sources"]["image_observations"] = image_note[:4000]
                params: dict[str, Any] = {
                    "purpose": model_purpose if attempt == 0 else "text", "language": "ru",
                    "max_tokens": (2200 if (actual_delivered and attempt == 0) else 1400)
                    if workloads["rich_content"] and not pending else None,
                }
                params = {k: v for k, v in params.items() if v is not None}
                if actual_delivered and attempt == 0:
                    params.update({
                        "image_urls": [row["originalUrl"] for row in actual_delivered],
                        "image_parts": current_parts, "delivered_images": actual_delivered,
                        "excluded_images": current_excluded,
                        "output_protocol": "paired_v1" if workloads["rich_content"] else None,
                    })
                try:
                    if hasattr(ai_service, "_reset_meta"):
                        ai_service._reset_meta()
                    raw_text = _call_ai("product_optimization", json.dumps(request, ensure_ascii=False), params)
                except ValueError:
                    raise
                if hasattr(ai_service, "consume_generation_meta"):
                    meta = ai_service.consume_generation_meta()
                    if isinstance(meta, dict) and meta:
                        used_meta.update(meta)
                try:
                    model_reply = product_context.parse(raw_text)
                except ValueError as exc:
                    if attempt == 0 and actual_delivered:
                        if not product_context.configured(model_status.get("text")):
                            raise ValueError("读图模型返回无效 JSON，且未配置文本降级模型") from exc
                        fallback_calls = 1
                        degrade_reason = "vision_parse_failed_text_fallback"
                        actual_delivered = []
                        current_parts = []
                        model_purpose = "text"
                        if workloads["rich_content"]:
                            outputs["rich_blocks"] = {"minBlocks": 1, "maxBlocks": 4, "format": "text_only"}
                        continue
                    raise
                break
            if vision_extras and pending and actual_delivered:
                try:
                    picks = _vision_picks([row["originalUrl"] for row in actual_delivered], pending)
                except (RuntimeError, OSError, ValueError):
                    picks = {}
                if picks:
                    merged = dict(model_reply.get("attributes") or {})
                    for key, value in picks.items():
                        merged.setdefault(key, value)
                    model_reply["attributes"] = merged
        except (RuntimeError, OSError, ValueError) as exc:
            model_error = str(exc)
            raise ValueError("商品优化模型未返回可用结果") from exc
        proposals = model_reply.get("attributes")
        if pending and not isinstance(proposals, dict):
            raise ValueError("模型未返回属性对象")
        return proposals if isinstance(proposals, dict) else {}

    new_attributes: list[dict[str, Any]] = []
    if workloads["attributes"]:
        try:
            new_attributes, attr_report = attribute_plan.build_plan(
                data, ozon_rating, credentials, source=source, propose=compose if model_ready else None,
                image_count=lambda: len(actual_delivered),
                historical_copy=_previous_copy_fields(session, item),
            )
        except (OzonAPIError, RuntimeError, ValueError) as exc:
            attr_report = {"status": "unavailable", "message": str(exc), "fields": []}
        report["attribute_completion"] = platform["attributeCompletion"] = attr_report
        if attr_report["status"] == "unavailable":
            warnings.append(f"属性补全未完成：{attr_report['message']}")
        elif attr_report["status"] == "already_max":
            settled.add("attributes")
            notes.append(attr_report["message"])
        else:
            settled.add("attributes")
            excluded = sum(f.get("status") in {"preserved", "platform_classified"} for f in attr_report["fields"])
            unresolved = len(attr_report["fields"]) - attr_report["readyCount"] - excluded
            notes.append(f"属性计划：{attr_report['readyCount']} 项可提交（其中评分缺项 {attr_report['readyRecommendedCount']} 项），"
                         f"{unresolved} 项未补，{excluded} 项线上已有或平台分类")
            if _no_attribute_candidates(platform):
                notes.append("无可写属性，本次未提交属性更新，见属性补全明细")
            if attr_report.get("message"):
                notes.append(attr_report["message"])
    if copy_outputs and not model_attempted:
        if model_ready:
            try:
                compose({})
            except ValueError:
                pass
        else:
            model_error = "未配置可用文本模型"
    if model_attempted:
        model_meta = _model_meta(used_meta, model_status, model_purpose, actual_delivered, degrade_reason, fallback_calls)
        platform["model"] = {"purpose": model_purpose, "imageCount": len(actual_delivered), **model_meta}
    if model_error:
        warnings.append(f"AI 商品优化未完成：{model_error}")

    new_title = new_description = None
    if workloads["title"] and not model_error:
        value = model_reply.get("title")
        new_title = product_context.copy_text(value, minimum=1, maximum=200, single_line=True)
        if new_title == " ".join(title_val.split()):
            new_title = None
        settled.add("title")
        done["title"] = bool(new_title)
        if value is not None and not new_title and value != title_val:
            warnings.append("AI 标题未通过俄语或长度校验，保留原文。")
    if workloads["description"] and not model_error:
        new_description = product_context.copy_text(model_reply.get("description"), minimum=need, maximum=6000)
        settled.add("description")
        done["description"] = bool(new_description)
        if not new_description:
            warnings.append(f"描述未通过俄语或长度校验（目标 ≥{need} 字符），保留原文。")

    _raise_if_cancelled()
    if image_work or video_work or workloads["rich_content"]:
        stage("media")
    try:
        new_images = media_plan.prepare_images(
            session, media["images"], gallery,
            template_id=(flags.get("retouchTemplateId")
                         or (rating.positive_id(raw_flags.get("retouchTemplateId")) if flags.get("completeImageSet") else 0)
                         or 0),
        ) if image_work else []
    except (OzonAPIError, PermissionError, RuntimeError, ValueError) as exc:
        new_images = []
        if image_work:
            media["images"].update(status="failed", message=f"图片处理失败（未影响其他动作）：{exc}")
            warnings.append(media["images"]["message"])
    if image_work and len(new_images) < media["images"]["targetCount"] - len(gallery):
        message = media["images"].get("message") or "补图未达到目标数量。"
        if message not in warnings:
            warnings.append(message)

    new_video: str | None = None
    if video_work:
        from . import video_builder
        from ..media import images as images_service
        try:
            if not images_service.has_public_hosting():
                raise video_builder.VideoBuildError("缺少公网素材托管配置。")
            new_video = video_builder.upload_video_to_ozon(video_builder.build_slideshow_video(gallery))
            media["video"].update(status="generated", message="已生成并托管 MP4。")
        except (OSError, ValueError) as exc:
            message = f"视频生成未完成：{exc}"
            media["video"].update(status="failed", message=message)
            warnings.append(message)

    rich_draft: ContentOptimizeDraft | None = None
    rich_generated: dict[str, Any] | None = None
    if workloads["rich_content"]:
        settled.add("rich_content")
        if model_error or not model_attempted:
            message = "富内容未生成：模型未返回可用结果。" + (f" {model_error}" if model_error else "")
            media["richContent"].update(status="failed", message=message)
            warnings.append(message)
        else:
            from ..rich_content.service import RichContentError

            try:
                basis = product_context.fact_basis(data, source)
                if actual_delivered:
                    parsed = product_context.parse_paired_rich_blocks(
                        model_reply.get("rich_blocks"), actual_delivered, basis, omitted=model_reply.get("omitted"))
                    rich_blocks = parsed["blocks"]
                    rich_omitted = parsed["omitted"]
                    layout_use = "chess"
                else:
                    rich_blocks = product_context.parse_text_rich_blocks(model_reply.get("rich_blocks"), basis)
                    rich_omitted = []
                    layout_use = "text"
                rich_doc = rich_content_ai.build_paired_rich_content(
                    rich_blocks, actual_delivered, meta={"layout": layout_use})
                rich_content_ok = True
            except (ValueError, RichContentError) as exc:
                rich_content_ok = False
                message = f"富内容校验未通过，未产出可确认草稿：{exc}"
                media["richContent"].update(status="failed", message=message)
                warnings.append(message)
            if rich_content_ok:
                model_meta = _model_meta(used_meta, model_status, model_purpose, actual_delivered, degrade_reason, fallback_calls)
                template_id = rating.positive_id(raw_flags.get("retouchTemplateId") or flags.get("retouchTemplateId") or 0)
                template_meta = _snapshot_template(session, template_id)
                template_block = {"id": template_meta.get("id") or None, "name": template_meta.get("name") or "",
                                  "version": template_meta.get("version") or "",
                                  "configHash": template_meta.get("configHash") or ""}
                original = _rich_original_snapshot(data, rich_state, template_block)
                identity = attribute_plan.identity(data["attr_info"])
                content_hash = _digest_json(rich_doc)
                source_hash = _digest_json({
                    "identity": list(identity), "gallery": gallery,
                    "delivered": [row["originalUrl"] for row in actual_delivered],
                    "rich": {"exists": rich_state["exists"], "valid": rich_state["valid"], "digest": rich_state["digest"]},
                    "title": original["title"], "description": original["description"],
                    "template": template_block["configHash"],
                })
                validation_warnings = list(selection_info.get("notes") or [])
                if rich_state["exists"] and not rich_state["valid"]:
                    validation_warnings.append(rich_state["reason"])
                if degrade_reason:
                    validation_warnings.append(f"视觉降级：{degrade_reason}")
                payload = {
                    "kind": "rich_content",
                    "item": {"id": item.get("id"), "storeId": item.get("storeId"),
                             "ozonProductId": str(item.get("ozonProductId") or item.get("productId") or ""),
                             "ozonOfferId": str(item.get("ozonOfferId") or ""), "sku": str(item.get("sku") or "")},
                    "identity": {"productId": identity[0], "offerId": identity[1],
                                 "categoryId": identity[2], "typeId": identity[3]},
                    "document": rich_doc, "documentVersion": rich_doc.get("version"),
                    "blocks": [{key: block.get(key) for key in ("image_id", "url", "title", "text", "fact_ids", "role")
                                if block.get(key) not in (None, "")} for block in rich_blocks],
                    "omitted": rich_omitted,
                    "deliveredImages": _compact_delivered(actual_delivered),
                    "excludedImages": current_excluded[:20],
                    "selection": {"targetCount": selection_info.get("targetCount", 4),
                                  "validCount": len(selection_info.get("selected") or []),
                                  "manualReview": bool(selection_info.get("manualReview")),
                                  "notes": selection_info.get("notes") or [],
                                  "skipped": selection_info.get("skipped") or []},
                    "model": model_meta, "template": template_block,
                    "validation": {"valid": True, "schema": "Draft7", "layout": layout_use,
                                   "blockCount": len(rich_blocks), "warnings": validation_warnings},
                    "original": original,
                    "diff": {
                        "beforeRichDigest": rich_state.get("digest") or "",
                        "afterRichDigest": media_plan.rich_digest(rich_doc),
                        "changes": [{"field": "11254", "action": "replace" if rich_state["exists"] else "add",
                                     "before": rich_state.get("status"), "after": "V03 paired rich content"}],
                        "preserved": ["4191", "4195", "21841", "21845", "other attributes", "primary image order"],
                        "summary": "仅准备修改 11254 富内容；普通描述 4191、视频字段、其它属性与主图顺序保持不变。",
                    },
                    "requiresExplicitOverwrite": bool(rich_state["exists"]),
                    "overwriteRequested": bool(regenerate_requested),
                    "requestedActions": ["rich_content"],
                }
                rich_generated = {
                    "payload": payload, "source_hash": source_hash, "content_hash": content_hash,
                    "meta": model_meta, "template_meta": template_block, "rich_state": rich_state,
                    "document": rich_doc, "blocks": rich_blocks, "omitted": rich_omitted,
                    "delivered": actual_delivered, "excluded": current_excluded,
                    "selection": selection_info, "original": original,
                }
                direct_write = (rich_content_auto_write_enabled()
                                and (not rich_state["exists"] or regenerate_requested))
                if direct_write:
                    changed_attrs.extend(rich_content_ai.sync_rich_content([], rich_doc))
                    media["richContent"].update(
                        status="generated", digest=media_plan.rich_digest(rich_doc),
                        semantics=media_plan.rich_semantics(rich_doc),
                        actualImageCount=len(actual_delivered), model=model_meta,
                        message="已使用商品原图生成图文富内容。")
                else:
                    rich_draft = _create_draft_row(session, record, rich_generated)
                    direct_status = "pending_review"
                    media["richContent"].update(
                        status=direct_status, draftId=rich_draft.id, draftVersion=rich_draft.version,
                        contentHash=rich_draft.content_hash, digest=media_plan.rich_digest(rich_doc),
                        semantics=media_plan.rich_semantics(rich_doc),
                        actualImageCount=len(actual_delivered), model=model_meta,
                        requiresExplicitOverwrite=bool(rich_state["exists"]),
                        message=("富内容草稿已生成（待人工确认后提交），默认未写入线上 11254。"
                                 if not rich_state["exists"] else
                                 "线上已有 11254 富内容，默认保留；已生成待确认草稿，需显式确认覆盖。"))
                    platform["draft"] = {"id": rich_draft.id, "version": rich_draft.version,
                                         "status": direct_status, "contentHash": rich_draft.content_hash}
                    notes.append(f"富内容草稿 #{rich_draft.id} v{rich_draft.version} 待人工确认（默认不写线上 11254）")
                if degrade_reason:
                    notes.append(f"富内容使用文本降级/降级原因：{degrade_reason}")
                if selection_info.get("notes"):
                    notes.extend(str(value) for value in selection_info["notes"][:2])

    _checkpoint(record, platform)
    # 7) Whole-card changes precede scoped attribute writes; never run them concurrently.
    _raise_if_cancelled()
    stage("submitting")
    record.status = "writing"
    session.flush()
    try:
        write_result = write_back(session, item, changed_attrs, new_title, new_description,
                                  additional_images=new_images, new_video=new_video, source_gallery=gallery,
                                  allow_rich_overwrite=bool(regenerate_requested and rich_content_auto_write_enabled()))
    except (OzonAPIError, PermissionError, ValueError) as exc:
        record.status = "failed"
        record.error = f"回写失败: {getattr(exc, 'message', exc) or exc}"
        record.finished_at = datetime.now()
        for media_item in media.values():
            if media_item["status"] == "generated":
                media_item.update(status="failed", message="已生成，回写未确认：" + record.error)
        _checkpoint(record, platform)
        return {"status": "failed", "note": record.error, "report": report}

    if added := write_result.get("addedImages"):
        media["images"].update(status="submitted", submittedCount=len(added), submittedUrls=added,
                               beforeSubmitCount=write_result["beforeImageCount"], message=f"补图 {len(added)} 张已提交，待 Ozon 回读。")
    if write_result.get("videoChanged"):
        media["video"].update(status="submitted", submittedUrl=new_video, message="视频已提交，待 Ozon 回读。")
    if write_result.get("richChanged"):
        media["richContent"].update(status="submitted", message="富内容已提交，待 Ozon 回读。")
    for media_item in media.values():
        if media_item["status"] == "generated":
            media_item.update(status="not_submitted", message="已生成但未回写，线上已有内容或原始素材已变化。")
    if write_result.get("mediaWarning"):
        notes.append(write_result["mediaWarning"])
    missed = [name for name, requested in workloads.items() if requested and name not in settled]
    if missed:
        warnings.append("所选优化项未全部产出：" + ", ".join(sorted(set(missed))))

    local_warnings = list(warnings)
    confirmation: dict[str, Any] = {}
    if write_result.get("changed"):
        record.session_id = str(write_result.get("taskId") or "")
        platform["card"] = {"status": "pending_submission", "taskId": record.session_id,
                            "changedCopyFields": [name for name, value in (("title", new_title),
                                                  ("description", new_description)) if value]}
        _checkpoint(record, platform)
        session.commit()  # save the platform task before polling
        stage("confirming")
        confirmation = confirm_import_task(record.session_id, **credentials)
        platform["card"].update(status=confirmation["status"], message=confirmation["note"])
        if confirmation["status"] != "done":
            warnings.append(confirmation["note"])
        notes.extend("Ozon 提示：" + str(hint) for hint in (confirmation.get("warnings") or [])[:2])
        _refresh_media(record, platform, credentials)

    if new_attributes:
        card_state = platform.get("card", {}).get("status")
        if card_state not in (None, "done"):
            message = "整卡导入尚未确认成功；本次未另行提交属性，请确认后单独运行属性补全。"
            local_warnings.append(message)
            warnings.append(message)
        else:
            stage("attributes")
            attr_source = attribute_plan.identity(data["attr_info"])
            try:
                _submit_scoped_attributes(session, record, platform, attr_source, new_attributes, credentials)
            except (OzonAPIError, ValueError) as exc:
                message = f"属性预检未通过，未写入：{exc}"
                local_warnings.append(message)
                warnings.append(message)
            state = platform.get("attributes", {})
            done["attributes"] = state.get("status") == "verified"
            if state.get("status") in {"unknown", "failed", "partial"}:
                warnings.append(state["message"])

    platform["localWarnings"] = local_warnings
    projection = _score_projection(card, platform, done)
    outcome = _job_outcome(platform, bool(warnings))
    # Only a confirmed online write entering a finished state creates an expected-score task.
    # Rich-content pending_review / pending_submission or unconfirmed writes never show 预计.
    sync_eligible = bool(projection) and _confirmed_write(platform) and outcome in {"done", "partial"}
    if projection and sync_eligible:
        platform["scorePlan"] = projection
    record.status = outcome
    note = _result_note(report, {"optimizeAttributes": True} if history_skip else flags, done)
    card_state = platform.get("card")
    attributes_state = platform.get("attributes", {}).get("status")
    if rich_draft is not None:
        note += " 富内容已生成草稿，待人工确认后提交（未写线上 11254）。"
    elif not card_state and attributes_state in (None, "skipped"):
        note += " 无变化，未提交 Ozon。"
    elif confirmation.get("status") == "done":
        note += " Ozon 已确认导入；内容评级与导入状态分开核对。"
    elif platform.get("card") and record.session_id:
        note += " 已提交 Ozon。"
    if notes:
        note += " " + "；".join(notes) + "。"
    record.result_note = note
    record.error = "；".join(warnings)
    record.finished_at = datetime.now()
    if _confirmed_write(platform):
        stage("rating")
    _observe_rating(record, platform, credentials)
    if sync_eligible and projection and record.rating_after is None:
        score_sync.schedule_new_sync(record, projection, now=record.finished_at)
    _checkpoint(record, platform)
    result = {"status": record.status, "note": note, "warning": record.error,
              "report": report, "taskId": record.session_id or platform.get("attributes", {}).get("taskId", ""),
              "confirmation": confirmation.get("response")}
    if rich_draft is not None:
        result["draft"] = draft_summary(rich_draft)
    return result


_ATTRIBUTE_PENDING = {"submitting", "pending_submission", "pending_readback", "unknown"}
_ATTRIBUTE_READBACK_GRACE_SECONDS = 600

# A content rating is refreshed by Ozon on its own schedule (~5 minutes). Until the
# official value changes we show the projection and label it "预计" in the list.
_MEDIA_PROJECTED = {"submitted", "pending_readback", "count_observed", "verified"}


def _score_projection(card: dict[str, Any], platform: dict[str, Any],
                      done: dict[str, bool]) -> dict[str, float] | None:
    """Official total before the run + what the applied gaps are worth = 预计优化后评分."""
    gaps = card.get("gaps") or []
    if not gaps or not card.get("ready"):
        return None
    before = scoring_contract.effective_total(card)
    codes: set[str] = set()
    if done.get("description"):
        codes |= {"text.description_min", "text.annotation"}
    if done.get("attributes"):
        codes |= {str(gap.get("code")) for gap in gaps
                  if str(gap.get("code") or "").startswith("other_attributes.")}
    media = platform.get("media") or {}
    for key, code in (("images", "media.images_min"), ("video", "media.video"),
                      ("richContent", "text.rich_content")):
        if str((media.get(key) or {}).get("status") or "") in _MEDIA_PROJECTED:
            codes.add(code)
    if not codes:
        return None
    expected = min(100.0, scoring_engine.what_if(card, codes))
    if expected <= before:
        return None
    return {"before": round(before, 1), "expected": round(expected, 1)}


def _checkpoint(record: ContentOptimizeRecord, platform: dict[str, Any]) -> None:
    record.report_after = json.dumps(platform, ensure_ascii=False)


def _platform_state(record: ContentOptimizeRecord) -> dict[str, Any]:
    try:
        state = json.loads(record.report_after or "{}")
    except ValueError:
        return {}
    return state if isinstance(state, dict) and state.get("version") == 1 else {}


def _refresh_scoped_attributes(record: ContentOptimizeRecord, state: dict[str, Any],
                               credentials: dict[str, str]) -> None:
    task_id = attribute_plan.positive_id(state.get("taskId"))
    failed = False
    problem = ""
    platform_done = False
    if task_id:
        try:
            response = ozon_client.get_import_info(task_id, **credentials)
        except OzonAPIError:
            state.update(status="pending_submission", message="属性任务查询暂不可用，可稍后刷新。")
            return
        rows = (response.get("result") or {}).get("items") or []
        rows = [row for row in rows if isinstance(row, dict) and row.get("offer_id") == record.offer_id
                and (not row.get("product_id") or str(row["product_id"]) == record.ozon_product_id)]
        statuses, errors, _ = _import_outcome(rows)
        failed = len(statuses) == 1 and (bool(errors) or statuses[0] in {"failed", "error", "rejected", "skipped", "declined"})
        if not failed and (len(statuses) != 1 or statuses[0] not in {"imported", "updated", "success", "completed", "processed"}):
            state.update(status="pending_submission", message="属性任务等待 Ozon 确认，可稍后刷新。")
            return
        if failed:
            problem = "；".join(errors[:3]) or statuses[0]
        else:
            platform_done = True

    try:
        current = attribute_plan.read_snapshot(record.ozon_product_id, record.offer_id, tuple(state["source"]), credentials)
    except (OzonAPIError, ValueError):
        state.update(status="pending_readback" if task_id else "unknown",
                     message="等待回读同一商品的线上属性；刷新不会重发。")
        return
    expected = state["expected"]
    matched_ids = attribute_plan.verified_ids(current, expected)
    matched = len(matched_ids)
    state["verifiedIds"] = matched_ids
    checked_at = datetime.now()
    state["readAt"] = checked_at.isoformat(timespec="seconds")
    finished_at = record.finished_at
    expired = bool(finished_at and (checked_at - finished_at).total_seconds() >= _ATTRIBUTE_READBACK_GRACE_SECONDS)
    legacy_type_only = (len(expected) == 1 and expected[0]["id"] == attribute_plan.OZON_TYPE_ATTRIBUTE_ID
                        and [v.get("dictionary_value_id") for v in expected[0]["values"]] == [attribute_plan.identity(current)[3]])
    if platform_done and legacy_type_only:
        matched = 0
        state.update(status="not_applied", verifiedIds=[], classifiedIds=[attribute_plan.OZON_TYPE_ATTRIBUTE_ID],
                     message="平台原有分类不算新增属性，本次回读 0 项新增。")
    elif failed:
        state.update(status="partial" if matched else "failed",
                     message=f"Ozon 属性任务返回错误，{matched}/{len(expected)} 项线上值一致：{problem}")
    elif matched == len(expected):
        state.update(status="verified", message=f"已回读核对 {matched} 项线上属性。")
    elif platform_done and expired:
        state.update(status="partial" if matched else "not_applied",
                     message=f"Ozon 属性任务已结束，当前回读仅 {matched}/{len(expected)} 项一致；刷新只复核，不重发。")
    else:
        state.update(status="pending_readback" if task_id else "unknown",
                     message=f"属性回读 {matched}/{len(expected)} 项一致，等待线上值；刷新不会重发。")
    state["verifiedCount"] = matched


def _submit_scoped_attributes(session: Session, record: ContentOptimizeRecord, platform: dict[str, Any],
                              source: tuple[int, str, int, int], new_attributes: list[dict[str, Any]],
                              credentials: dict[str, str]) -> None:
    current = attribute_plan.read_snapshot(record.ozon_product_id, record.offer_id, source, credentials)
    candidates = [field for field in new_attributes if field["id"] != attribute_plan.OZON_TYPE_ATTRIBUTE_ID]
    expected = attribute_plan.only_empty(current, candidates)
    if not expected:
        platform["attributes"] = {"status": "skipped", "message": "线上属性已变化，本次保留线上值。",
                                  "preservedIds": [field["id"] for field in new_attributes]}
        return
    payload = [{"offer_id": record.offer_id, "attributes": [
        {key: attr[key] for key in ("id", "complex_id", "values")} for attr in expected
    ]}]
    state = {"status": "submitting", "taskId": "", "source": list(source), "expected": expected,
             "preservedCount": len(new_attributes) - len(expected),
             "preservedIds": sorted({field["id"] for field in new_attributes} - {field["id"] for field in expected})}
    platform["attributes"] = state
    _checkpoint(record, platform)
    session.commit()  # durable intent: a refresh only reads, including after an ambiguous timeout
    try:
        reply = ozon_client.update_product_attributes(payload, **credentials)
    except OzonAPIError as exc:
        definite = exc.status_code in {400, 401, 403, 404, 422, 429}
        state.update(status="failed" if definite else "unknown",
                     message="属性提交未确认：" + exc.message)
    else:
        result = reply.get("result") if isinstance(reply, dict) else None
        task_id = attribute_plan.positive_id(reply.get("task_id") if isinstance(reply, dict) else None)
        task_id = task_id or attribute_plan.positive_id(result.get("task_id") if isinstance(result, dict) else None)
        if task_id:
            state.update(status="pending_submission", taskId=str(task_id))
            _checkpoint(record, platform)
            session.commit()
            _refresh_scoped_attributes(record, state, credentials)
        else:
            state.update(status="unknown", message="未收到属性任务编号，可刷新回读；系统不会自动重发。")


def _refresh_media(record: ContentOptimizeRecord, platform: dict[str, Any], credentials: dict[str, str],
                   *, info: dict[str, Any] | None = None) -> None:
    media = platform.get("media") or {}
    pending = [row for row in media.values() if row.get("status") in media_plan.READBACK_STATES]
    card_status = platform.get("card", {}).get("status")
    if not pending or card_status == "pending_submission":
        return
    if card_status == "failed":
        for row in pending:
            row.update(status="failed", message="Ozon 导入失败，未确认本次素材写入。")
        return
    try:
        if info is None:
            info = ozon_client.get_product_info(product_id=record.ozon_product_id, **credentials) or {}
        if str(info.get("id") or info.get("product_id")) != record.ozon_product_id or info.get("offer_id") != record.offer_id:
            raise ValueError("商品标识不匹配")
        rows = ozon_client.get_product_attributes(record.ozon_product_id, **credentials)
        snapshots = [row for row in rows if str(row.get("id") or row.get("product_id")) == record.ozon_product_id
                     and row.get("offer_id") == record.offer_id]
        if len(snapshots) != 1:
            raise ValueError("商品属性快照不匹配")
        media_plan.observe(media, info, snapshots[0])
    except (OzonAPIError, ValueError):
        for row in pending:
            row.update(status="pending_readback", message="Ozon 暂未返回可核对的商品快照，可稍后刷新。")


def _confirmed_write(platform: dict[str, Any]) -> bool:
    return (platform.get("card", {}).get("status") == "done"
            or platform.get("attributes", {}).get("status") in {"verified", "partial"})


def _no_attribute_candidates(platform: dict[str, Any]) -> bool:
    plan = platform.get("attributeCompletion") or {}
    return plan.get("readyCount") == 0 and any(
        f.get("status") not in {"preserved", "platform_classified"} for f in plan.get("fields") or []
    )


def _has_pending_draft(platform: dict[str, Any]) -> bool:
    """A reviewable draft awaiting human confirmation is neither done nor 100%."""
    draft = platform.get("draft")
    if isinstance(draft, dict) and draft.get("id") and draft.get("status") == "pending_review":
        return True
    rich = (platform.get("media") or {}).get("richContent") or {}
    return bool(rich.get("draftId") and rich.get("status") == "pending_review")


def _job_outcome(platform: dict[str, Any], warnings: bool) -> str:
    card, attrs = (platform.get(key, {}).get("status") for key in ("card", "attributes"))
    media = platform.get("media") or {}
    pending_media = any(row.get("status") in {"submitted", "pending_readback"} for row in media.values())
    failed_media = any(row.get("status") == "failed" for row in media.values())
    if _has_pending_draft(platform):
        # Local work may be complete, but the draft still requires explicit review/confirm.
        if card == "pending_submission" or attrs in _ATTRIBUTE_PENDING or pending_media:
            base = "pending_submission"
        elif card == "partial" or attrs == "partial" or (card == "done" and (attrs == "not_applied" or failed_media)):
            base = "partial"
        elif attrs == "not_applied":
            base = "failed"
        elif _confirmed_write(platform):
            base = "partial" if warnings or attrs == "failed" or _no_attribute_candidates(platform) else "done"
        else:
            base = "failed" if warnings or card == "failed" or attrs == "failed" else "skipped"
        return "pending_review" if base != "failed" else base
    if card == "pending_submission" or attrs in _ATTRIBUTE_PENDING or pending_media:
        return "pending_submission"
    if card == "partial" or attrs == "partial" or (card == "done" and (attrs == "not_applied" or failed_media)):
        return "partial"
    if attrs == "not_applied":
        return "failed"
    if _confirmed_write(platform):
        return "partial" if warnings or attrs == "failed" or _no_attribute_candidates(platform) else "done"
    return "failed" if warnings or card == "failed" or attrs == "failed" else "skipped"


def _observe_rating(record: ContentOptimizeRecord, platform: dict[str, Any],
                    credentials: dict[str, str]) -> dict[str, Any]:
    state = platform.setdefault("rating", {})
    group = platform.get("attributeGroup")
    attrs = platform.get("attributes") or {}
    group_confirmed = bool(attrs.get("verifiedCount"))
    if group is not None and not group_confirmed:
        plan = platform.get("attributeCompletion") or {}
        if attrs.get("status") in _ATTRIBUTE_PENDING:
            group.update(status="waiting_write", message="等属性写入回读确认后，再查属性组分。")
        elif plan.get("status") == "already_max":
            group.update(status="already_max", message="优化前已满分，本次未提交属性。")
        elif plan.get("status") == "unavailable" and not group.get("before"):
            group.update(status="unavailable", message="未取得 Ozon 其他属性评分明细。")
        else:
            group.update(status="not_written", message="本次尚无已确认新增的属性。")
    if record.status == "pending_submission":
        state.update(status="waiting_write", message="等待 Ozon 确认写入，之后再读回平台分。")
        return {}
    sync_active = str(getattr(record, "score_sync_state", "") or "") in score_sync.ACTIVE_STATES
    read_total = _confirmed_write(platform) and (
        sync_active
        or state.get("status") != "observed"
        or (platform.get("scorePlan") and record.rating_after is None))
    read_group = group is not None and group_confirmed and group.get("status") != "observed"
    groups = _score_groups_to_read(platform)
    if not (read_total or read_group or groups):
        return {}
    sku = attribute_plan.positive_id(platform.get("sku"))
    try:
        latest = rating.fetch(sku, credentials)
    except OzonAPIError:
        latest = {}
    if read_total:
        rating.apply_observation(record, latest, state)
    if read_group:
        rating.apply_attribute_observation(latest, group)
    for key in groups:
        rating.apply_group_observation(latest, platform["scoreGroups"][key], key)
    return latest


def _score_groups_to_read(platform: dict[str, Any]) -> list[str]:
    card_state = platform.get("card", {}).get("status")
    if card_state != "done":
        return []
    media = platform.get("media") or {}
    confirmed = lambda key: media.get(key, {}).get("status") in {"verified", "count_observed"}
    eligible = {"media": confirmed("images") or confirmed("video"),
                "text": bool(platform["card"].get("changedCopyFields")) or confirmed("richContent")}
    return [key for key, state in (platform.get("scoreGroups") or {}).items()
            if eligible.get(key) and state.get("status") not in {"observed", "no_baseline"}]


def _refreshable(record: ContentOptimizeRecord, platform: dict[str, Any]) -> bool:
    sync_state = str(getattr(record, "score_sync_state", "") or "")
    sync_pending = sync_state in score_sync.ACTIVE_STATES
    sync_settled = sync_state in {score_sync.SYNCED, score_sync.UNCHANGED, score_sync.SUPERSEDED}
    legacy_projection_pending = (
        not sync_settled and record.rating_after is None
        and bool(isinstance(platform.get("scorePlan"), dict) or getattr(record, "score_expected", None) is not None)
    )
    return bool(platform and record.finished_at and record.store_id and record.ozon_product_id and record.offer_id and (
        sync_pending
        or record.status == "pending_submission"
        or any(row.get("status") in media_plan.READBACK_STATES for row in (platform.get("media") or {}).values())
        or platform.get("attributes", {}).get("status") == "not_applied"
        # 预计分还在等官方同步：允许刷新把真实评级读回来。
        or legacy_projection_pending
        or (_confirmed_write(platform) and attribute_plan.positive_id(platform.get("sku"))
            and (_score_groups_to_read(platform) or platform.get("rating", {}).get("status") != "observed"
                 or (platform.get("attributes", {}).get("verifiedCount") and "attributeGroup" in platform
                     and platform["attributeGroup"].get("status") != "observed")))
    ))


def refresh_history_record(session: Session, record_id: int) -> dict[str, Any] | None:
    record = session.get(ContentOptimizeRecord, record_id, with_for_update=True)
    if record is None:
        return None
    platform = _platform_state(record)
    if not _refreshable(record, platform):
        row = history_row(record)
        row["optimizationStatus"] = listing_status.record_status(record)
        return row
    client_id, api_key, _, store_id = op_service.get_store_info(session, record.store_id)
    if not client_id or not api_key or store_id != record.store_id:
        raise ValueError("原店铺凭证不可用，未查询 Ozon。")
    credentials = {"client_id": client_id, "api_key": api_key}
    newer = session.query(ContentOptimizeRecord.id).filter(
        ContentOptimizeRecord.id > record.id, ContentOptimizeRecord.store_id == record.store_id,
        ContentOptimizeRecord.ozon_product_id == record.ozon_product_id, ContentOptimizeRecord.status != "skipped",
    ).first()
    if newer:
        raise ValueError("该商品已有更新的优化记录，请刷新最新一条。")
    sku = attribute_plan.positive_id(platform.get("sku"))
    info = None
    if sku:
        info = ozon_client.get_product_info(product_id=record.ozon_product_id, **credentials)
        if (not info or str(info.get("id") or info.get("product_id")) != record.ozon_product_id
                or info.get("offer_id") != record.offer_id or rating.primary_sku(info, record.sku) != sku):
            raise ValueError("商品或 SKU 与原记录不一致，未关联本次平台读数。")

    card = platform.get("card", {})
    if card.get("status") == "pending_submission" and card.get("taskId"):
        outcome = confirm_import_task(card["taskId"], **credentials, timeout_seconds=4, settle_seconds=2)
        card.update(status=outcome["status"], message=outcome["note"])
    _refresh_media(record, platform, credentials, info=info)
    attrs = platform.get("attributes", {})
    if attrs.get("status") in _ATTRIBUTE_PENDING | {"not_applied"}:
        _refresh_scoped_attributes(record, attrs, credentials)
    if attrs.get("classifiedIds") and (plan := platform.get("attributeCompletion")):
        for field in plan.get("fields", []):
            if field.get("id") in attrs["classifiedIds"] and field.get("status") == "ready":
                field.update(status="platform_classified", reason="此值与 Ozon 原有分类相同，不计入新增。")
        plan["readyCount"] = sum(f.get("status") == "ready" for f in plan.get("fields", []))
        plan["readyRecommendedCount"] = sum(f.get("status") == "ready" and f.get("recommended") for f in plan.get("fields", []))
    previous = record.status
    record.status = _job_outcome(platform, bool(platform.get("localWarnings")))
    if previous == "pending_submission" and record.status != previous:
        record.result_note += " 已刷新 Ozon 处理结果，见任务明细。"
        if attrs.get("status") == "not_applied":
            record.result_note += " 属性回读确认 0 项新增。"
        record.error = "；".join(platform.get("localWarnings") or [])
    latest = _observe_rating(record, platform, credentials)
    score_sync.apply_observation(session, record, latest, manual=True, conditional_state=None, commit=False)
    _checkpoint(record, platform)
    session.commit()
    row = history_row(record)
    row["optimizationStatus"] = listing_status.record_status(record)
    return row


def has_successful_history(session: Session, sku: str, store_id: int | None = None) -> bool:
    if not sku:
        return False
    q = session.query(ContentOptimizeRecord).filter(
        ContentOptimizeRecord.sku == sku, ContentOptimizeRecord.status.in_(("done", "partial")),
        ContentOptimizeRecord.store_id == store_id,
    )
    for row in q:
        platform = _platform_state(row)
        if row.status == "done" and (row.session_id or _confirmed_write(platform)):
            return True
        card_state = platform.get("card", {}).get("status")
        if row.status == "partial" and card_state == "done" and _no_attribute_candidates(platform):
            return True  # The confirmed card still counts; missing attributes are rechecked separately.
    return False


def record_history(session: Session, rec: ContentOptimizeRecord) -> ContentOptimizeRecord:
    session.add(rec)
    session.commit()
    session.refresh(rec)
    return rec


def list_history(session: Session, skus: list[str] | None = None,
                 limit: int = 200) -> list[dict[str, Any]]:
    q = session.query(ContentOptimizeRecord).order_by(ContentOptimizeRecord.id.desc())
    if skus:
        q = q.filter(ContentOptimizeRecord.sku.in_(skus))
    return [history_row(row) for row in q.limit(max(1, min(limit, 500))).all()]


def _record_phase(status: str) -> str:
    if status in {"pending_submission", "pending_review"}:
        return "pending_confirmation"
    if status in {"pending", "checking", "ai_running", "writing", "draft"}:
        return "processing"
    return "finished"


def history_row(row: ContentOptimizeRecord) -> dict[str, Any]:
    platform = _platform_state(row)
    attrs = platform.get("attributes", {})
    card = platform.get("card", {})
    completion = platform.get("attributeCompletion")
    flags = json.loads(row.flags or "{}")
    if completion and row.finished_at and flags.get("optimizeAttributes"):
        completion = {**completion, "fields": [
            {**field, "reviewable": attribute_review.offered_values(field) is not None}
            for field in completion.get("fields", [])
        ]}
    status = row.status
    if status == "done" and card.get("status") == "done" and _no_attribute_candidates(platform):
        status = "partial"  # Historical records used the card result alone.
    plan = platform.get("scorePlan") if isinstance(platform.get("scorePlan"), dict) else {}
    score_before = row.rating_before if row.rating_before is not None else plan.get("before")
    scores = listing_status._score_fields(
        row.rating_before, row.rating_after, row.report_after,
        getattr(row, "score_expected", None), getattr(row, "score_sync_state", ""),
        getattr(row, "score_sync_due_at", None), getattr(row, "score_sync_last_at", None),
        getattr(row, "score_sync_error", ""),
    )
    score_expected = scores.get("scoreExpected")
    score_synced = bool(scores.get("scoreSynced", row.rating_after is not None))
    score_actual = scores.get("scoreActual")
    score_sync_state = scores.get("scoreSyncState", "")
    draft = platform.get("draft") if isinstance(platform.get("draft"), dict) else {}
    rich_content = (platform.get("media") or {}).get("richContent") or {}
    draft_id = draft.get("id") or rich_content.get("draftId")
    draft_version = draft.get("version") or rich_content.get("draftVersion")
    draft_status = draft.get("status") or (rich_content.get("status") if draft_id else "")
    content_hash = draft.get("contentHash") or rich_content.get("contentHash") or ""
    return {
        "id": row.id, "sku": row.sku, "offerId": row.offer_id,
        "title": row.title, "status": status, "phase": _record_phase(status),
        "draftId": draft_id, "draftVersion": draft_version,
        "draftStatus": draft_status or None, "contentHash": content_hash or None,
        "resultNote": row.result_note, "error": row.error,
        "ratingBefore": row.rating_before, "ratingAfter": row.rating_after,
        "scoreBefore": round(float(score_before), 1) if score_before is not None else None,
        "scoreExpected": round(float(score_expected), 1) if score_expected is not None else None,
        "scoreSynced": score_synced,
        "scoreActual": score_actual,
        "scoreSyncState": score_sync_state or None,
        "scoreSyncDueAt": scores.get("scoreSyncDueAt"),
        "scoreSyncLastAt": scores.get("scoreSyncLastAt"),
        "scoreSyncError": scores.get("scoreSyncError"),
        "scoreSyncSettledAt": row.score_sync_settled_at.strftime("%Y-%m-%d %H:%M:%S") if getattr(row, "score_sync_settled_at", None) else None,
        "platformRating": platform.get("rating") or None, "canRefresh": _refreshable(row, platform),
        "attributes": {key: attrs[key] for key in ("status", "taskId", "message", "verifiedCount", "preservedCount", "verifiedIds", "preservedIds", "readAt")
                       if key in attrs} if attrs else None,
        "attributeCompletion": completion,
        "attributeGroup": platform.get("attributeGroup"),
        "scoreGroups": platform.get("scoreGroups") or None,
        "card": card or None,
        "media": {key: {k: v for k, v in state.items() if k not in {"submittedUrls", "submittedUrl", "digest"}}
                  for key, state in (platform.get("media") or {}).items()} or None,
        "flags": flags, "sessionId": row.session_id,
        "createdAt": row.created_at.strftime("%Y-%m-%d %H:%M:%S") if row.created_at else "",
        "finishedAt": row.finished_at.strftime("%Y-%m-%d %H:%M:%S") if row.finished_at else "",
    }
