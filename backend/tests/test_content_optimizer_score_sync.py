"""Expected-score automatic sync: scheduling, due batches, settlement, retry, manual refresh."""
from __future__ import annotations

from datetime import datetime, timedelta
import json

import pytest

from erp.modules.content_optimizer import score_sync, service as optimizer_service
from erp.modules.content_optimizer.models import ContentOptimizeRecord
from erp.modules.online_products import service as op_service
from erp.shared import ozon_client


def _product(db, *, store_id=1, pid="1001", offer="OFF-1", sku="1001", score=59.5):
    return op_service.upsert(db, {
        "store_id": store_id, "ozon_product_id": pid, "ozon_offer_id": offer,
        "sku": sku, "title": f"商品 {sku}", "content_score": score, "status": "onsale",
    })


def _record(db, product, *, status="done", before=59.5, after=None, expected=77.5,
            state="pending", due_at=None, finished_at=None, last_at=None, attempts=0,
            error="", settled_at=None, report_after=None):
    if finished_at is None:
        finished_at = datetime(2026, 12, 17, 11, 0, 0)
    row = ContentOptimizeRecord(
        store_id=product["storeId"], sku=product["sku"], offer_id=product["ozonOfferId"],
        ozon_product_id=product["ozonProductId"], status=status,
        rating_before=before, rating_after=after, score_expected=expected,
        score_sync_state=state, score_sync_due_at=due_at, finished_at=finished_at,
        score_sync_last_at=last_at, score_sync_attempts=attempts, score_sync_error=error,
        score_sync_settled_at=settled_at,
        report_after=report_after if report_after is not None else json.dumps({
            "version": 1, "sku": product["sku"],
            "card": {"status": "done"}, "attributes": {"status": "verified"},
            "scorePlan": {"before": before, "expected": expected},
        }),
    )
    db.add(row)
    db.flush()
    return row


def _listing(api_client):
    response = api_client.get("/api/online-products")
    assert response.status_code == 200, response.text
    return {row["id"]: row for row in response.json()["list"]}


def _groups(score=70.0, weight=100):
    return [
        {"key": "media", "weight": 45, "rating": score, "improve_at_least": 0, "improve_attributes": []},
        {"key": "text", "weight": 25, "rating": score, "improve_at_least": 0, "improve_attributes": []},
        {"key": "other_attributes", "weight": 30, "rating": score, "improve_at_least": 0, "improve_attributes": []},
    ]


def _stores(monkeypatch, mapping):
    monkeypatch.setattr(op_service, "get_store_info",
                        lambda session, store_id: mapping.get(store_id, (None, None, "", None)))


def _rating_api(monkeypatch, handler):
    calls = []

    def fake(ids, **kwargs):
        calls.append((list(ids), kwargs.get("client_id"), kwargs.get("api_key")))
        return handler(list(ids), kwargs.get("client_id"), kwargs.get("api_key"))

    monkeypatch.setattr(ozon_client, "get_product_content_ratings", fake)
    return calls


def test_finish_with_confirmed_write_creates_pending_task_and_pending_review_does_not(
        api_env, monkeypatch, db_session):
    row = _product(db_session, score=59.5)
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **k: [])

    def fake_fetch(session, item):
        return {
            "client_id": "cid", "api_key": "key",
            "info": {"name": "Товар", "sku": row["sku"], "primary_image": "https://c/1.jpg",
                     "images": [f"https://c/{i}.jpg" for i in range(1, 9)]},
            "attr_info": {"description_category_id": 1, "type_id": 1,
                          "attributes": [{"id": "21841", "values": [{"value": "v"}]}]},
            "description": {"description": "д" * 600, "rich_content_json": "{\"content\":[]}"},
            "attrs": [{"id": "21841", "values": [{"value": "v"}]},
                      {"id": "4191", "values": [{"value": "д" * 600}]}],
        }

    monkeypatch.setattr(optimizer_service, "fetch_product_data", fake_fetch)
    from erp.shared import ai_config
    monkeypatch.setattr(ai_config, "get_purposes_summary",
                        lambda: {"text": {"enabled": True, "has_key": True, "model": "fixture"}})
    monkeypatch.setattr(optimizer_service, "_call_ai", lambda *a, **k: json.dumps({"title": "Новое название"}))
    monkeypatch.setattr(optimizer_service, "write_back",
                        lambda *a, **k: {"changed": True, "taskId": "t1"})
    monkeypatch.setattr(optimizer_service, "confirm_import_task",
                        lambda *a, **k: {"status": "done", "note": "ok"})
    monkeypatch.setattr(optimizer_service, "_score_projection",
                        lambda card, platform, done: {"before": 59.5, "expected": 77.5})

    client = api_env["client"]
    response = client.post("/api/content-optimizer/optimize-one",
                           json={"id": row["id"], "flags": {"optimizeTitle": True}})
    assert response.status_code == 200, response.text
    db_session.expire_all()
    record = db_session.query(ContentOptimizeRecord).order_by(ContentOptimizeRecord.id.desc()).first()
    assert record.status == "done"
    assert record.score_expected == 77.5
    assert record.score_sync_state == "pending"
    assert record.score_sync_attempts == 0 and record.score_sync_last_at is None
    assert timedelta(seconds=300) <= (record.score_sync_due_at - record.finished_at) <= timedelta(seconds=330)
    listed = _listing(client)
    status = listed[row["id"]]["optimizationStatus"]
    assert status["scoreExpected"] == 77.5 and status["scoreSynced"] is False
    assert status["scoreSyncState"] == "pending"

    # Rich-content draft awaiting review: card confirmed but no real online write of the pending item.
    row2 = _product(db_session, pid="1002", offer="OFF-2", sku="1002", score=50.0)
    db_session.commit()
    monkeypatch.setattr(optimizer_service, "_has_pending_draft", lambda platform: True)
    response = client.post("/api/content-optimizer/optimize-one",
                           json={"id": row2["id"], "flags": {"optimizeTitle": True}})
    assert response.status_code == 200, response.text
    db_session.expire_all()
    record2 = db_session.query(ContentOptimizeRecord).filter_by(sku="1002").one()
    assert record2.status == "pending_review"
    assert record2.score_sync_state in ("", None)
    assert record2.score_expected is None
    assert "scorePlan" not in json.loads(record2.report_after or "{}")
    listed2 = _listing(client)
    assert "scoreExpected" not in (listed2[row2["id"]]["optimizationStatus"] or {})


def test_due_filter_batches_by_store_and_chunks_120_skus(api_env, monkeypatch, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    first_id = None
    for index in range(120):
        sku = str(1000 + index)
        product = _product(db_session, pid=str(2000 + index), offer=f"OFF-{index}", sku=sku, score=59.5)
        if first_id is None:
            first_id = product["id"]
        _record(db_session, product, due_at=now, finished_at=now - timedelta(minutes=10))
    future_product = _product(db_session, pid="2999", offer="OFF-FUTURE", sku="9999", score=50.0)
    _record(db_session, future_product, due_at=now + timedelta(seconds=120), finished_at=now)
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    calls = _rating_api(monkeypatch, lambda ids, cid, key: [
        {"sku": int(sku), "rating": 80.0, "groups": _groups(80.0)} for sku in ids
    ])

    summary = score_sync.run_due(db_session, now=now)
    assert summary["claimed"] == 120 and summary["synced"] == 120
    assert len(calls) == 2
    assert len(calls[0][0]) == 100 and len(calls[1][0]) == 20
    assert calls[0][1:] == ("cid", "key")
    assert sorted(calls[0][0] + calls[1][0]) == list(range(1000, 1120))

    db_session.expire_all()
    synced = db_session.query(ContentOptimizeRecord).filter_by(
        score_sync_state="synced").all()
    assert len(synced) == 120
    assert all(record.rating_after == 80.0 and record.score_sync_settled_at == now for record in synced)
    future = db_session.query(ContentOptimizeRecord).filter_by(sku="9999").one()
    assert future.score_sync_state == "pending" and future.score_sync_attempts == 0
    cached = op_service.find_by_id(db_session, first_id)
    assert cached["contentScore"] == 80.0
    assert cached["contentGroups"]["rating"] == 80.0
    assert cached["contentGroups"]["groups"]
    assert cached["lastSyncedAt"]


def test_store_isolation_and_strict_sku_matching_never_cross_updates(api_env, monkeypatch, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    a = _product(db_session, store_id=1, pid="3001", offer="A", sku="111", score=59.5)
    b = _product(db_session, store_id=2, pid="3101", offer="B", sku="111", score=50.0)
    c = _product(db_session, store_id=1, pid="3002", offer="C", sku="222", score=55.0)
    ra = _record(db_session, a, before=50.0, expected=70.0, due_at=now)
    rb = _record(db_session, b, before=50.0, expected=70.0, due_at=now)
    rc = _record(db_session, c, before=55.0, expected=75.0, due_at=now)
    db_session.commit()
    _stores(monkeypatch, {1: ("c1", "k1", "", 1), 2: ("c2", "k2", "", 2)})

    def handler(ids, client_id, api_key):
        if client_id == "c1":
            return [{"sku": 111, "rating": 65.5, "groups": _groups(65.5)},
                    {"sku": 222, "rating": 70.0, "groups": _groups(70.0)}]
        return [{"sku": 111, "rating": 88.0, "groups": _groups(88.0)},
                {"sku": 333, "rating": 99.0, "groups": _groups(99.0)}]

    calls = _rating_api(monkeypatch, handler)
    summary = score_sync.run_due(db_session, now=now)
    assert summary["synced"] == 3
    assert {(call[1], tuple(call[0])) for call in calls} == {("c1", (111, 222)), ("c2", (111,))}
    db_session.expire_all()
    assert db_session.get(ContentOptimizeRecord, ra.id).rating_after == 65.5
    assert db_session.get(ContentOptimizeRecord, rb.id).rating_after == 88.0
    assert db_session.get(ContentOptimizeRecord, rc.id).rating_after == 70.0
    assert op_service.find_by_id(db_session, a["id"])["contentScore"] == 65.5
    assert op_service.find_by_id(db_session, b["id"])["contentScore"] == 88.0
    assert op_service.find_by_id(db_session, c["id"])["contentScore"] == 70.0


@pytest.mark.parametrize("official", [70.0, 80.0, 77.5])
def test_changed_official_score_settles_synced_and_updates_official_cache(
        api_env, monkeypatch, db_session, official):
    now = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    record = _record(db_session, product, before=59.5, expected=77.5, due_at=now)
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    _rating_api(monkeypatch, lambda ids, cid, key: [
        {"sku": 1001, "rating": official, "groups": _groups(official)}])

    summary = score_sync.run_due(db_session, now=now)
    assert summary["synced"] == 1
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "synced" and saved.score_sync_settled_at == now
    assert saved.rating_after == official and saved.score_sync_error == ""
    cached = op_service.find_by_id(db_session, product["id"])
    assert cached["contentScore"] == official
    assert cached["contentGroups"]["rating"] == official
    assert cached["contentGroups"]["groups"]
    status = _listing(api_env["client"])[product["id"]]["optimizationStatus"]
    assert status["scoreSynced"] is True and status["scoreExpected"] is None
    assert status["scoreActual"] == official and status["scoreSyncState"] == "synced"
    history = api_env["client"].get(f"/api/content-optimizer/history?skus=1001").json()["items"][0]
    assert history["scoreSynced"] is True and history["scoreExpected"] is None
    assert history["scoreActual"] == official and history["scoreSyncState"] == "synced"
    assert history["ratingAfter"] == official
    # Progress rows carry the same settled contract.
    from erp.modules.content_optimizer import batch
    from erp.modules.content_optimizer.models import ContentOptimizeGroup, ContentOptimizeItem
    db_session.add(ContentOptimizeGroup(id="g1", status="finished", total=1, done=1))
    db_session.flush()
    db_session.add(ContentOptimizeItem(group_id="g1", record_id=saved.id, product_id=product["id"],
                                      sku="1001", offer_id="OFF-1", status="done"))
    db_session.commit()
    progress = batch.progress("g1", db_session)
    item = progress["items"][0]
    assert item["scoreSynced"] is True and item["scoreExpected"] is None
    assert item["scoreActual"] == official and item["scoreSyncState"] == "synced"


def test_same_score_waits_grace_then_settles_unchanged_and_clears_projection(
        api_env, monkeypatch, db_session):
    due = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    record = _record(db_session, product, before=59.5, expected=77.5, due_at=due)
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    calls = _rating_api(monkeypatch, lambda ids, cid, key: [
        {"sku": 1001, "rating": 59.5, "groups": _groups(59.5)}])

    score_sync.run_due(db_session, now=due)
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "pending"
    assert saved.score_sync_last_at == due and saved.score_sync_attempts == 1
    assert saved.score_sync_due_at == due and saved.rating_after is None
    assert len(calls) == 1
    status = _listing(api_env["client"])[product["id"]]["optimizationStatus"]
    assert status["scoreSynced"] is False and status["scoreExpected"] == 77.5
    assert status["scoreSyncState"] == "pending" and status["scoreSyncLastAt"] == "2026-12-17 12:00:00"

    # Backoff gate: 30s later is still before the 60s retry interval for unchanged checks.
    score_sync.run_due(db_session, now=due + timedelta(seconds=30))
    assert len(calls) == 1

    # Before the grace boundary (due + 600s) remains pending and retries after 60s.
    score_sync.run_due(db_session, now=due + timedelta(seconds=599))
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "pending" and saved.score_sync_attempts == 2
    assert saved.rating_after is None
    cached = op_service.find_by_id(db_session, product["id"])
    assert cached["contentScore"] == 59.5  # still not treated as settled

    score_sync.run_due(db_session, now=due + timedelta(seconds=601))
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "unchanged" and saved.score_sync_settled_at == due + timedelta(seconds=601)
    assert saved.rating_after is None
    assert saved.score_sync_error == ""
    cached = op_service.find_by_id(db_session, product["id"])
    assert cached["contentScore"] == 59.5 and cached["contentGroups"]["rating"] == 59.5
    assert cached["contentGroups"]["groups"]
    status = _listing(api_env["client"])[product["id"]]["optimizationStatus"]
    assert status["scoreSynced"] is True and status["scoreExpected"] is None
    assert status["scoreActual"] == 59.5 and status["scoreSyncState"] == "unchanged"
    history = api_env["client"].get("/api/content-optimizer/history?skus=1001").json()["items"][0]
    assert history["ratingAfter"] is None and history["scoreSynced"] is True
    assert history["scoreExpected"] is None and history["scoreSyncState"] == "unchanged"


def test_grace_period_is_configurable(monkeypatch, db_session):
    monkeypatch.setenv("CONTENT_SCORE_SYNC_UNCHANGED_GRACE_SECONDS", "0")
    due = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    record = _record(db_session, product, before=59.5, expected=77.5, due_at=due)
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    _rating_api(monkeypatch, lambda ids, cid, key: [
        {"sku": 1001, "rating": 59.5, "groups": _groups(59.5)}])
    score_sync.run_due(db_session, now=due)
    db_session.expire_all()
    assert db_session.get(ContentOptimizeRecord, record.id).score_sync_state == "unchanged"


def test_failures_backoff_then_failed_keeps_expected_and_manual_refresh_recovers(
        api_env, monkeypatch, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    record = _record(db_session, product, before=59.5, expected=77.5, due_at=now,
                     finished_at=now - timedelta(minutes=5))
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    mode = {"fail": True, "rating": 70.0, "calls": 0}

    def ratings(ids, **kwargs):
        mode["calls"] += 1
        if mode["fail"]:
            raise ozon_client.OzonAPIError("temporary unavailable", 503)
        return [{"sku": 1001, "rating": mode["rating"], "groups": _groups(mode["rating"])}]

    monkeypatch.setattr(ozon_client, "get_product_content_ratings", ratings)

    score_sync.run_due(db_session, now=now)
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "pending" and saved.score_sync_attempts == 1
    assert saved.score_sync_due_at == now + timedelta(seconds=30)
    assert saved.score_sync_error
    # Backoff: not due again before 30s.
    score_sync.run_due(db_session, now=now + timedelta(seconds=29))
    assert mode["calls"] == 1
    score_sync.run_due(db_session, now=now + timedelta(seconds=30))
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "pending" and saved.score_sync_attempts == 2
    assert saved.score_sync_due_at == now + timedelta(seconds=90)
    score_sync.run_due(db_session, now=now + timedelta(seconds=90))
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "failed" and saved.score_sync_attempts == 3
    assert saved.score_sync_error
    assert saved.score_expected == 77.5 and saved.rating_after is None
    status = _listing(api_env["client"])[product["id"]]["optimizationStatus"]
    assert status["scoreSynced"] is False and status["scoreExpected"] == 77.5
    assert status["scoreSyncState"] == "failed" and status["scoreSyncError"]
    # Official cache was untouched by failures.
    assert op_service.find_by_id(db_session, product["id"])["contentScore"] == 59.5

    # Manual refresh retries immediately and succeeds, updating record + cache + projected status.
    mode["fail"] = False
    from erp.modules.content_optimizer import rating as rating_module
    monkeypatch.setattr(ozon_client, "get_product_info", lambda **kw: {
        "id": 1001, "offer_id": "OFF-1", "sku": 1001})
    monkeypatch.setattr(rating_module, "fetch",
                        lambda sku, creds: {"sku": sku, "rating": 70.0, "groups": _groups(70.0)})
    response = api_env["client"].post(f"/api/content-optimizer/history/{record.id}/refresh")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scoreSynced"] is True and body["scoreSyncState"] == "synced"
    assert body["scoreActual"] == 70.0 and body["scoreExpected"] is None
    assert body["optimizationStatus"]["scoreSynced"] is True
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "synced" and saved.rating_after == 70.0
    assert op_service.find_by_id(db_session, product["id"])["contentScore"] == 70.0


def test_missing_credentials_marks_failure_without_clearing_projection(api_env, monkeypatch, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    record = _record(db_session, product, before=59.5, expected=77.5, due_at=now)
    db_session.commit()
    _stores(monkeypatch, {})
    calls = _rating_api(monkeypatch, lambda *a: pytest.fail("must not call Ozon without credentials"))
    score_sync.run_due(db_session, now=now)
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "pending" and saved.score_sync_attempts == 1
    assert "凭证" in saved.score_sync_error
    assert saved.score_expected == 77.5
    assert calls == []
    status = _listing(api_env["client"])[product["id"]]["optimizationStatus"]
    assert status["scoreExpected"] == 77.5 and status["scoreSynced"] is False


def test_rate_limit_and_invalid_score_paths(api_env, monkeypatch, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    p1 = _product(db_session, store_id=1, pid="4001", offer="RL", sku="4001", score=50.0)
    p2 = _product(db_session, store_id=2, pid="4002", offer="INV", sku="4002", score=50.0)
    r1 = _record(db_session, p1, before=50.0, expected=70.0, due_at=now)
    r2 = _record(db_session, p2, before=50.0, expected=70.0, due_at=now)
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1), 2: ("cid2", "key2", "", 2)})

    def ratings(ids, cid, key):
        # 4002 gets a row for a different SKU only; strictly no match -> invalid score.
        return [{"sku": 9999, "rating": 80.0, "groups": _groups(80.0)}]

    def fake(ids, **kwargs):
        if 4001 in ids:
            raise ozon_client.OzonAPIError("rate limited", 429)
        return ratings(ids, kwargs.get("client_id"), kwargs.get("api_key"))

    monkeypatch.setattr(ozon_client, "get_product_content_ratings", fake)
    score_sync.run_due(db_session, now=now)
    db_session.expire_all()
    one = db_session.get(ContentOptimizeRecord, r1.id)
    two = db_session.get(ContentOptimizeRecord, r2.id)
    assert one.score_sync_state == "pending" and "限流" in one.score_sync_error
    assert two.score_sync_state == "pending" and "有效内容评分" in two.score_sync_error
    assert one.score_sync_due_at == now + timedelta(seconds=30)
    assert two.score_sync_due_at == now + timedelta(seconds=30)


def test_multiple_runs_supersede_and_never_overwrite_newer_record_or_cache(api_env, monkeypatch, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    old = _record(db_session, product, before=59.5, expected=77.5, due_at=now)
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    _rating_api(monkeypatch, lambda ids, cid, key: [
        {"sku": 1001, "rating": 70.0, "groups": _groups(70.0)}])

    # New record created while old task is still pending -> old becomes superseded.
    newer = _record(db_session, product, before=59.5, expected=82.0, due_at=now + timedelta(minutes=10))
    score_sync.supersede_older(db_session, newer)
    db_session.commit()
    assert db_session.get(ContentOptimizeRecord, old.id).score_sync_state == "superseded"

    # Even if an old task raced into pending after the newer record exists, settlement supersedes it
    # and never writes the online cache or the newer record.
    older_pending = _record(db_session, product, before=59.5, expected=77.5, due_at=now)
    db_session.flush()
    # Make older_pending have a lower id than a newer pending record.
    latest = _record(db_session, product, before=59.5, expected=84.0, due_at=now + timedelta(minutes=20))
    db_session.commit()
    summary = score_sync.run_due(db_session, now=now)
    assert summary["claimed"] == 1 and summary["superseded"] == 1
    db_session.expire_all()
    assert db_session.get(ContentOptimizeRecord, older_pending.id).score_sync_state == "superseded"
    assert db_session.get(ContentOptimizeRecord, latest.id).score_sync_state == "pending"
    assert op_service.find_by_id(db_session, product["id"])["contentScore"] == 59.5
    status = _listing(api_env["client"])[product["id"]]["optimizationStatus"]
    assert status["recordId"] == latest.id and status["scoreExpected"] == 84.0


def test_restart_recovery_reverts_checking_and_run_due_catches_up(api_env, monkeypatch, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    stuck = _record(db_session, product, before=59.5, expected=77.5, due_at=now - timedelta(minutes=1),
                    state="checking")
    other = _product(db_session, pid="5002", offer="OFF-2", sku="5002", score=50.0)
    due2 = _record(db_session, other, before=50.0, expected=70.0, due_at=now - timedelta(minutes=1))
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    _rating_api(monkeypatch, lambda ids, cid, key: [
        {"sku": int(sku), "rating": 75.0 if int(sku) == 1001 else 72.0,
         "groups": _groups(75.0 if int(sku) == 1001 else 72.0)}
        for sku in ids
    ])

    assert score_sync.recover_checking(db_session) == 1
    db_session.expire_all()
    assert db_session.get(ContentOptimizeRecord, stuck.id).score_sync_state == "pending"
    summary = score_sync.run_due(db_session, now=now)
    assert summary["claimed"] == 2 and summary["synced"] == 2
    db_session.expire_all()
    assert db_session.get(ContentOptimizeRecord, due2.id).score_sync_state == "synced"
    assert db_session.get(ContentOptimizeRecord, stuck.id).score_sync_state == "synced"


def test_manual_content_rating_refresh_settles_latest_pending_record_and_returns_status(
        api_env, monkeypatch, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    record = _record(db_session, product, before=59.5, expected=77.5, due_at=now + timedelta(minutes=5),
                     finished_at=now)
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    monkeypatch.setattr(ozon_client, "resolve_primary_sku", lambda *a, **k: 1001)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda ids, **kw: [
        {"sku": 1001, "rating": 70.0, "groups": _groups(70.0)}])

    response = api_env["client"].get(f"/api/online-products/{product['id']}/content-rating?refresh=true")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["rating"] == 70.0
    assert payload["optimizationStatus"]["scoreSynced"] is True
    assert payload["optimizationStatus"]["scoreExpected"] is None
    assert payload["optimizationStatus"]["scoreActual"] == 70.0
    assert payload["optimizationStatus"]["scoreSyncState"] == "synced"
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "synced" and saved.rating_after == 70.0
    assert op_service.find_by_id(db_session, product["id"])["contentScore"] == 70.0
    row = _listing(api_env["client"])[product["id"]]
    assert row["contentScore"] == 70.0
    assert row["optimizationStatus"]["scoreSyncState"] == "synced"

    # Old record refresh stays rejected when a newer record exists.
    old = _record(db_session, product, before=59.5, expected=77.5, due_at=now, state="pending",
                  finished_at=now)
    _record(db_session, product, before=59.5, expected=80.0, due_at=now + timedelta(minutes=5),
            finished_at=now)
    db_session.commit()
    rejected = api_env["client"].post(f"/api/content-optimizer/history/{old.id}/refresh")
    assert rejected.status_code == 409
    assert "更新" in rejected.json()["detail"]


def test_sync_content_scores_settles_pending_projection_without_divergence(api_env, monkeypatch, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    record = _record(db_session, product, before=59.5, expected=77.5, due_at=now + timedelta(minutes=5),
                     finished_at=now)
    db_session.commit()
    _stores(monkeypatch, {1: ("cid", "key", "", 1)})
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [
        {"id": "1001", "sku": "1001", "offer_id": "OFF-1"}])
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda ids, **kw: [
        {"sku": 1001, "rating": 72.5, "groups": _groups(72.5)}])

    response = api_env["client"].post("/api/online-products/sync-content-scores")
    assert response.status_code == 200, response.text
    db_session.expire_all()
    saved = db_session.get(ContentOptimizeRecord, record.id)
    assert saved.score_sync_state == "synced" and saved.rating_after == 72.5
    row = _listing(api_env["client"])[product["id"]]
    assert row["contentScore"] == 72.5
    assert row["optimizationStatus"]["scoreSynced"] is True
    assert row["optimizationStatus"]["scoreExpected"] is None


def test_score_sync_status_endpoint_returns_only_requested_rows(api_env, db_session):
    now = datetime(2026, 12, 17, 12, 0, 0)
    product = _product(db_session, score=59.5)
    record = _record(db_session, product, before=59.5, expected=77.5, due_at=now + timedelta(minutes=5))
    db_session.commit()
    response = api_env["client"].get(
        "/api/content-optimizer/score-sync/status",
        params={"ids": str(product["id"]), "recordIds": str(record.id)},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["items"][0]["id"] == product["id"]
    assert body["items"][0]["contentScore"] == 59.5
    status = body["items"][0]["optimizationStatus"]
    assert status["scoreSyncState"] == "pending" and status["scoreExpected"] == 77.5
    assert body["records"][0]["id"] == record.id
    assert body["records"][0]["optimizationStatus"]["scoreSyncState"] == "pending"
    # No credential/private fields leak through the lightweight polling contract.
    text = json.dumps(body, ensure_ascii=False)
    assert "api_key" not in text and "client_id" not in text and "key" not in text.lower().replace("sku", "")
