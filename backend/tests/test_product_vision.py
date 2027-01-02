from __future__ import annotations

import json

import pytest

from erp.capabilities import product_attribute_ai, product_vision
from erp.modules.catalog import enrichment_service, service as catalog_service
from erp.modules.category.models import CategoryAttribute
from erp.modules.content_optimizer import attributes as ozon_attributes
from erp.modules.content_optimizer import service as optimizer_service
from erp.shared import ozon_client


def _delivered(urls):
    rows = []
    parts = []
    for index, url in enumerate(urls, start=1):
        fingerprint = url.rsplit("/", 1)[-1]
        rows.append({"originalUrl": url, "index": index, "image_id": f"p{index}",
                     "thumbSha256": fingerprint, "sha256": fingerprint})
        parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{index}"}})
    return {"delivered": rows, "parts": parts, "excluded": []}


def test_vision_cache_tracks_image_content_and_uses_only_delivered_facts(monkeypatch):
    product_vision._CACHE.clear()
    vision_calls = []
    image_order = ["https://fixture.example/red.jpg", "https://fixture.example/blue.jpg"]
    monkeypatch.setattr(product_vision.ai_config, "get_ai_config", lambda _purpose: {
        "provider": "fake", "base_url": "https://model.example/v1", "model": "vision-fixture",
        "api_protocol": "openai-chat", "api_key": "fixture",
    })
    monkeypatch.setattr(product_vision.ai_service, "deliver_images", lambda urls, **_kwargs: _delivered(urls))

    def generate(content_type, _text, params):
        vision_calls.append((content_type, params["purpose"]))
        return json.dumps({"facts": [
            {"kind": "color", "value": "красный", "image_index": 1, "evidence": "中心区域", "confidence": 0.94,
             "scope": "product"},
            {"kind": "material", "value": "金属", "image_index": 99, "evidence": "not delivered", "confidence": 0.99,
             "scope": "product"},
        ]})

    monkeypatch.setattr(product_vision.ai_service, "generate", generate)
    first = product_vision.analyze(product_vision.select_images(gallery=image_order))
    second = product_vision.analyze(product_vision.select_images(gallery=image_order[::-1]))

    assert vision_calls == [("product_vision", "vision")]
    assert first["status"] == second["status"] == "done"
    assert len(first["facts"]) == len(second["facts"]) == 1
    assert first["facts"][0]["usableForAttributes"] is True
    assert second["facts"][0]["imageIndex"] == 2
    assert second["cached"] is True


def test_vision_cache_is_safe_for_same_image_with_different_contexts(monkeypatch):
    product_vision._CACHE.clear()
    prompts = []
    images = product_vision.select_images(gallery=["https://fixture.example/context.jpg"])
    monkeypatch.setattr(product_vision.ai_config, "get_ai_config", lambda _purpose: {
        "provider": "fake", "base_url": "https://model.example/v1", "model": "vision-fixture",
        "api_protocol": "openai-chat", "api_key": "fixture",
    })
    monkeypatch.setattr(product_vision.ai_service, "deliver_images", lambda urls, **_kwargs: _delivered(urls))

    def generate(_content_type, prompt, _params):
        prompts.append(json.loads(prompt))
        return json.dumps({"facts": [{
            "kind": "color", "value": "черный", "image_index": 1, "evidence": "корпус изделия",
            "confidence": 0.92, "scope": "product",
        }]})

    monkeypatch.setattr(product_vision.ai_service, "generate", generate)
    shoes = product_vision.analyze(images, title="Black shoes", category="shoes")
    lighting = product_vision.analyze(images, title="Black lamp", category="lighting")

    prompt = json.dumps(prompts[0])
    assert len(prompts) == 1
    assert "title_hint" not in prompts[0] and "category_hint" not in prompts[0]
    assert "Black shoes" not in prompt and "shoes" not in prompt
    assert "Black lamp" not in prompt and "lighting" not in prompt
    assert shoes["facts"] == lighting["facts"]
    assert shoes["cached"] is False and lighting["cached"] is True


def test_vision_cache_reuses_same_image_and_same_product_context(monkeypatch):
    product_vision._CACHE.clear()
    calls = []
    images = product_vision.select_images(gallery=["https://fixture.example/same-context.jpg"])
    monkeypatch.setattr(product_vision.ai_config, "get_ai_config", lambda _purpose: {
        "provider": "fake", "base_url": "https://model.example/v1", "model": "vision-fixture",
        "api_protocol": "openai-chat", "api_key": "fixture",
    })
    monkeypatch.setattr(product_vision.ai_service, "deliver_images", lambda urls, **_kwargs: _delivered(urls))

    def generate(_content_type, _prompt, _params):
        calls.append("model")
        return json.dumps({"facts": [{
            "kind": "color", "value": "красный", "image_index": 1, "evidence": "панель изделия",
            "confidence": 0.93, "scope": "product",
        }]})

    monkeypatch.setattr(product_vision.ai_service, "generate", generate)
    first = product_vision.analyze(images, title="Desk lamp", category="lighting")
    second = product_vision.analyze(images, title="Desk lamp", category="lighting")

    assert calls == ["model"]
    assert first["facts"] == second["facts"]
    assert first["cached"] is False and second["cached"] is True


def test_vision_reports_missing_media_without_calling_model(monkeypatch):
    calls = []
    monkeypatch.setattr(product_vision.ai_config, "get_ai_config", lambda _purpose: calls.append("config"))
    result = product_vision.analyze([])
    assert result["status"] == "no_images"
    assert result["facts"] == []
    assert calls == []


@pytest.mark.parametrize(("error", "status"), [
    (RuntimeError("provider status 429"), "rate_limited"),
    (RuntimeError("gateway timeout"), "timeout"),
    (OSError("provider unavailable"), "vision_unavailable"),
])
def test_vision_model_failures_return_explicit_status(monkeypatch, error, status):
    product_vision._CACHE.clear()
    monkeypatch.setattr(product_vision.ai_config, "get_ai_config", lambda _purpose: {
        "provider": "fake", "base_url": "https://model.example/v1", "model": "vision-fixture",
        "api_protocol": "openai-chat", "api_key": "fixture",
    })
    monkeypatch.setattr(product_vision.ai_service, "deliver_images", lambda urls, **_kwargs: _delivered(urls))
    monkeypatch.setattr(product_vision.ai_service, "generate", lambda *_args: (_ for _ in ()).throw(error))

    result = product_vision.analyze(product_vision.select_images(gallery=["https://fixture.example/fail.jpg"]))

    assert result["status"] == status
    assert result["facts"] == []
    assert result["message"]


def test_vision_download_timeout_is_reported(monkeypatch):
    monkeypatch.setattr(product_vision.ai_config, "get_ai_config", lambda _purpose: {
        "provider": "fake", "base_url": "https://model.example/v1", "model": "vision-fixture",
        "api_protocol": "openai-chat", "api_key": "fixture",
    })
    monkeypatch.setattr(product_vision.ai_service, "deliver_images", lambda *_args, **_kwargs: {
        "delivered": [], "parts": [], "excluded": [{"reason": "download_failed:TimeoutError"}],
    })

    result = product_vision.analyze(product_vision.select_images(gallery=["https://fixture.example/slow.jpg"]))

    assert result["status"] == "timeout"
    assert result["excludedCount"] == 1


def test_visual_attribute_is_reviewable_only_when_fact_and_official_value_match():
    class Policy:
        def visual_value(self, field, fact, proposal):
            if fact["kind"] != "color" or proposal.get("option_ids") != [17]:
                return None
            if 17 not in {row["id"] for row in field["official_options"]}:
                return None
            return {"source": "visual", "fact_id": fact["id"], "image_index": fact["imageIndex"],
                    "confidence": fact["confidence"], "quote": fact["evidence"], "option_ids": [17]}

    requests = []

    def call(_kind, _text, _params):
        return json.dumps({"attributes": {"10096": {"source": "visual", "fact_id": "v1",
                                                       "confidence": 0.91, "option_ids": [17]}}})

    response = product_attribute_ai.generate({"sources": {}, "pending_attributes": [
        {"id": 10096, "name": "颜色", "kind": "dictionary", "official_options": [{"id": 17, "value": "Красный"}]},
    ]}, {"status": "done", "facts": [{"id": "v1", "kind": "color", "value": "красный", "evidence": "中心区域",
                                         "confidence": 0.94, "imageIndex": 1, "scope": "product",
                                         "usableForAttributes": True}]}, Policy(), call=call,
       parse=lambda raw: json.loads(raw), params={})

    assert response["attributes"]["10096"]["source"] == "visual"
    assert response["attributes"]["10096"]["image_index"] == 1
    assert response["attributes"]["10096"]["option_ids"] == [17]
    assert response["attributes"]["10096"]["confidence"] == 0.91


def test_attribute_contract_rejects_unavailable_visual_ids():
    class Policy:
        def visual_value(self, _field, _fact, _proposal):
            return None

    response = product_attribute_ai.generate({"sources": {}, "pending_attributes": [
        {"id": 600, "name": "颜色", "kind": "dictionary", "official_options": [{"id": 17, "value": "Красный"}]},
    ]}, {"status": "done", "facts": [{"id": "v1", "kind": "color", "value": "красный", "evidence": "中心区域",
                                         "confidence": 0.94, "imageIndex": 1, "scope": "product",
                                         "usableForAttributes": True}]}, Policy(),
       call=lambda *_args: json.dumps({"attributes": {"600": {"source": "visual", "fact_id": "v1",
                                                               "confidence": 0.95, "option_ids": [999]}}}),
       parse=lambda raw: json.loads(raw), params={})

    assert response["attributes"] == {}


def test_ozon_plan_receives_shared_visual_fact_and_keeps_dictionary_reviewable(monkeypatch):
    monkeypatch.setattr(ozon_client, "get_category_attributes", lambda *_args, **_kwargs: {"result": [
        {"id": 10096, "name": "Цвет", "type": "String", "dictionary_id": 1494},
    ]})
    monkeypatch.setattr(ozon_client, "get_attribute_values", lambda *_args, **_kwargs: {"result": [
        {"id": 17, "value": "Красный"},
    ]})
    vision = {"status": "done", "facts": [{"id": "v1", "kind": "color", "value": "красный",
                                             "evidence": "центральная часть изделия", "confidence": 0.93,
                                             "scope": "product", "imageIndex": 1, "usableForAttributes": True}],
              "unknown": []}
    calls = []

    def propose(payload):
        calls.append(payload)
        fact = payload["pending_attributes"][0]["visual_observations"][0]
        return product_attribute_ai.generate(
            {"sources": payload["sources"], "pending_attributes": payload["pending_attributes"],
             "visual_analysis": {"status": "done", "facts": vision["facts"]}}, vision,
            optimizer_service._OzonVisualPolicy(),
            call=lambda *_args: json.dumps({"attributes": {"10096": {
                "source": "visual", "fact_id": fact["fact_id"], "confidence": 0.91, "option_ids": [17],
            }}}),
            parse=json.loads, params={},
        )["attributes"]

    edits, report = ozon_attributes.build_plan(
        {"info": {"id": 10, "offer_id": "A-10", "name": "Товар"},
         "attr_info": {"id": 10, "offer_id": "A-10", "description_category_id": 44,
                       "type_id": 55, "attributes": []}, "description": {"description": ""}},
        {"groups": [{"key": "other_attributes", "improve_attributes": [{"id": 10096}]}]},
        {}, propose=propose, visual=vision,
    )

    field = report["fields"][0]
    assert len(calls) == 1
    assert calls[0]["pending_attributes"][0]["visual_observations"][0]["fact_id"] == "v1"
    assert edits == []
    assert field["status"] == "needs_review", field.get("reason")
    assert field["source"] == "image:1"
    assert field["dictionaryIds"] == [17]
    assert field["reviewable"] is True


def test_catalog_enrichment_passes_shared_visual_facts_before_attribute_generation(db_session, monkeypatch):
    db_session.add(CategoryAttribute(
        description_category_id=44, type_id=55, attribute_id=990301, name="Стиль изделия",
        name_zh="款式", name_ru="Стиль изделия", attr_type="String", is_required=1,
        is_collection=0, is_aspect=0, dictionary_id=0, max_value_count=0,
    ))
    db_session.flush()
    product = catalog_service.create_product(db_session, {
        "id": "visual-collection", "title": "Настольная лампа", "description": (
            "Компактная лампа для рабочего стола с направленным светом и удобной регулируемой опорой. "
            "Подходит для чтения, работы дома и аккуратного размещения на столе."
        ), "images": ["https://images.example/product.jpg"], "descriptionCategoryId": 44,
        "typeId": 55, "platform": "ozon", "attributes": [], "characteristics": [], "status": "unpublished",
    })
    visual = {"status": "done", "images": [{"index": 1, "role": "primary"}],
              "facts": [{"id": "v1", "kind": "style", "value": "современная форма", "evidence": "Контур корпуса",
                         "confidence": 0.95, "scope": "product", "imageIndex": 1,
                         "usableForAttributes": True}], "unknown": []}
    policy = enrichment_service._CatalogVisualPolicy()
    timeline = []

    def analyze(*_args, **_kwargs):
        timeline.append("vision")
        return visual

    monkeypatch.setattr(product_vision, "analyze", analyze)
    prompts = []

    def fake_generate(content_type, raw_request, _params=None):
        timeline.append("attribute_ai")
        prompts.append((content_type, json.loads(raw_request)))
        return json.dumps({"attributes": {"990301": {"source": "visual", "fact_id": "v1",
                                                       "confidence": 0.92, "value": "современная форма"}}})

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    result = enrichment_service.generate_suggestions(db_session, product, options={"allowRichContent": False})

    assert result["visualAnalysis"]["status"] == "done"
    assert timeline == ["vision", "attribute_ai"]
    assert len(prompts) == 1 and prompts[0][0] == "product_optimization"
    payload = prompts[0][1]
    assert payload["visual_analysis"]["facts"][0]["id"] == "v1"
    visual_candidate = next(row for row in payload["pending_attributes"] if row["id"] == 990301)
    assert visual_candidate.get("visual_observations")
    assert visual_candidate["visual_observations"][0]["fact_id"] == "v1"
    suggestion = next(row for row in result["suggestions"] if row["key"] == "attribute:990301")
    assert suggestion["safe"] is False
    assert suggestion["value"] == [{"value": "современная форма"}]
    assert suggestion["evidenceSource"]["type"] == "visual"
