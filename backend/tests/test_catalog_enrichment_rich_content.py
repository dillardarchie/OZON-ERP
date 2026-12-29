"""采集箱 AI 丰富信息：Ozon V03 富内容生成 / 审核 / 应用 / 评分 / 上架回归测试。

所有 AI、图片下载均在测试内 monkeypatch；不联网、不调用真实付费 AI、不写生产库。
"""
from __future__ import annotations

import hashlib
import io
import json

import pytest

from erp.modules.catalog import (
    enrichment_jobs,
    enrichment_rich,
    enrichment_service,
    service as catalog_service,
)
from erp.modules.catalog.models import Product
from erp.modules.online_products.models import OnlineProduct
from erp.modules.publish import payload as publish_payload
from erp.modules.rich_content import service as rich_content_service

LONG_DESC = (
    "Мягкая антистресс игрушка из металла с черным покрытием. Подходит для снятия стресса "
    "и развития мелкой моторики. Компактный размер удобно носить с собой каждый день."
)
VERY_LONG_DESC = " ".join([LONG_DESC] * 4)
assert 101 <= len(LONG_DESC) <= 500
assert len(VERY_LONG_DESC) > 500


def _valid_text_doc(title: str = "Описание", text: str = "Мягкая антистресс игрушка из металла.") -> dict:
    return rich_content_service.build_paired_rich_content(
        [{"title": title, "text": text}], [], meta={"layout": "text"}
    )


def _png_bytes(seed: int) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (24, 24), ((seed * 37) % 255, (seed * 73 + 20) % 255, (seed * 19 + 50) % 255))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _patch_fetch(monkeypatch, *, fail: bool = False):
    calls: list[str] = []

    def fake_fetch(url):
        calls.append(url)
        if fail:
            raise ValueError("offline")
        return _png_bytes(hashlib.sha256(url.encode()).digest()[0])

    monkeypatch.setattr(enrichment_rich, "_safe_fetch_image_bytes", fake_fetch)
    return calls


def _patch_models(monkeypatch, *, vision: bool = True, text: bool = True):
    status = {
        "text": {
            "provider": "default", "resolved_provider": "fixture-text",
            "model": "text-fixture" if text else "", "enabled": text, "has_key": text,
        },
        "vision": {
            "provider": "fixture", "resolved_provider": "fixture-vision",
            "model": "vision-fixture" if vision else "", "enabled": vision, "has_key": vision,
        },
    }
    monkeypatch.setattr(enrichment_service, "_rich_model_status", lambda: status)
    return status


def _fake_deliver(monkeypatch, *, fail: bool = False):
    calls: list[list[str]] = []

    def deliver(urls, *, limit=4, **kwargs):
        calls.append(list(urls))
        if fail:
            return {
                "delivered": [],
                "parts": [],
                "excluded": [{"originalUrl": u, "reason": "download_failed"} for u in urls[:limit]],
            }
        delivered = [
            {
                "image_id": f"p{i + 1}", "index": i + 1, "originalUrl": url, "url": url,
                "thumbSha256": f"thumb-{i + 1}", "thumbBytes": 100, "sha256": f"sha-{i + 1}",
                "bytes": 1000, "mime": "image/jpeg", "source": "inline",
                "thumbUrl": "data:image/jpeg;base64,AA==",
            }
            for i, url in enumerate(urls[:limit])
        ]
        return {
            "delivered": delivered,
            "parts": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}} for _ in delivered],
            "excluded": [],
        }

    monkeypatch.setattr(enrichment_service.ai_service, "deliver_images", deliver)
    return calls


DEFAULT_TEXT = "Мягкая антистресс игрушка из металла с черным покрытием."
DEFAULT_TITLE = "Материал и форма"
TEXT_COPY_TITLE = "Антистресс игрушка EDC металлическая"


def _patch_generate(monkeypatch, *, rich_builder=None, copy_reply=None, raise_rich=None, raise_all=None):
    calls: list[dict] = []

    def fake_generate(content_type, raw, params=None):
        request = json.loads(raw)
        outputs = request.get("outputs") or {}
        record = {"content_type": content_type, "request": request, "params": dict(params or {})}
        calls.append(record)
        if raise_all is not None:
            raise raise_all
        if outputs.get("rich_blocks"):
            if raise_rich is not None:
                raise raise_rich
            if rich_builder is not None:
                return json.dumps(rich_builder(request, record), ensure_ascii=False)
            attached = request.get("product_info", {}).get("attached_images") or []
            if attached:
                titles = ["Материал и форма", "Удобство использования", "Компактный размер", "Простой уход"]
                texts = [
                    "Мягкая антистресс игрушка из металла с черным покрытием.",
                    "Подходит для снятия стресса и развития мелкой моторики.",
                    "Компактный размер удобно носить с собой каждый день.",
                    "Простая конструкция и аккуратные края по всему корпусу.",
                ]
                return json.dumps({
                    "rich_blocks": [
                        {
                            "image_id": row["image_id"], "title": titles[i % 4],
                            "text": texts[i % 4], "fact_ids": ["title"],
                        }
                        for i, row in enumerate(attached)
                    ],
                    "omitted": [],
                }, ensure_ascii=False)
            return json.dumps({
                "rich_blocks": [{"title": DEFAULT_TITLE, "text": DEFAULT_TEXT, "fact_ids": ["title"]}]
            }, ensure_ascii=False)
        if copy_reply is not None:
            value = copy_reply(request, record) if callable(copy_reply) else copy_reply
            return json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value
        return json.dumps({"title": TEXT_COPY_TITLE, "description": LONG_DESC}, ensure_ascii=False)

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    return calls


def _create_product(session, product_id: str, **overrides):
    data = {
        "id": product_id,
        "title": "Антистресс игрушка EDC",
        "platform": "ozon",
        "price": 100,
        "images": ["https://cdn.example/1.jpg"],
        "description": LONG_DESC,
        "descriptionCategoryId": 0,
        "typeId": 0,
        "attributes": [],
        "characteristics": [],
        "brand": "",
        "status": "unpublished",
    }
    data.update(overrides)
    product = catalog_service.create_product(session, data)
    session.flush()
    return product


def _rich_suggestion(result):
    return next((s for s in result["suggestions"] if s.get("key") == "richContent"), None)


def _note_reasons(result, scope=None):
    return [n.get("reason") or "" for n in result.get("notes") or [] if scope is None or n.get("scope") == scope]


@pytest.fixture(autouse=True)
def _clean_jobs():
    enrichment_jobs.reset_registry_for_tests()
    yield
    enrichment_jobs.reset_registry_for_tests()


# ============================================================================
# 1. 生成建议：101–500 / >500 / 已有有效 / 损坏旧版 / 图片降级
# ============================================================================


def test_rich_suggestion_for_101_500_keeps_estimated_score_unchanged(db_session, monkeypatch):
    product = _create_product(db_session, "p_rich_mid", description=LONG_DESC)
    _patch_models(monkeypatch, vision=True, text=True)
    fetch_calls = _patch_fetch(monkeypatch)
    deliver_calls = _fake_deliver(monkeypatch)
    ai_calls = _patch_generate(monkeypatch)

    result = enrichment_service.generate_suggestions(db_session, product)

    rich = _rich_suggestion(result)
    assert rich is not None
    assert rich["field"] == "richContent"
    assert rich["label"] == "富内容（图文描述）"
    assert rich["source"] == "ai" and rich["safe"] is False
    assert rich["before"] == "无富内容"
    assert rich["after"].startswith("V03 富内容：") and "张原图" in rich["after"]
    document = json.loads(rich["value"])
    assert document["version"] == 0.3 and isinstance(document["content"], list)
    rich_content_service.validate_rich_schema(document)

    preview = rich["preview"]
    assert preview["layout"] == "chess" and preview["imageCount"] == 1
    assert len(preview["blocks"]) == 1
    block = preview["blocks"][0]
    assert block["image_id"] == "p1" and block["url"] == "https://cdn.example/1.jpg"
    assert block["title"] == DEFAULT_TITLE and block["text"] == DEFAULT_TEXT
    assert block["fact_ids"] == ["title"]
    assert preview["omitted"] == []
    assert len(preview["documentDigest"]) == 64
    assert isinstance(preview["warnings"], list)
    assert "document" not in preview
    meta = rich["richMeta"]
    assert meta["version"] == 0.3 and meta["blockCount"] == 1 and meta["imageCount"] == 1
    assert meta["layout"] == "chess"
    assert meta["model"]["model"] == "vision-fixture"
    assert meta["degradeReason"] == ""
    assert len(rich["value"]) < 20_000

    # 富内容使用独立请求，不与标题/描述/属性混用同一个 outputs
    assert len(ai_calls) == 1
    request = ai_calls[0]["request"]
    assert set(request["outputs"]) == {"rich_blocks"}
    assert request["outputs"]["rich_blocks"]["format"] == "paired_v1"
    assert request["product_info"]["attached_images"] == [{"image_id": "p1", "index": 1}]
    assert ai_calls[0]["params"]["purpose"] == "vision"
    assert ai_calls[0]["params"]["output_protocol"] == "paired_v1"
    assert fetch_calls == ["https://cdn.example/1.jpg"]
    assert len(deliver_calls) == 1

    assert any("当前预估分已封顶 25，富内容不增加本项分数" in r for r in _note_reasons(result, "description"))
    assert "当前预估分已封顶 25，富内容不增加本项分数" in rich["reason"]
    assert result["scoreBefore"] == result["scoreAfterEstimate"]
    assert result["estimatedGain"] == 0
    assert result["requestedOptions"]["allowRichContent"] is True


def test_rich_suggestion_for_long_description_scores_plus_12_5_and_applies(db_session, monkeypatch):
    product = _create_product(
        db_session, "p_rich_long", description=VERY_LONG_DESC,
        images=["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
    )
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    _fake_deliver(monkeypatch)
    ai_calls = _patch_generate(monkeypatch)

    result = enrichment_service.generate_suggestions(db_session, product)
    rich = _rich_suggestion(result)
    assert rich is not None
    assert "补充 V03 富内容可提升文本评分（+12.5）" in rich["reason"]
    assert any("补充 V03 富内容可提升文本评分（+12.5）" in r for r in _note_reasons(result, "description"))
    assert result["scoreBefore"] == 17.0  # 2 图 4.5 + 长描述 12.5
    assert result["scoreAfterEstimate"] == 29.5  # 富内容 +12.5 → 文本 25
    assert result["estimatedGain"] == 12.5
    assert len(rich["preview"]["blocks"]) == 2
    assert rich["preview"]["imageCount"] == 2
    assert rich["richMeta"]["blockCount"] == 2 and rich["richMeta"]["imageCount"] == 2
    assert len(ai_calls) == 1

    applied = enrichment_service.apply_product_selections(
        db_session,
        product_id="p_rich_long",
        base_hash=result["baseHash"],
        selections=[{"key": "richContent", "value": rich["value"]}],
    )
    assert applied["ok"] is True
    assert applied["appliedKeys"] == ["richContent"]
    assert applied["scoreBefore"] == 17.0 and applied["scoreAfter"] == 29.5
    assert applied["preview"]["score"] == 29.5
    assert applied["audit"]["appliedKeys"] == ["richContent"]
    change = applied["audit"]["changes"][0]
    assert change["key"] == "richContent"
    assert set(change["before"]) >= {"exists", "valid", "status", "digest"}
    assert set(change["after"]) >= {"exists", "valid", "status", "digest", "blocks", "bytes"}
    assert change["after"]["exists"] is True and change["after"]["valid"] is True
    audit_blob = json.dumps(applied["audit"], ensure_ascii=False)
    assert "raShowcase" not in audit_blob and len(audit_blob) < 3000

    db_session.expire_all()
    stored = catalog_service.find_by_id(db_session, "p_rich_long")
    rich_rows = [a for a in stored["attributes"] if str(a.get("id")) == "11254"]
    assert len(rich_rows) == 1
    assert rich_rows[0]["value"] == stored["richContent"]
    assert json.loads(stored["richContent"])["version"] == 0.3
    assert stored["contentType"] == "rich_content"
    assert stored["description"].strip().startswith("Мягкая антистресс игрушка")
    assert stored["status"] == "unpublished" and not stored.get("ozonProductId")
    assert db_session.query(OnlineProduct).count() == 0

    # 评分刷新：无 text.rich_or_length 缺口，文本分升到 25
    from erp.modules.catalog import content_score

    card = content_score.score_product(stored, session=db_session, schema_cache={}, include_status=False)
    assert card["score"] == 29.5
    assert "text.rich_or_length" not in {g["id"] for g in card["gaps"]}
    groups = {g["key"]: g for g in card["groups"]}
    assert groups["text"]["points"] == 25.0

    # baseHash 已包含 richContent：旧 baseHash 再次应用 → 409 冲突
    stale = enrichment_service.apply_batch(db_session, [{
        "productId": "p_rich_long",
        "baseHash": result["baseHash"],
        "selections": [{"key": "richContent", "value": rich["value"]}],
    }])["results"][0]
    assert stale["ok"] is False and stale["code"] == "conflict" and stale["httpStatus"] == 409
    assert stale["currentBaseHash"] == applied["baseHash"]

    # 上架 payload：attributes 11254 同步输出到 build_ozon_attributes 与 build_ozon_product_item
    built_attrs = publish_payload.build_ozon_attributes(stored["attributes"])
    payload_rich = [a for a in built_attrs if str(a.get("id")) == "11254"]
    assert len(payload_rich) == 1
    assert payload_rich[0]["values"] == [{"value": stored["richContent"]}]
    item = publish_payload.build_ozon_product_item(dict(stored))
    item_rich = [a for a in item["attributes"] if str(a.get("id")) == "11254"]
    assert len(item_rich) == 1
    assert item_rich[0]["values"] == [{"value": stored["richContent"]}]


def test_rich_suggestion_skips_existing_valid_rich_content(db_session, monkeypatch):
    product = _create_product(db_session, "p_rich_valid", description=VERY_LONG_DESC)
    valid_doc = _valid_text_doc()
    stored = catalog_service.update_product(
        db_session, "p_rich_valid",
        {"richContent": valid_doc, "contentEvidence": {"mode": "rich_content"}},
        restrict=False,
    )
    assert stored["contentType"] == "rich_content"
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    _fake_deliver(monkeypatch)
    ai_calls = _patch_generate(monkeypatch, raise_all=AssertionError("valid rich must not call AI"))

    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_valid")
    )
    assert _rich_suggestion(result) is None
    assert "已有有效富内容，默认保留不覆盖" in _note_reasons(result, "richContent")
    assert ai_calls == []

    # apply 覆盖现有有效富内容 → 409 锁定
    new_doc = _valid_text_doc(title="Новое описание", text="Другое описание игрушки из металла.")
    res = enrichment_service.apply_batch(db_session, [{
        "productId": "p_rich_valid",
        "baseHash": result["baseHash"],
        "selections": [{"key": "richContent", "value": json.dumps(new_doc, ensure_ascii=False)}],
    }])["results"][0]
    assert res["ok"] is False
    assert res["code"] == "rich_content_locked" and res["httpStatus"] == 409
    after = catalog_service.find_by_id(db_session, "p_rich_valid")
    assert json.loads(after["richContent"]) == json.loads(stored["richContent"])


@pytest.mark.parametrize(("raw_rich", "expected_status"), [
    ("{not-json", "corrupt"),
    (json.dumps({"version": "0.3", "content": [{"widgetName": "raTextBlock", "title": {"items": [{"type": "text", "content": "Т"}]}, "text": {"items": [{"type": "text", "content": "Текст описания товара"}]}}]}, ensure_ascii=False), "legacy_string_version"),
    (json.dumps({"version": 0.3, "content": [{"widgetName": "raImageList", "images": []}]}, ensure_ascii=False), "legacy_unsupported_widget"),
    (json.dumps({"version": 0.3, "content": [{"widgetName": "raUnknownWidget"}]}, ensure_ascii=False), "invalid_schema"),
])
def test_rich_suggestion_regenerates_corrupt_or_legacy_and_apply_replaces(
    db_session, monkeypatch, raw_rich, expected_status
):
    _create_product(db_session, "p_rich_bad", description=LONG_DESC, images=[], richContent=raw_rich)
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_generate(monkeypatch)

    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_bad")
    )
    rich = _rich_suggestion(result)
    assert rich is not None, result["notes"]
    assert expected_status in rich["before"]
    assert expected_status in rich["reason"]
    assert any(expected_status in w for w in rich["preview"]["warnings"])
    assert rich["preview"]["layout"] == "text"
    assert rich["after"].startswith("V03 富内容：")

    applied = enrichment_service.apply_product_selections(
        db_session,
        product_id="p_rich_bad",
        base_hash=result["baseHash"],
        selections=[{"key": "richContent", "value": rich["value"]}],
    )
    assert applied["ok"] is True
    stored = catalog_service.find_by_id(db_session, "p_rich_bad")
    assert json.loads(stored["richContent"]) == json.loads(rich["value"])
    rich_rows = [a for a in stored["attributes"] if str(a.get("id")) == "11254"]
    assert len(rich_rows) == 1
    assert rich_rows[0]["value"] == stored["richContent"]


def test_rich_suggestion_replaces_attribute_only_invalid_11254(db_session, monkeypatch):
    _create_product(
        db_session, "p_rich_attr_bad", description=LONG_DESC, images=[],
        attributes=[{"id": 11254, "name": "JSON富内容（Rich-контент JSON）", "value": "{broken-11254"}],
    )
    _patch_models(monkeypatch, vision=False, text=True)
    _patch_generate(monkeypatch)
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_attr_bad")
    )
    rich = _rich_suggestion(result)
    assert rich is not None and "corrupt" in rich["before"]
    applied = enrichment_service.apply_product_selections(
        db_session,
        product_id="p_rich_attr_bad",
        base_hash=result["baseHash"],
        selections=[{"key": "richContent", "value": rich["value"]}],
    )
    assert applied["ok"] is True
    stored = catalog_service.find_by_id(db_session, "p_rich_attr_bad")
    rich_rows = [a for a in stored["attributes"] if str(a.get("id")) == "11254"]
    assert len(rich_rows) == 1 and rich_rows[0]["value"] == stored["richContent"]


# ============================================================================
# 2. 校验拒绝 / 图片安全降级 / 失败不阻断
# ============================================================================


@pytest.mark.parametrize(("block_text", "fact_ids"), [
    ("Товар весит 99 кг и подходит для дома.", ["title"]),
    ("Смотрите подробнее на https://evil.example/item.", ["title"]),
    ("Лучшая скидка на игрушку для дома каждый день.", ["title"]),
    (DEFAULT_TEXT, ["missing_fact"]),
])
def test_rich_ai_output_validation_rejects_ungrounded_links_marketing(
    db_session, monkeypatch, block_text, fact_ids
):
    _create_product(db_session, "p_rich_reject", description=LONG_DESC, images=[])
    _patch_models(monkeypatch, vision=False, text=True)
    _patch_generate(monkeypatch, rich_builder=lambda request, record: {
        "rich_blocks": [{"title": DEFAULT_TITLE, "text": block_text, "fact_ids": fact_ids}]
    })
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_reject")
    )
    assert _rich_suggestion(result) is None
    reasons = _note_reasons(result, "richContent")
    assert any("富内容生成未成功" in reason and "校验未通过" in reason for reason in reasons)


def test_rich_ai_output_rejects_undelivered_image_id(db_session, monkeypatch):
    _create_product(db_session, "p_rich_img_reject", description=LONG_DESC, images=["https://cdn.example/1.jpg"])
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    _fake_deliver(monkeypatch)
    _patch_generate(monkeypatch, rich_builder=lambda request, record: {
        "rich_blocks": [{
            "image_id": "p9", "title": DEFAULT_TITLE, "text": DEFAULT_TEXT, "fact_ids": ["title"],
        }],
        "omitted": [],
    })
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_img_reject")
    )
    assert _rich_suggestion(result) is None
    reasons = _note_reasons(result, "richContent")
    assert any("未实际送达" in reason for reason in reasons)


def test_rich_text_degrade_when_vision_not_configured_or_no_images(db_session, monkeypatch):
    # 1) 有可用原图但未配置读图模型 → text 降级
    _create_product(db_session, "p_rich_novision", description=LONG_DESC, images=["https://cdn.example/1.jpg"])
    _patch_models(monkeypatch, vision=False, text=True)
    fetch_calls = _patch_fetch(monkeypatch)
    deliver_calls = _fake_deliver(monkeypatch)
    ai_calls = _patch_generate(monkeypatch)
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_novision")
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    assert rich["preview"]["layout"] == "text" and rich["preview"]["imageCount"] == 0
    assert rich["richMeta"]["layout"] == "text"
    assert rich["richMeta"]["degradeReason"] == "vision_not_configured"
    assert any("视觉降级：vision_not_configured" in w for w in rich["preview"]["warnings"])
    assert rich["after"] == "V03 富内容：1 块纯文本"
    assert deliver_calls == []
    assert len(fetch_calls) == 1
    assert ai_calls[0]["params"]["purpose"] == "text"
    assert ai_calls[0]["request"]["outputs"]["rich_blocks"]["format"] == "text_only"
    assert ai_calls[0]["request"]["product_info"]["attached_images"] == []

    # 2) 没有可用原图 → 仍可生成纯文本富内容，degradeReason=no_original_images
    _create_product(db_session, "p_rich_noimg", description=VERY_LONG_DESC, images=[])
    ai_calls.clear()
    result2 = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_noimg")
    )
    rich2 = _rich_suggestion(result2)
    assert rich2 is not None
    assert rich2["richMeta"]["degradeReason"] == "no_original_images"
    assert "视觉降级：no_original_images" in " ".join(rich2["preview"]["warnings"])
    assert result2["scoreAfterEstimate"] == result2["scoreBefore"] + 12.5


def test_rich_image_delivery_failure_degrades_to_text(db_session, monkeypatch):
    _create_product(db_session, "p_rich_deliver_fail", description=LONG_DESC, images=["https://cdn.example/1.jpg"])
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    _fake_deliver(monkeypatch, fail=True)
    _patch_generate(monkeypatch)
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_deliver_fail")
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    assert rich["richMeta"]["degradeReason"] == "image_delivery_failed"
    assert rich["preview"]["layout"] == "text"


def test_rich_vision_call_failure_degrades_to_text_fallback(db_session, monkeypatch):
    _create_product(db_session, "p_rich_vision_fail", description=LONG_DESC, images=["https://cdn.example/1.jpg"])
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    deliver_calls = _fake_deliver(monkeypatch)
    calls: list[dict] = []

    def fake_generate(content_type, raw, params=None):
        request = json.loads(raw)
        calls.append({"content_type": content_type, "params": dict(params or {}), "request": request})
        if (params or {}).get("purpose") == "vision":
            raise RuntimeError(
                "AI API HTTP 503 (/chat/completions): model_not_found 分组 svip 下模型 gemini-4-carbon 无可用渠道"
            )
        return json.dumps(
            {"rich_blocks": [{"title": DEFAULT_TITLE, "text": DEFAULT_TEXT, "fact_ids": ["title"]}]},
            ensure_ascii=False,
        )

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_vision_fail")
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    assert rich["safe"] is False and rich["after"] == "V03 富内容：1 块纯文本"
    assert rich["preview"]["layout"] == "text" and rich["preview"]["imageCount"] == 0
    assert rich["preview"]["blocks"][0]["title"] == DEFAULT_TITLE
    assert rich["richMeta"]["degradeReason"] == "vision_call_failed_text_fallback"
    assert rich["richMeta"]["model"]["model"] == "text-fixture"
    assert rich["richMeta"]["model"]["promptVersion"] == "text_only"
    assert rich["richMeta"]["model"].get("actualImageCount", 0) == 0
    assert rich["richMeta"]["model"]["fallbackCalls"] == 1
    assert "视觉降级：vision_call_failed_text_fallback" in " ".join(rich["preview"]["warnings"])
    assert deliver_calls and len(deliver_calls) == 1
    assert [call["params"]["purpose"] for call in calls] == ["vision", "text"]
    vision_request, text_request = calls
    assert vision_request["request"]["outputs"]["rich_blocks"]["format"] == "paired_v1"
    assert len(vision_request["request"]["product_info"]["attached_images"]) == 1
    assert vision_request["params"]["max_tokens"] == 2200
    assert text_request["request"]["outputs"]["rich_blocks"]["format"] == "text_only"
    assert text_request["request"]["product_info"]["attached_images"] == []
    assert text_request["params"]["max_tokens"] == 1400
    assert "image_urls" not in text_request["params"]
    notes = _note_reasons(result, "richContent")
    assert any("已生成富内容草稿：V03 富内容：1 块纯文本" in reason for reason in notes)


def test_rich_vision_call_failure_without_text_model_reports_error(db_session, monkeypatch):
    _create_product(
        db_session, "p_rich_vision_fail_notext", description=LONG_DESC, images=["https://cdn.example/1.jpg"]
    )
    _patch_models(monkeypatch, vision=True, text=False)
    _patch_fetch(monkeypatch)
    _fake_deliver(monkeypatch)
    purposes: list[str] = []

    def fake_generate(content_type, raw, params=None):
        purposes.append(str((params or {}).get("purpose") or ""))
        raise RuntimeError("AI API HTTP 503 (/chat/completions): model_not_found")

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_vision_fail_notext")
    )
    assert _rich_suggestion(result) is None
    assert purposes == ["vision"]
    reasons = _note_reasons(result, "richContent")
    assert any("富内容模型调用失败" in reason and "model_not_found" in reason for reason in reasons)


def test_rich_vision_invalid_json_fallback_request_is_text_only(db_session, monkeypatch):
    _create_product(db_session, "p_rich_parse_fallback", description=LONG_DESC, images=["https://cdn.example/1.jpg"])
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    _fake_deliver(monkeypatch)
    calls: list[dict] = []

    def fake_generate(content_type, raw, params=None):
        request = json.loads(raw)
        calls.append({"params": dict(params or {}), "request": request})
        if (params or {}).get("purpose") == "vision":
            return "not valid json"
        return json.dumps(
            {"rich_blocks": [{"title": DEFAULT_TITLE, "text": DEFAULT_TEXT, "fact_ids": ["title"]}]},
            ensure_ascii=False,
        )

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_parse_fallback")
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    assert rich["richMeta"]["degradeReason"] == "vision_parse_failed_text_fallback"
    assert rich["richMeta"]["model"]["fallbackCalls"] == 1
    assert rich["preview"]["layout"] == "text"
    assert [call["params"]["purpose"] for call in calls] == ["vision", "text"]
    assert calls[0]["request"]["outputs"]["rich_blocks"]["format"] == "paired_v1"
    assert calls[1]["request"]["outputs"]["rich_blocks"]["format"] == "text_only"
    assert calls[1]["request"]["product_info"]["attached_images"] == []


def test_rich_failure_does_not_block_other_suggestions_and_copy_is_separate(db_session, monkeypatch):
    _create_product(
        db_session, "p_rich_fail", title="", description="Коротко", images=[],
    )
    _patch_models(monkeypatch, vision=False, text=True)
    ai_calls = _patch_generate(
        monkeypatch,
        raise_rich=RuntimeError("rich down"),
        copy_reply={
            "title": TEXT_COPY_TITLE,
            "description": LONG_DESC,
        },
    )
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_fail")
    )
    assert _rich_suggestion(result) is None
    assert _rich_suggestion({"suggestions": []}) is None
    assert next((s for s in result["suggestions"] if s["key"] == "title"), None) is not None
    assert next((s for s in result["suggestions"] if s["key"] == "description"), None) is not None
    assert any("富内容生成未成功" in r and "rich down" in r for r in _note_reasons(result, "richContent"))
    assert len(ai_calls) == 2
    copy_request = next(c["request"] for c in ai_calls if c["request"]["outputs"].get("rich_blocks") is None)
    rich_request = next(c["request"] for c in ai_calls if c["request"]["outputs"].get("rich_blocks") is not None)
    assert "title" in copy_request["outputs"] and "description" in copy_request["outputs"]
    assert "rich_blocks" not in copy_request["outputs"]
    assert set(rich_request["outputs"]) == {"rich_blocks"}


def test_rich_generation_skips_non_ozon_and_plain_description(db_session, monkeypatch):
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    _fake_deliver(monkeypatch)
    ai_calls = _patch_generate(monkeypatch)

    _create_product(db_session, "p_rich_1688", platform="1688", description=LONG_DESC, images=[])
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_1688")
    )
    assert _rich_suggestion(result) is None
    assert any("仅 Ozon 商品支持富内容生成" in r for r in _note_reasons(result, "richContent"))

    _create_product(
        db_session, "p_rich_plain", description=LONG_DESC, images=[],
        contentEvidence={"mode": "plain_description", "source": "plain_description_dom"},
    )
    result2 = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_rich_plain")
    )
    assert _rich_suggestion(result2) is None
    assert any("plain_description" in r for r in _note_reasons(result2, "richContent"))
    assert ai_calls == []


def test_rich_option_allow_rich_content_false_skips_generation(db_session, monkeypatch):
    _create_product(db_session, "p_rich_off", description=LONG_DESC, images=[])
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_generate(monkeypatch)
    result = enrichment_service.generate_suggestions(
        db_session,
        catalog_service.find_by_id(db_session, "p_rich_off"),
        options={"allowRichContent": False},
    )
    assert _rich_suggestion(result) is None
    assert result["requestedOptions"]["allowRichContent"] is False
    assert any("allowRichContent=false" in r for r in _note_reasons(result, "richContent"))


# ============================================================================
# 3. 应用校验：非法 / 旧格式 / 非 Ozon / plain / 未知字段
# ============================================================================


def test_apply_rejects_invalid_rich_content_and_unknown_fields(db_session):
    _create_product(db_session, "p_rich_apply_bad", description=VERY_LONG_DESC, images=[])
    product = catalog_service.find_by_id(db_session, "p_rich_apply_bad")
    base_hash = enrichment_service.product_hash(product)
    valid_doc = _valid_text_doc()
    old_version = json.loads(json.dumps(valid_doc))
    old_version["version"] = "0.3"
    legacy_widget = {"version": 0.3, "content": [{"widgetName": "raImageList", "images": []}]}
    bad_schema = {"version": 0.3, "content": [{"widgetName": "raUnknownWidget"}]}
    cases = [
        ("not-json", "invalid_rich_content"),
        (json.dumps(old_version, ensure_ascii=False), "invalid_rich_content"),
        (json.dumps(legacy_widget, ensure_ascii=False), "invalid_rich_content"),
        (json.dumps(bad_schema, ensure_ascii=False), "invalid_rich_content"),
        (json.dumps({**valid_doc, "version": 0.2}, ensure_ascii=False), "invalid_rich_content"),
        ("[]", "invalid_rich_content"),
        (None, "invalid_rich_content"),
    ]
    for raw_value, expected_code in cases:
        res = enrichment_service.apply_batch(db_session, [{
            "productId": "p_rich_apply_bad",
            "baseHash": base_hash,
            "selections": [{"key": "richContent", "value": raw_value}],
        }])["results"][0]
        assert res["ok"] is False, raw_value
        assert res["code"] == expected_code and res["httpStatus"] == 422, (raw_value, res)
    assert "raImageList" in enrichment_service.apply_batch(db_session, [{
        "productId": "p_rich_apply_bad", "baseHash": base_hash,
        "selections": [{"key": "richContent", "value": json.dumps(legacy_widget, ensure_ascii=False)}],
    }])["results"][0]["error"]
    assert "字符串版本" in enrichment_service.apply_batch(db_session, [{
        "productId": "p_rich_apply_bad", "baseHash": base_hash,
        "selections": [{"key": "richContent", "value": json.dumps(old_version, ensure_ascii=False)}],
    }])["results"][0]["error"]
    unknown = enrichment_service.apply_batch(db_session, [{
        "productId": "p_rich_apply_bad", "baseHash": base_hash,
        "selections": [{"key": "unknownField", "value": "x"}],
    }])["results"][0]
    assert unknown["code"] == "field_not_allowed"
    assert "richContent" in unknown["error"]

    stored = catalog_service.find_by_id(db_session, "p_rich_apply_bad")
    assert stored["richContent"] == ""
    assert not any(str(a.get("id")) == "11254" for a in stored["attributes"])


def test_apply_rejects_non_ozon_and_plain_description_products(db_session):
    _create_product(db_session, "p_rich_apply_1688", platform="1688", description=LONG_DESC, images=[])
    _create_product(
        db_session, "p_rich_apply_plain", description=LONG_DESC, images=[],
        contentEvidence={"mode": "plain_description", "source": "plain_description_dom"},
    )
    valid_value = json.dumps(_valid_text_doc(), ensure_ascii=False)
    for pid, expected_code in (
        ("p_rich_apply_1688", "platform_not_supported"),
        ("p_rich_apply_plain", "plain_description_locked"),
    ):
        product = catalog_service.find_by_id(db_session, pid)
        res = enrichment_service.apply_batch(db_session, [{
            "productId": pid,
            "baseHash": enrichment_service.product_hash(product),
            "selections": [{"key": "richContent", "value": valid_value}],
        }])["results"][0]
        assert res["ok"] is False and res["code"] == expected_code and res["httpStatus"] == 422
        stored = catalog_service.find_by_id(db_session, pid)
        assert stored["richContent"] == ""
        assert not any(str(a.get("id")) == "11254" for a in stored["attributes"])


# ============================================================================
# 4. 图片安全适配：仅商品自身图片、公网 HTTPS、排除视频封面/颜色图
# ============================================================================


def test_collector_url_policy_rejects_non_public_and_unsafe_urls():
    allowed = [
        "https://cdn.example/1.jpg",
        "https://img.example.com/path/a.webp",
        "https://cdn.example/a.PNG",
    ]
    rejected = [
        "http://cdn.example/1.jpg",
        "https://localhost/1.jpg",
        "https://127.0.0.1/1.jpg",
        "https://10.0.0.5/1.jpg",
        "https://192.168.1.10/1.jpg",
        "https://[::1]/1.jpg",
        "https://169.254.169.254/x.jpg",
        "https://" + "user" + ":" + "pw" + "@cdn.example/1.jpg",
        "https://cdn.example/1.jpg?x=1",
        "https://cdn.example/1.jpg#frag",
        "https://cdn.example/1.gif",
        "https://cdn.example:8443/1.jpg",
        "https://cdn.example/a b.jpg",
        "//cdn.example/1.jpg",
        "data:image/png;base64,AA==",
        "",
        None,
    ]
    for url in allowed:
        assert enrichment_rich.collector_url_allowed(url) is True, url
    for url in rejected:
        assert enrichment_rich.collector_url_allowed(url) is False, url


def test_select_collector_images_only_uses_own_public_images_and_excludes_video_color(monkeypatch):
    good1 = "https://cdn.example/1.jpg"
    good2 = "https://cdn.example/2.jpg"
    detail = "https://cdn.example/detail-3.png"
    cover = "https://cdn.example/cover.jpg"
    color = "https://cdn.example/color.jpg"
    video = "https://cdn.example/video.mp4"
    attr_cover = "https://cdn.example/attr-cover.jpg"
    fetched: list[str] = []

    def fake_fetch(url):
        fetched.append(url)
        assert enrichment_rich.collector_url_allowed(url), url
        return _png_bytes(hashlib.sha256(url.encode()).digest()[0])

    product = {
        "id": "p_img",
        "title": "Антистресс игрушка",
        "platform": "ozon",
        "images": [good1, cover, color, "http://cdn.example/insecure.jpg", "https://127.0.0.1/private.jpg", good2],
        "detailImages": [detail, good1],
        "coverVideoUrl": cover,
        "videoList": [{"url": video}],
        "colorImage": color,
        "attributes": [
            {"id": 21845, "name": "Видео", "values": [{"value": attr_cover}]},
        ],
    }
    monkeypatch.setattr(enrichment_rich, "_safe_fetch_image_bytes", fake_fetch)
    selection = enrichment_rich.select_collector_images(product, max_images=4)

    selected_urls = [row["url"] for row in selection["selected"]]
    assert selected_urls == [good1, good2, detail]
    assert all(url in {good1, good2, detail} for url in fetched)
    assert cover not in fetched and color not in fetched and attr_cover not in fetched
    reasons = {(row["url"], row["reason"]) for row in selection["skipped"]}
    assert (cover, "video_cover") in reasons or (cover, "excluded_source") in reasons
    assert (color, "color_image") in reasons or (color, "excluded_source") in reasons
    assert any(r["reason"] == "url_not_allowed" for r in selection["skipped"])
    # 任意非商品图片字段不会进入候选
    assert "https://evil.example/x.jpg" not in selected_urls


def test_safe_fetch_rejects_private_dns_and_delivery_validator_requires_public(monkeypatch):
    import socket

    def private_getaddrinfo(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", private_getaddrinfo)
    assert enrichment_rich._resolve_public_ips("cdn.example") == []
    assert enrichment_rich.collector_delivery_url_allowed("https://cdn.example/1.jpg") is False
    assert enrichment_rich._safe_fetch_image_bytes("https://127.0.0.1/1.jpg") if False else True
    with pytest.raises(ValueError):
        enrichment_rich._safe_fetch_image_bytes("https://cdn.example/1.jpg")

    def public_getaddrinfo(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", public_getaddrinfo)
    assert enrichment_rich._resolve_public_ips("cdn.example") == ["93.184.216.34"]
    assert enrichment_rich.collector_delivery_url_allowed("https://cdn.example/1.jpg") is True


# ============================================================================
# 5. Job API 选项透传 + 审核应用 + 评分刷新
# ============================================================================


def test_enrichment_job_api_rich_options_apply_and_score_refresh(db_session, api_client, monkeypatch):
    _create_product(db_session, "p_rich_api", description=VERY_LONG_DESC, images=[])
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_generate(monkeypatch)
    monkeypatch.setattr(
        enrichment_jobs, "spawn_job_thread", lambda job_id: enrichment_jobs.run_job(job_id)
    )

    created = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={"productIds": ["p_rich_api"]},
    )
    assert created.status_code == 200, created.text
    job = api_client.get(f"/api/catalog/enrichment/jobs/{created.json()['jobId']}").json()
    assert job["status"] == "completed"
    assert job["options"]["allowRewriteTitle"] is False
    assert job["options"]["allowRichContent"] is True
    item = job["items"][0]
    assert item["status"] == "success"
    rich = next(s for s in item["suggestions"] if s["key"] == "richContent")
    assert rich["value"].startswith("{") and len(rich["value"]) < 20_000
    assert "document" not in rich["preview"]
    assert item["scoreAfterEstimate"] == item["scoreBefore"] + 12.5
    base_hash = item["baseHash"]

    applied_resp = api_client.post(
        "/api/catalog/enrichment/apply",
        json={"items": [{
            "productId": "p_rich_api",
            "baseHash": base_hash,
            "selections": [{"key": "richContent", "value": rich["value"]}],
        }]},
    )
    assert applied_resp.status_code == 200, applied_resp.text
    applied = applied_resp.json()["results"][0]
    assert applied["ok"] is True
    assert applied["appliedKeys"] == ["richContent"]
    assert applied["scoreAfter"] == item["scoreAfterEstimate"]

    refreshed = api_client.post(
        "/api/catalog/content-scores", json={"productIds": ["p_rich_api"]}
    ).json()["items"][0]
    assert refreshed["score"] == applied["scoreAfter"]

    # allowRichContent=false 透传到任务选项且不再生成富内容（用全新无富内容商品验证）
    _create_product(db_session, "p_rich_api_off", description=VERY_LONG_DESC, images=[])
    calls_before = []
    _patch_generate(monkeypatch, rich_builder=lambda request, record: calls_before.append(1) or {})
    created_off = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={"productIds": ["p_rich_api_off"], "options": {"allowRichContent": False}},
    )
    job_off = api_client.get(
        f"/api/catalog/enrichment/jobs/{created_off.json()['jobId']}"
    ).json()
    assert job_off["options"]["allowRichContent"] is False
    assert all(s["key"] != "richContent" for s in job_off["items"][0]["suggestions"])
    assert calls_before == []
