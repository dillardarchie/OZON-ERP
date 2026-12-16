"""Draft workflow: generate preview without writes, explicit confirm, revalidation, rollback snapshot."""
from __future__ import annotations

import json
from copy import deepcopy

import pytest

from erp.modules.content_optimizer import service
from erp.modules.content_optimizer.models import ContentOptimizeDraft, ContentOptimizeRecord
from erp.modules.online_products import models as op_models
from erp.modules.online_products import service as op_service
from erp.shared import ai_config, ozon_client
from erp.shared.ozon_client import OzonAPIError

URLS = [f"https://ir.ozone.ru/s3/photo-{i}.jpg" for i in range(1, 5)]
OFFER = "OFF-DRAFT"
SKU = "9000001"


def _base_state():
    info = {
        "id": 501, "offer_id": OFFER, "sku": SKU, "name": "Кровать из джута",
        "price": "125.50", "old_price": "220", "currency_code": "CNY", "vat": "0.2",
        "primary_image": [URLS[0]], "images": URLS[1:],
        "color_image": "https://cdn.ozon.ru/swatch.jpg",
    }
    attrs = [
        {"id": 85, "complex_id": 0, "values": [{"value": "Марка", "dictionary_value_id": 42}]},
        {"id": 4191, "complex_id": 0, "values": [{"value": "Старое описание товара"}]},
        {"id": 4195, "complex_id": 0, "values": [{"value": "Второе описание"}]},
        {"id": 9002, "complex_id": 0, "values": [{"value": "Плетеное"}]},
    ]
    groups = [{"attributes": [
        {"id": 21837, "complex_id": 100001, "values": [{"value": "Видео товара"}]},
        {"id": 21841, "complex_id": 100001, "values": [{"value": "https://cdn.example.com/clip.mp4"}]},
    ]}]
    snapshot = {
        **info, "description_category_id": 44, "type_id": 55,
        "width": 120, "height": 80, "depth": 200, "weight": 500,
        "dimension_unit": "mm", "weight_unit": "g",
        "attributes": attrs, "complex_attributes": groups,
    }
    return {
        "info": info, "attr_info": snapshot, "description": {"description": "Старое описание товара"},
        "attrs": attrs, "client_id": "fixture", "api_key": "fixture",
        "catalog_dims": {}, "package_dims": {},
    }


def _set_live_rich(state, raw: str):
    attrs = list(state["attrs"])
    attrs = [row for row in attrs if str(row.get("id")) != "11254"]
    attrs.append({"id": 11254, "complex_id": 0, "values": [{"value": raw}]})
    state["attrs"] = attrs
    state["attr_info"]["attributes"] = attrs


def _drop_live_rich(state):
    attrs = [row for row in state["attrs"] if str(row.get("id")) != "11254"]
    state["attrs"] = attrs
    state["attr_info"]["attributes"] = attrs


@pytest.fixture()
def draft_env(api_env, db_session, monkeypatch):
    row = op_models.OnlineProduct(
        sku=SKU, title="Кровать из джута", ozon_product_id="501",
        ozon_offer_id=OFFER, store_id=1, content_score=65.0, status="selling",
    )
    db_session.add(row)
    db_session.commit()
    state = _base_state()
    ai_calls: list[dict] = []
    imports: list[dict] = []
    selections: list[int] = []
    delivery_calls: list[list[str]] = []

    monkeypatch.setattr(op_service, "get_store_info", lambda *a, **k: ("fixture", "fixture", "", 1))
    monkeypatch.setattr(service, "fetch_product_data", lambda session, item: deepcopy(state))
    monkeypatch.setattr(service, "confirm_import_task", lambda *a, **k: {"status": "done", "note": "ok"})
    monkeypatch.setattr(ozon_client, "get_category_attributes", lambda *a, **k: {"result": []})
    monkeypatch.setattr(ozon_client, "import_products", lambda items, **kw: (
        imports.extend(deepcopy(items)) or {"result": {"task_id": "T-501"}}))
    monkeypatch.setattr(ai_config, "get_purposes_summary", lambda: {
        "vision": {"enabled": True, "has_key": True, "model": "vision-model",
                   "provider": "relay", "resolved_provider": "relay", "api_protocol": "responses"},
        "text": {"enabled": True, "has_key": True, "model": "text-model",
                 "provider": "relay", "resolved_provider": "relay", "api_protocol": "responses"},
    })

    def fake_select(info, attrs, gallery, *, max_images=4, **kw):
        selections.append(len(gallery))
        selected = [{"id": f"p{i + 1}", "image_id": f"p{i + 1}", "index": i + 1, "url": url}
                    for i, url in enumerate(gallery[:max_images])]
        return {"selected": selected, "skipped": [], "targetCount": max_images,
                "validCount": len(selected), "manualReview": 1 <= len(selected) <= 2,
                "notes": [f"有效原图仅 {len(selected)} 张，将生成对应图文并标记人工复核。"]
                if len(selected) <= 2 else [], "skipped": []}

    monkeypatch.setattr(service.product_context, "select_original_images", fake_select)

    def fake_deliver(urls, *, limit=4, **kw):
        delivery_calls.append(list(urls))
        delivered = [
            {"image_id": f"p{i + 1}", "index": i + 1, "originalUrl": url, "url": url,
             "thumbSha256": f"thumb-{i + 1}", "thumbBytes": 100 + i, "sha256": f"sha-{i + 1}",
             "bytes": 1000 + i, "mime": "image/jpeg", "source": "inline",
             "thumbUrl": "data:image/jpeg;base64,AA=="}
            for i, url in enumerate(urls[:limit])
        ]
        return {"delivered": delivered, "parts": [], "excluded": []}

    from erp.shared import ai_service
    monkeypatch.setattr(ai_service, "deliver_images", fake_deliver)

    def fake_ai(content_type, text, params=None):
        params = params or {}
        request = json.loads(text)
        ai_calls.append({"request": request, "params": dict(params)})
        outputs = request.get("outputs") or {}
        reply = {}
        if outputs.get("rich_blocks"):
            attached = request.get("product_info", {}).get("attached_images") or []
            titles = ["Раздел первый", "Раздел второй", "Раздел третий", "Раздел четвёртый"]
            texts = [
                "Удобная модель для ежедневного использования.",
                "Прочное покрытие и аккуратные швы по краям.",
                "Компактные размеры подходят для дома и поездок.",
                "Простой уход и долгий срок службы изделия.",
            ]
            if attached:
                reply["rich_blocks"] = [
                    {"image_id": row["image_id"], "title": titles[i % 4],
                     "text": texts[i % 4], "fact_ids": ["title"]}
                    for i, row in enumerate(attached)
                ]
                reply["omitted"] = []
            else:
                reply["rich_blocks"] = [
                    {"title": "Описание", "text": "Удобная модель для ежедневного использования."}]
        if outputs.get("attributes"):
            reply["attributes"] = {}
        if outputs.get("title"):
            reply["title"] = "Новое название"
        if outputs.get("description"):
            reply["description"] = "Новое описание товара " * 40
        return json.dumps(reply, ensure_ascii=False)

    monkeypatch.setattr(service, "_call_ai", fake_ai)

    return {"client": api_env["client"], "row": row, "state": state,
            "ai_calls": ai_calls, "imports": imports, "selections": selections,
            "delivery_calls": delivery_calls, "db": api_env["factory"]}


def _create(client, body):
    return client.post("/api/content-optimizer/drafts", json=body)


def test_create_draft_preview_is_valid_and_never_writes(draft_env):
    client = draft_env["client"]
    response = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"],
                                "requestId": "create-1", "budget": {"maxImages": 4, "maxCalls": 1}})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "pending_review" and body["version"] == 1
    assert len(body["contentHash"]) == 64 and body["draftId"] == body["id"]
    assert body["actualImageCount"] == 4 and body["model"] == "vision-model"
    assert draft_env["imports"] == []

    detail = client.get(f"/api/content-optimizer/drafts/{body['id']}")
    assert detail.status_code == 200, detail.text
    detail = detail.json()
    document = detail["payload"]["document"]
    assert document["version"] == 0.3
    assert document["content"][0]["widgetName"] == "raShowcase"
    assert document["content"][0]["type"] == "chess"
    blocks = document["content"][0]["blocks"]
    assert len(blocks) == 4 and [b["img"]["src"] for b in blocks] == URLS
    assert [b["title"]["items"][0]["content"] for b in blocks] == [
        "Раздел первый", "Раздел второй", "Раздел третий", "Раздел четвёртый"]
    assert [b["reverse"] for b in blocks] == [False, True, False, True]
    assert detail["validation"]["valid"] and detail["validation"]["schema"] == "Draft7"
    assert detail["preview"]["documentVersion"] == 0.3
    assert [row["image_id"] for row in detail["payload"]["deliveredImages"]] == ["p1", "p2", "p3", "p4"]
    assert "thumbUrl" not in detail["payload"]["deliveredImages"][0]
    original = detail["payload"]["original"]
    assert original["richContent"]["exists"] is False
    assert original["title"] == "Кровать из джута"
    assert original["images"] == URLS
    assert original["attributeValues"]["4191"] == [{"value": "Старое описание товара"}]
    assert original["attributeValues"]["4195"] == [{"value": "Второе описание"}]
    assert detail["diff"]["preserved"] and detail["diff"]["beforeRichDigest"] == ""
    assert detail["confirmBlocker"] == ""
    assert draft_env["ai_calls"][0]["params"]["output_protocol"] == "paired_v1"
    assert "test" not in json.dumps(detail["payload"])

    replay = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"],
                              "requestId": "create-1", "budget": {"maxImages": 4, "maxCalls": 1}})
    assert replay.status_code == 200 and replay.json()["idempotent"] is True
    assert replay.json()["draftId"] == body["draftId"]
    assert len(draft_env["ai_calls"]) == 1

    conflict = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"],
                                "requestId": "create-1", "layout": "roll"})
    assert conflict.status_code == 409
    assert draft_env["imports"] == []


def test_confirm_submits_once_preserves_unrelated_fields_and_is_idempotent(draft_env):
    client = draft_env["client"]
    body = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"],
                            "requestId": "create-confirm"}).json()
    draft_id, version, content_hash = body["draftId"], body["version"], body["contentHash"]
    confirm_body = {"version": version, "contentHash": content_hash, "requestId": "confirm-1",
                    "reviewedBy": "operator"}
    first = client.post(f"/api/content-optimizer/drafts/{draft_id}/confirm", json=confirm_body)
    assert first.status_code == 200, first.text
    result = first.json()
    assert result["status"] == "pending_readback" and result["taskId"] == "T-501"
    assert result["idempotent"] is False
    assert len(draft_env["imports"]) == 1
    item = draft_env["imports"][0]
    assert item["offer_id"] == OFFER and item["primary_image"] == URLS[0]
    assert item["images"] == URLS[1:]
    fields = {field["id"]: field["values"] for field in item["attributes"]}
    assert fields[85] == [{"value": "Марка", "dictionary_value_id": 42}]
    assert fields[4191] == [{"value": "Старое описание товара"}]
    assert fields[4195] == [{"value": "Второе описание"}]
    assert fields[9002] == [{"value": "Плетеное"}]
    assert 21841 not in fields and 21845 not in fields  # complex video preserved separately
    rich_doc = json.loads(fields[11254][0]["value"])
    assert rich_doc["version"] == 0.3 and rich_doc["content"][0]["type"] == "chess"

    replay = client.post(f"/api/content-optimizer/drafts/{draft_id}/confirm", json=confirm_body)
    assert replay.status_code == 200 and replay.json()["idempotent"] is True
    assert replay.json()["taskId"] == "T-501" and len(draft_env["imports"]) == 1

    bad_hash = {**confirm_body, "contentHash": "0" * 64, "requestId": "confirm-2"}
    assert client.post(f"/api/content-optimizer/drafts/{draft_id}/confirm", json=bad_hash).status_code == 409
    bad_version = {**confirm_body, "version": 99, "requestId": "confirm-3"}
    assert client.post(f"/api/content-optimizer/drafts/{draft_id}/confirm", json=bad_version).status_code == 409
    new_request = {**confirm_body, "requestId": "confirm-4"}
    assert client.post(f"/api/content-optimizer/drafts/{draft_id}/confirm", json=new_request).status_code == 409
    assert len(draft_env["imports"]) == 1

    detail = client.get(f"/api/content-optimizer/drafts/{draft_id}").json()
    assert detail["status"] == "pending_readback" and detail["confirmed"] is True
    assert detail["canConfirm"] is False and detail["taskId"] == "T-501"


def test_confirm_revalidates_live_snapshot_gallery_and_identity(draft_env):
    client = draft_env["client"]
    body = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"]}).json()
    draft_id = body["draftId"]
    original_state = deepcopy(draft_env["state"])
    confirm = {"version": 1, "contentHash": body["contentHash"], "requestId": "r-1"}

    # Live 11254 appeared after the draft was generated.
    _set_live_rich(draft_env["state"], json.dumps({
        "version": 0.3, "content": [{"widgetName": "raTextBlock", "text": {
            "items": [{"type": "text", "content": "Новый текст"}]}}]}))
    response = client.post(f"/api/content-optimizer/drafts/{draft_id}/confirm", json=confirm)
    assert response.status_code == 409 and "11254" in response.json()["detail"]
    assert draft_env["imports"] == []

    # Restore but reorder gallery.
    draft_env["state"].clear(); draft_env["state"].update(deepcopy(original_state))
    reversed_gallery = list(reversed(URLS[1:]))
    draft_env["state"]["info"]["images"] = list(reversed_gallery)
    draft_env["state"]["attr_info"]["images"] = list(reversed_gallery)
    response = client.post(f"/api/content-optimizer/drafts/{draft_id}/confirm", json=confirm)
    assert response.status_code == 409 and "源图" in response.json()["detail"]

    draft_env["state"].clear(); draft_env["state"].update(deepcopy(original_state))
    draft_env["state"]["attr_info"]["type_id"] = 99
    response = client.post(f"/api/content-optimizer/drafts/{draft_id}/confirm", json=confirm)
    assert response.status_code == 409 and "身份" in response.json()["detail"]
    assert draft_env["imports"] == []


def test_existing_valid_rich_is_locked_until_explicit_regenerate(draft_env):
    client = draft_env["client"]
    valid = service.rich_content_ai.build_paired_rich_content(
        [{"image_id": "p1", "title": "Старый раздел", "text": "Старое описание раздела."}],
        [{"image_id": "p1", "url": URLS[0]}])
    _set_live_rich(draft_env["state"], json.dumps(valid, ensure_ascii=False))

    locked = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"]})
    assert locked.status_code == 409 and "有效富内容" in locked.json()["detail"]
    assert draft_env["imports"] == []

    created = _create(client, {"id": draft_env["row"].id,
                               "actions": ["rich_content", "regenerateRichContent"], "requestId": "regen-1"})
    assert created.status_code == 200, created.text
    body = created.json()
    detail = client.get(f"/api/content-optimizer/drafts/{body['draftId']}").json()
    assert detail["requiresExplicitOverwrite"] is True
    assert detail["payload"]["overwriteRequested"] is True
    assert detail["payload"]["original"]["richContent"]["valid"] is True
    assert json.loads(detail["payload"]["original"]["richContent"]["raw"])["version"] == 0.3
    assert detail["diff"]["beforeRichDigest"]

    # Explicit regenerate at generation time allows confirm after live digest re-check.
    other = service.rich_content_ai.build_paired_rich_content(
        [{"image_id": "p1", "title": "Другой раздел", "text": "Другое описание раздела."}],
        [{"image_id": "p1", "url": URLS[0]}])
    _set_live_rich(draft_env["state"], json.dumps(other, ensure_ascii=False))
    stale = client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json={
        "version": 1, "contentHash": body["contentHash"], "requestId": "regen-confirm"})
    assert stale.status_code == 409

    _set_live_rich(draft_env["state"], json.dumps(valid, ensure_ascii=False))
    ok = client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json={
        "version": 1, "contentHash": body["contentHash"], "requestId": "regen-confirm-2"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "pending_readback"
    assert len(draft_env["imports"]) == 1
    sent = {field["id"]: field["values"] for field in draft_env["imports"][0]["attributes"]}
    assert json.loads(sent[11254][0]["value"])["content"][0]["blocks"][0]["title"]["items"][0]["content"] == "Раздел первый"


@pytest.mark.parametrize("raw,status", [
    ("{broken", "corrupt"),
    ("", "empty"),
    ("null", "empty"),
    (json.dumps({"version": "0.3", "content": [
        {"widgetName": "raTextBlock", "text": {"items": [{"type": "text", "content": "Старый текст"}]}}]}),
     "legacy_string_version"),
    (json.dumps({"version": 0.3, "content": [
        {"widgetName": "raImageList", "images": ["https://cdn.ozon.ru/a.jpg"]}]}), "legacy_unsupported_widget"),
])
def test_corrupt_or_legacy_rich_is_previewed_backed_up_and_needs_explicit_overwrite(draft_env, raw, status):
    client = draft_env["client"]
    _set_live_rich(draft_env["state"], raw)
    created = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"]})
    assert created.status_code == 200, created.text
    body = created.json()
    detail = client.get(f"/api/content-optimizer/drafts/{body['draftId']}").json()
    assert detail["payload"]["original"]["richContent"]["status"] == status
    assert detail["payload"]["original"]["richContent"]["raw"] == raw
    assert detail["requiresExplicitOverwrite"] is True
    assert detail["confirmBlocker"]
    assert detail["validation"]["warnings"]

    blocked = client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json={
        "version": 1, "contentHash": body["contentHash"], "requestId": "c-blocked"})
    assert blocked.status_code == 409 and draft_env["imports"] == []

    # Live 11254 semantically mutated after draft => digest conflict even with overwrite flag.
    try:
        parsed = json.loads(raw)
    except ValueError:
        mutated = raw + "changed"
    else:
        parsed = deepcopy(parsed)
        if isinstance(parsed, dict):
            parsed["content"] = list(parsed.get("content") or []) + [
                {"widgetName": "raTextBlock", "text": {"items": [{"type": "text", "content": "Другой текст"}]}}]
            mutated = json.dumps(parsed, ensure_ascii=False)
        else:
            mutated = raw + "changed"
    _set_live_rich(draft_env["state"], mutated)
    changed = client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json={
        "version": 1, "contentHash": body["contentHash"], "requestId": "c-changed", "overwriteExisting": True})
    assert changed.status_code == 409 and draft_env["imports"] == []

    _set_live_rich(draft_env["state"], raw)
    ok = client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json={
        "version": 1, "contentHash": body["contentHash"], "requestId": "c-ok", "overwriteExisting": True})
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "pending_readback" and len(draft_env["imports"]) == 1


def test_confirm_unknown_write_state_never_resends(draft_env, monkeypatch):
    client = draft_env["client"]
    body = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"]}).json()
    calls = []

    def timeout_import(items, **kw):
        calls.append(items)
        raise OzonAPIError("请求超时，未收到回执", status_code=None)

    monkeypatch.setattr(ozon_client, "import_products", timeout_import)
    confirm = {"version": 1, "contentHash": body["contentHash"], "requestId": "unknown-1"}
    first = client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json=confirm)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "unknown" and "不会自动重发" in first.json()["message"]
    assert len(calls) == 1

    replay = client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json=confirm)
    assert replay.status_code == 200 and replay.json()["status"] == "unknown"
    assert replay.json()["idempotent"] is True and len(calls) == 1
    second = client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json={
        **confirm, "requestId": "unknown-2"})
    assert second.status_code == 409 and len(calls) == 1
    detail = client.get(f"/api/content-optimizer/drafts/{body['draftId']}").json()
    assert detail["status"] == "unknown" and "不会自动重发" in detail["confirmBlocker"]


def test_confirm_rejected_by_ozon_is_definite_failure_and_draft_remains_auditable(draft_env, monkeypatch):
    client = draft_env["client"]
    body = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"]}).json()

    def reject(items, **kw):
        raise OzonAPIError("bad request", status_code=422)

    monkeypatch.setattr(ozon_client, "import_products", reject)
    first = client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json={
        "version": 1, "contentHash": body["contentHash"], "requestId": "reject-1"})
    assert first.status_code == 200 and first.json()["status"] == "failed"
    detail = client.get(f"/api/content-optimizer/drafts/{body['draftId']}").json()
    assert detail["status"] == "failed" and detail["payload"]["document"]["version"] == 0.3
    assert detail["payload"]["original"]["richContent"]["exists"] is False


def test_api_validation_and_limits(draft_env):
    client = draft_env["client"]
    assert _create(client, {"actions": ["rich_content"]}).status_code == 422
    assert _create(client, {"id": draft_env["row"].id, "actions": ["images"]}).status_code == 422
    assert _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"],
                           "budget": {"maxImages": 1}, "imageIds": ["p1", "p2"]}).status_code == 422
    assert _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"],
                           "budget": {"maxCalls": 0}}).status_code == 422
    assert _create(client, {"id": 99999, "actions": ["rich_content"]}).status_code == 404
    body = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"]}).json()
    for payload in (
        {"version": 1, "contentHash": body["contentHash"]},
        {"version": 1, "contentHash": "short", "requestId": "r"},
        {"version": 1, "contentHash": body["contentHash"], "requestId": "x" * 129},
    ):
        assert client.post(f"/api/content-optimizer/drafts/{body['draftId']}/confirm", json=payload).status_code in {409, 422}
    assert client.get("/api/content-optimizer/drafts/99999").status_code == 404
    # New version can be generated from a pending draft.
    next_body = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"],
                                 "baseDraftId": body["draftId"]}).json()
    assert next_body["version"] == 2 and next_body["draftId"] != body["draftId"]


def test_draft_image_ids_only_accept_current_sku_originals(draft_env):
    client = draft_env["client"]
    response = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"],
                                "imageIds": ["https://evil.example/a.jpg"]})
    assert response.status_code == 422
    only_two = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"],
                                "imageIds": [URLS[0], URLS[2]]})
    assert only_two.status_code == 200, only_two.text
    body = only_two.json()
    assert body["actualImageCount"] == 2
    detail = client.get(f"/api/content-optimizer/drafts/{body['draftId']}").json()
    assert detail["payload"]["selection"]["manualReview"] is True
    assert [b["img"]["src"] for b in detail["payload"]["document"]["content"][0]["blocks"]] == [URLS[0], URLS[2]]


def test_zero_eligible_images_skips_with_suggestion(draft_env, monkeypatch):
    client = draft_env["client"]
    monkeypatch.setattr(service.product_context, "select_original_images", lambda *a, **k: {
        "selected": [], "skipped": [{"url": URLS[0], "reason": "download_failed"}], "targetCount": 4,
        "validCount": 0, "manualReview": False,
        "notes": ["缺少可用于图文的清晰原图，请补充原图后再生成。"], "needsManualReview": False,
    })
    response = _create(client, {"id": draft_env["row"].id, "actions": ["rich_content"]})
    assert response.status_code == 422 and "补充" in response.json()["detail"]
    assert draft_env["ai_calls"] == [] and draft_env["imports"] == []


def test_ozon_write_clients_force_single_attempt(monkeypatch):
    attempts = []

    def post(url, **kw):
        attempts.append(url)
        raise ozon_client.requests.exceptions.Timeout("socket timeout")

    monkeypatch.setattr(ozon_client.requests, "post", post)
    for func in (ozon_client.import_products, ozon_client.update_product_attributes):
        attempts.clear()
        with pytest.raises(OzonAPIError):
            func([{"offer_id": "X"}], client_id="c", api_key="k", timeout=0.1)
        assert len(attempts) == 1
