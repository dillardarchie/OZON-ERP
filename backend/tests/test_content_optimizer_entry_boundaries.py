"""入口线后端边界回归：逐件动作、预检/建组校验、标题约束、自动路径就绪、终态语义。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from erp.modules.content_optimizer import batch, router as co_router, service
from erp.modules.content_optimizer.models import ContentOptimizeGroup, ContentOptimizeItem
from erp.modules.content_optimizer.scoring import service as scoring_service
from erp.modules.online_products import service as op_service
from erp.modules.online_products.models import OnlineProduct


class _InlineWorker:
    def __init__(self, target, args, **kwargs):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class _FailingWorker:
    def __init__(self, target, args, **kwargs):
        pass

    def start(self):
        raise RuntimeError("thread start exploded")


def _inline_worker(monkeypatch):
    monkeypatch.setattr(batch, "threading", SimpleNamespace(Thread=_InlineWorker))


def _seed(api_env, specs):
    session = api_env["factory"]()
    rows = []
    for index, spec in enumerate(specs):
        row = OnlineProduct(
            sku=spec.get("sku", f"SKU-{index}"),
            title=spec.get("title", f"商品{index}"),
            grp="3C", store=spec.get("store", "AI-18"), store_id=1,
            status="onsale", stock=5, content_score=50.0,
            ozon_product_id=spec.get("ozon_product_id", str(900 + index)),
            ozon_offer_id=spec.get("ozon_offer_id", f"OFF-{index}"),
        )
        session.add(row)
        rows.append(row)
    session.commit()
    ids = [row.id for row in rows]
    session.close()
    return ids


def _mock_ready(monkeypatch, *, hosting=True, local_ready=True, text_ok=True):
    from erp.modules.media import images as media_images
    from erp.shared import ai_config

    monkeypatch.setattr(op_service, "get_store_info", lambda *a, **k: ("cid", "key", "", 1))
    monkeypatch.setattr(ai_config, "get_purposes_summary", lambda: {
        "text": {"enabled": text_ok, "has_key": text_ok, "model": "fixture" if text_ok else "",
                 "resolved_provider": "fixture"},
        "vision": {"enabled": False, "has_key": False, "model": ""},
    })
    state = "ready" if local_ready else "unavailable"
    monkeypatch.setattr(co_router, "_probe_local_capabilities", lambda: (
        {"image_generation": state, "image_processing": state, "video": state},
        {"image_generation": state, "image_processing": state, "video": state},
    ))
    monkeypatch.setattr(media_images, "has_public_hosting", lambda: hosting)
    monkeypatch.setattr(co_router.media_plan, "template_options",
                        lambda session, template_id: ({"enableZoom": True}, f"模板{template_id}"))


def _capture_optimize_one(monkeypatch):
    calls: list[dict] = []

    def fake_optimize_one(session, item, flags, record=None, **kwargs):
        calls.append({"product_id": int(item["id"]), "flags": dict(flags or {})})
        return {"status": "skipped", "note": "test capture"}

    monkeypatch.setattr(service, "optimize_one", fake_optimize_one)
    return calls


def test_items_flags_isolated_per_product_and_sync_only(api_env, monkeypatch, db_session):
    ids = _seed(api_env, [{"sku": "A"}, {"sku": "B"}, {"sku": "C"}])
    a_id, b_id, c_id = ids
    _inline_worker(monkeypatch)
    _mock_ready(monkeypatch)
    calls = _capture_optimize_one(monkeypatch)
    body = {
        "items": [
            {"id": a_id, "flags": {"generateVideo": True}},
            {"id": b_id, "flags": {"optimizeAttributes": True}},
            {"id": c_id, "flags": {}},
        ],
        "flags": {"generateVideo": True, "optimizeAttributes": True, "skipOptimized": True},
    }
    client = api_env["client"]
    preflight = client.post("/api/content-optimizer/preflight", json=body)
    assert preflight.status_code == 200, preflight.text
    checked = preflight.json()
    assert checked["ready"] is True, checked["checks"]
    assert checked["resolvedIds"] == ids
    assert checked["syncOnlyIds"] == [c_id]

    response = client.post("/api/content-optimizer/batch", json=body)
    assert response.status_code == 200, response.text
    started = response.json()
    assert started["total"] == 2
    assert started["resolvedIds"] == ids
    assert started["syncOnlyIds"] == [c_id]

    by_id = {row["product_id"]: row["flags"] for row in calls}
    assert set(by_id) == {a_id, b_id}  # C 仅同步，不进入写入批次
    assert by_id[a_id]["generateVideo"] is True
    for key in service.ACTION_FLAG_KEYS - {"generateVideo"}:
        assert by_id[a_id][key] is False, (key, by_id[a_id])
    assert by_id[a_id]["skipOptimized"] is True
    assert "retouchTemplateId" not in by_id[a_id]
    assert by_id[b_id]["optimizeAttributes"] is True
    for key in service.ACTION_FLAG_KEYS - {"optimizeAttributes"}:
        assert by_id[b_id][key] is False, (key, by_id[b_id])
    assert by_id[b_id]["skipOptimized"] is True

    stored = {
        row.product_id: json.loads(row.flags)
        for row in db_session.query(ContentOptimizeItem).filter_by(group_id=started["groupId"]).all()
    }
    assert set(stored) == {a_id, b_id}
    assert stored[a_id]["generateVideo"] is True and stored[a_id]["optimizeAttributes"] is False
    assert stored[b_id]["optimizeAttributes"] is True and stored[b_id]["generateVideo"] is False
    progress = client.get(f"/api/content-optimizer/batch/progress/{started['groupId']}").json()
    assert progress["phase"] == "finished" and progress["awaitingConfirmation"] is False


def test_batch_missing_id_after_preflight_returns_409_without_groups(api_env, monkeypatch, db_session):
    ids = _seed(api_env, [{"sku": "P1"}, {"sku": "P2"}])
    p1, p2 = ids
    _mock_ready(monkeypatch)
    client = api_env["client"]
    req = {"ids": ids, "flags": {"optimizeAttributes": True}}
    preflight = client.post("/api/content-optimizer/preflight", json=req)
    assert preflight.status_code == 200, preflight.text
    assert preflight.json()["ready"] is True
    assert preflight.json()["resolvedIds"] == ids
    assert preflight.json()["missingIds"] == []

    db_session.query(OnlineProduct).filter(OnlineProduct.id == p2).delete()
    db_session.commit()

    after_preflight = client.post("/api/content-optimizer/preflight", json=req).json()
    assert after_preflight["ready"] is False
    assert after_preflight["resolvedIds"] == [p1]
    assert after_preflight["missingIds"] == [p2]
    assert any(check["key"] == "all_products_found" and not check["ok"]
               for check in after_preflight["checks"])

    response = client.post("/api/content-optimizer/batch", json=req)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["missingIds"] == [p2]
    assert db_session.query(ContentOptimizeGroup).count() == 0


def test_sync_only_items_preflight_and_batch_contract(api_env, monkeypatch, db_session):
    ids = _seed(api_env, [{"sku": "SYNC-1"}, {"sku": "SYNC-2"}])
    _mock_ready(monkeypatch)
    calls = _capture_optimize_one(monkeypatch)
    client = api_env["client"]
    body = {"items": [{"id": ids[0], "flags": {}}, {"id": ids[1], "flags": {}}]}
    preflight = client.post("/api/content-optimizer/preflight", json=body)
    assert preflight.status_code == 200, preflight.text
    checked = preflight.json()
    assert checked["ready"] is False
    assert checked["resolvedIds"] == ids
    assert checked["syncOnlyIds"] == ids
    selection = next(check for check in checked["checks"] if check["key"] == "selection")
    assert selection["ok"] is False

    response = client.post("/api/content-optimizer/batch", json=body)
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert detail["syncOnlyIds"] == ids
    assert calls == []
    assert db_session.query(ContentOptimizeGroup).count() == 0


def test_preflight_and_batch_report_missing_ids_and_skus(api_env, monkeypatch, db_session):
    _seed(api_env, [{"sku": "EXIST-1"}])
    _mock_ready(monkeypatch)
    client = api_env["client"]
    body = {"ids": [999999], "skus": ["NO-SUCH-SKU"]}
    preflight = client.post("/api/content-optimizer/preflight", json=body)
    assert preflight.status_code == 200, preflight.text
    checked = preflight.json()
    assert checked["ready"] is False
    assert checked["resolvedIds"] == []
    assert checked["missingIds"] == [999999]
    assert checked["missingSkus"] == ["NO-SUCH-SKU"]

    response = client.post("/api/content-optimizer/batch", json=body)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["missingIds"] == [999999]
    assert detail["missingSkus"] == ["NO-SUCH-SKU"]
    assert db_session.query(ContentOptimizeGroup).count() == 0


def test_legacy_ids_flags_request_expands_same_flags(api_env, monkeypatch, db_session):
    ids = _seed(api_env, [{"sku": "L1"}, {"sku": "L2"}])
    _inline_worker(monkeypatch)
    _mock_ready(monkeypatch)
    calls = _capture_optimize_one(monkeypatch)
    client = api_env["client"]
    response = client.post("/api/content-optimizer/batch",
                           json={"ids": ids, "flags": {"generateVideo": True}})
    assert response.status_code == 200, response.text
    started = response.json()
    assert started["total"] == 2 and started["syncOnlyIds"] == []
    by_id = {row["product_id"]: row["flags"] for row in calls}
    assert set(by_id) == set(ids)
    for flags in by_id.values():
        assert flags["generateVideo"] is True
        for key in service.ACTION_FLAG_KEYS - {"generateVideo"}:
            assert flags[key] is False
    stored = db_session.query(ContentOptimizeItem).filter_by(group_id=started["groupId"]).all()
    assert len(stored) == 2
    assert all(json.loads(row.flags)["generateVideo"] is True
               and json.loads(row.flags)["optimizeAttributes"] is False for row in stored)


def _auto_cards(id_a: int, id_b: int) -> dict[int, dict]:
    return {
        id_a: {
            "itemId": id_a, "sku": "A", "offerId": "OFF-A", "title": "A",
            "total": 50.0, "source": "official",
            "gaps": [
                {"module": "media", "code": "media.video", "deltaPoints": 18.0, "auto": True,
                 "action": {"type": "generate_video"}},
                {"module": "text", "code": "text.variant", "deltaPoints": 5.0, "auto": True,
                 "action": {"type": "variant_fill"}},
                {"module": "text", "code": "text.rewrite", "deltaPoints": 4.0, "auto": True,
                 "action": {"type": "rewrite_title"}},
            ],
        },
        id_b: {
            "itemId": id_b, "sku": "B", "offerId": "OFF-B", "title": "B",
            "total": 60.0, "source": "official",
            "gaps": [
                {"module": "other_attributes", "code": "other.attributes", "deltaPoints": 7.5,
                 "auto": True, "action": {"type": "attribute_suggest"}},
            ],
        },
    }


def test_auto_optimize_excludes_title_and_submits_complete_per_item_flags(api_env, monkeypatch, db_session):
    ids = _seed(api_env, [{"sku": "AUTO-A"}, {"sku": "AUTO-B"}])
    id_a, id_b = ids
    cards = _auto_cards(id_a, id_b)
    _inline_worker(monkeypatch)
    _mock_ready(monkeypatch)
    calls = _capture_optimize_one(monkeypatch)

    def fake_score(session, item, *, refresh=False):
        card = cards[int(item["id"])]
        return card

    monkeypatch.setattr(scoring_service, "score_item", fake_score)
    client = api_env["client"]
    response = client.post("/api/content-optimizer/auto-optimize",
                           json={"ids": ids, "dryRun": False})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["started"] is True and body["groupId"]
    assert "optimizeTitle" not in body["flags"]
    assert body["flags"].get("generateVideo") is True
    assert body["flags"].get("optimizeAttributes") is True
    assert body["readiness"]["ready"] is True
    rows = {row["id"]: row for row in body["items"]}
    assert rows[id_a]["actions"] == ["generate_video"]
    assert rows[id_b]["actions"] == ["attribute_suggest"]
    for row in body["items"]:
        assert "rewrite_title" not in row["actions"]
        assert "variant_fill" not in row["actions"]
        assert "optimizeTitle" not in row["actions"]

    by_id = {row["product_id"]: row["flags"] for row in calls}
    assert set(by_id) == set(ids)
    assert by_id[id_a]["generateVideo"] is True
    for key in service.ACTION_FLAG_KEYS - {"generateVideo"}:
        assert by_id[id_a][key] is False, (key, by_id[id_a])
    assert by_id[id_b]["optimizeAttributes"] is True
    for key in service.ACTION_FLAG_KEYS - {"optimizeAttributes"}:
        assert by_id[id_b][key] is False, (key, by_id[id_b])
    assert all(flags["optimizeTitle"] is False for flags in by_id.values())
    stored = {
        row.product_id: json.loads(row.flags)
        for row in db_session.query(ContentOptimizeItem).filter_by(group_id=body["groupId"]).all()
    }
    assert stored[id_a]["generateVideo"] is True and stored[id_a]["optimizeAttributes"] is False
    assert stored[id_b]["optimizeAttributes"] is True and stored[id_b]["generateVideo"] is False
    assert all(flags["optimizeTitle"] is False for flags in stored.values())


def test_auto_optimize_real_readiness_failure_blocks_without_group(api_env, monkeypatch, db_session):
    ids = _seed(api_env, [{"sku": "BLOCK-A"}, {"sku": "BLOCK-B"}])
    id_a, id_b = ids
    cards = _auto_cards(id_a, id_b)
    _inline_worker(monkeypatch)
    _mock_ready(monkeypatch, hosting=False)
    calls = _capture_optimize_one(monkeypatch)
    monkeypatch.setattr(scoring_service, "score_item",
                        lambda session, item, *, refresh=False: cards[int(item["id"])])
    client = api_env["client"]

    # 逐件预检：B 仅属性不能让 A 仅视频的素材托管依赖被忽略。
    preflight = client.post("/api/content-optimizer/preflight", json={
        "items": [
            {"id": id_a, "flags": {"generateVideo": True}},
            {"id": id_b, "flags": {"optimizeAttributes": True}},
        ],
    }).json()
    assert preflight["ready"] is False
    hosting = next(check for check in preflight["checks"] if check["key"] == "media_hosting")
    assert hosting["required"] is True and hosting["ok"] is False

    dry = client.post("/api/content-optimizer/auto-optimize",
                      json={"ids": ids, "dryRun": True})
    assert dry.status_code == 200, dry.text
    preview = dry.json()
    assert preview["started"] is False and preview["ready"] is False
    assert preview["readiness"]["ready"] is False
    assert any(check["key"] == "media_hosting" and check["required"] and not check["ok"]
               for check in preview["readiness"]["checks"])
    assert db_session.query(ContentOptimizeGroup).count() == 0

    blocked = client.post("/api/content-optimizer/auto-optimize",
                          json={"ids": ids, "dryRun": False})
    assert blocked.status_code == 409, blocked.text
    detail = blocked.json()["detail"]
    assert "未就绪" in detail["message"]
    assert any(check["key"] == "media_hosting" and check["required"] and not check["ok"]
               for check in detail["checks"])
    assert calls == []
    assert db_session.query(ContentOptimizeGroup).count() == 0


def test_complete_image_set_keeps_retouch_template(api_env, monkeypatch, db_session):
    ids = _seed(api_env, [{"sku": "IMG-1"}])
    product_id = ids[0]
    _inline_worker(monkeypatch)
    _mock_ready(monkeypatch)
    calls = _capture_optimize_one(monkeypatch)

    kept = service.normalize_flags({"completeImageSet": True, "retouchTemplateId": 7})
    assert kept["completeImageSet"] is True and kept["optimizeImages"] is False
    assert kept["retouchTemplateId"] == 7
    assert service.normalize_flags({"optimizeImages": True, "retouchTemplateId": 7})["retouchTemplateId"] == 7
    assert "retouchTemplateId" not in service.normalize_flags({"retouchTemplateId": 7})
    assert "retouchTemplateId" not in service.normalize_flags(
        {"completeImageSet": True, "optimizeImages": True, "retouchTemplateId": 0})

    client = api_env["client"]
    # 组级只传共享模板（同时夹带动作键验证不泄漏）；逐件只勾 completeImageSet。
    req = {
        "items": [{"id": product_id, "flags": {"completeImageSet": True}}],
        "flags": {"retouchTemplateId": 7, "optimizeImages": True},
    }
    preflight = client.post("/api/content-optimizer/preflight", json=req)
    assert preflight.status_code == 200 and preflight.json()["ready"], preflight.text
    response = client.post("/api/content-optimizer/batch", json=req)
    assert response.status_code == 200, response.text
    started = response.json()
    assert calls and calls[0]["product_id"] == product_id
    assert calls[0]["flags"]["completeImageSet"] is True
    assert calls[0]["flags"]["optimizeImages"] is False
    assert calls[0]["flags"].get("retouchTemplateId") == 7
    stored = db_session.query(ContentOptimizeItem).filter_by(group_id=started["groupId"]).one()
    stored_flags = json.loads(stored.flags)
    assert stored_flags["completeImageSet"] is True
    assert stored_flags.get("retouchTemplateId") == 7


def test_partial_group_dispatch_failure_keeps_created_group(api_env, monkeypatch, db_session):
    ids = _seed(api_env, [{"sku": "FAIL-1"}])
    _mock_ready(monkeypatch)
    monkeypatch.setattr(batch, "threading", SimpleNamespace(Thread=_FailingWorker))
    client = api_env["client"]
    response = client.post("/api/content-optimizer/batch",
                           json={"ids": ids, "flags": {"optimizeAttributes": True}})
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    group_ids = detail["groupIds"]
    assert len(group_ids) == 1 and detail["groupId"] == group_ids[0]
    assert db_session.query(ContentOptimizeGroup).count() == 1
    progress_resp = client.get(f"/api/content-optimizer/batch/progress/{group_ids[0]}")
    assert progress_resp.status_code == 200
    progress = progress_resp.json()
    assert progress["status"] == "failed" and progress["phase"] == "finished"
    assert progress["items"][0]["status"] == "failed"
    assert "线程启动失败" in progress["items"][0]["note"]


def test_finished_pending_progress_semantics(api_env, db_session):
    db_session.add(ContentOptimizeGroup(id="g-pending", status="finished_pending", total=1, flags="{}"))
    db_session.add(ContentOptimizeItem(group_id="g-pending", product_id=1, sku="S1", status="pending_submission",
                                       stage="confirming", flags="{}"))
    db_session.add(ContentOptimizeGroup(id="g-done", status="finished", total=1, flags="{}"))
    db_session.add(ContentOptimizeItem(group_id="g-done", product_id=2, sku="S2", status="done",
                                       stage="finished", flags="{}"))
    db_session.commit()
    client = api_env["client"]
    pending = client.get("/api/content-optimizer/batch/progress/g-pending").json()
    assert pending["status"] == "finished_pending"
    assert pending["phase"] == "pending_confirmation"
    assert pending["awaitingConfirmation"] is True
    assert pending["pending_submission"] == 1
    assert pending["settled"] == 0
    assert pending["percent"] == 75 and pending["percent"] < 100
    done = client.get("/api/content-optimizer/batch/progress/g-done").json()
    assert done["status"] == "finished"
    assert done["phase"] == "finished"
    assert done["awaitingConfirmation"] is False
    assert done["settled"] == 1 and done["percent"] == 100


def test_auto_gap_mapping_and_spec_exclude_title_rewrite(api_env):
    card = {"gaps": [
        {"module": "text", "code": "title.variant", "deltaPoints": 5.0, "auto": True,
         "action": {"type": "variant_fill"}},
        {"module": "text", "code": "title.rewrite", "deltaPoints": 4.0, "auto": True,
         "action": {"type": "rewrite_title"}},
        {"module": "media", "code": "media.video", "deltaPoints": 18.0, "auto": True,
         "action": {"type": "generate_video"}},
    ]}
    selected = scoring_service._auto_gaps(card)
    assert [gap["code"] for gap in selected] == ["media.video"]
    assert scoring_service.flags_for([card]) == {"generateVideo": True}
    actions = {row["type"]: row["auto"] for row in api_env["client"].get(
        "/api/content-optimizer/scoring/spec").json()["actions"]}
    assert actions["variant_fill"] is False
