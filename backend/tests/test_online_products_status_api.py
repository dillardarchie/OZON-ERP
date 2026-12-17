"""在线商品状态问题 API 测试（Ozon 全部 mock，无真实外部调用）。"""
from __future__ import annotations

from datetime import datetime, timedelta

from erp.modules.online_products import service
from erp.modules.online_products.models import OnlineProduct, OnlineStatusSyncRun
from erp.modules.store import service as store_service
from erp.shared import ozon_client
from erp.shared.ozon_client import OzonAPIError


def _create_store(api_client, store_id="store-1", alias="店铺A", client_id="cid-1", api_key="key-1"):
    body = {
        "storeId": store_id,
        "alias": alias,
        "currency": "RUB",
        "clientId": client_id,
        "apiKey": api_key,
        "authStatus": "active",
    }
    res = api_client.post("/api/stores", json=body)
    assert res.status_code in (200, 201), res.text
    return res.json()


def _item(pid: str, *, statuses=None, errors=None, availabilities=None, archived=False, autoarchived=False, visibility=None):
    base_statuses = {
        "is_created": True,
        "status": "active",
        "moderate_status": "approved",
        "validation_status": "valid",
        "status_failed": "none",
        "status_name": "Активен",
        "status_updated_at": "2026-12-16T12:45:00Z",
    }
    if statuses:
        base_statuses.update(statuses)
    return {
        "id": pid,
        "offer_id": f"offer-{pid}",
        "name": f"商品 {pid}",
        "statuses": base_statuses,
        "errors": errors or [],
        "availabilities": availabilities if availabilities is not None else [
            {"sku": 1000, "availability": "AVAILABLE", "reasons": []}
        ],
        "visibility_details": visibility or {"has_price": True, "has_stock": True},
        "is_archived": archived,
        "is_autoarchived": autoarchived,
        "price": "100",
    }


def _seed(db_session, *, store_id=None, store="店铺A", product_id="1001", offer_id=None,
          status="reviewing", sku=None, **kwargs):
    if sku is None:
        sku = "" if (product_id == "" and offer_id == "") else f"SKU-{product_id}"
    row = OnlineProduct(
        sku=sku,
        title=f"在线商品 {product_id}",
        store=store,
        store_id=store_id,
        status=status,
        ozon_product_id=product_id,
        ozon_offer_id=offer_id if offer_id is not None else f"offer-{product_id}",
        product_id=product_id,
        price=100,
        **kwargs,
    )
    db_session.add(row)
    db_session.commit()
    return row


def test_sync_status_batch_parser_fields_and_filters(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    _seed(db_session, store_id=store["id"], product_id="1001", store="店铺A")
    _seed(db_session, store_id=store["id"], product_id="1002", store="店铺A")
    _seed(db_session, store_id=store["id"], product_id="1003", store="店铺A")
    _seed(db_session, store_id=store["id"], product_id="1004", store="店铺A")
    _seed(db_session, store_id=store["id"], product_id="1005", store="店铺A")
    response_by_id = {
        "1001": _item("1001"),
        "1002": _item("1002", errors=[{
            "level": "ERROR_LEVEL_WARNING", "field": "images", "code": "UNKNOWN_WARN",
            "texts": {"message": "Проверьте изображение"},
        }]),
        "1003": _item("1003", errors=[{
            "level": "ERROR", "field": "primary_image", "code": "UNKNOWN_ERR",
            "texts": {"message": "Ошибка изображения", "description": "Описание"},
        }]),
        "1004": _item(
            "1004",
            availabilities=[{"sku": 9, "availability": "HIDDEN", "reasons": [{"id": 55, "human_text": {"text": "Скрыт"}}]}],
            visibility={"has_price": False, "has_stock": True},
        ),
        "1005": _item("1005", archived=True),
    }
    calls = []

    def fake_info(ids, **kwargs):
        calls.append((list(ids), kwargs))
        return [response_by_id[str(pid)] for pid in ids if str(pid) in response_by_id]

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    res = api_client.post("/api/online-products/sync-status", json={})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["checked"] == 5 and body["updated"] == 5
    assert body["failed"] == 0 and body["skipped"] == 0
    assert body["finishedAt"]
    assert len(body["storeSummary"]) == 1
    summary = body["storeSummary"][0]
    assert summary["storeName"] == "店铺A"
    assert summary["status"] == "ok"
    assert summary["checked"] == 5 and summary["updated"] == 5
    assert calls and calls[0][1].get("max_ids") == 500

    listed = api_client.get("/api/online-products", params={"pageSize": 10}).json()
    by_pid = {row["ozonProductId"]: row for row in listed["list"]}

    onsale = by_pid["1001"]
    assert onsale["status"] == "onsale" and onsale["statusLabel"] == "在售中"
    assert onsale["issueLevel"] == "none" and onsale["issueCount"] == 0
    assert onsale["issues"] == []
    assert onsale["statusStale"] is False
    assert onsale["statusDetail"]["rawStatus"] == "active"
    assert onsale["statusDetail"]["checkedAt"] == onsale["statusCheckedAt"]
    assert onsale["statusDetail"]["visibility"] == {"hasPrice": True, "hasStock": True}

    warning = by_pid["1002"]
    assert warning["status"] == "onsale"  # WARNING 不阻断销售
    assert warning["statusLabel"] == "在售中"
    assert warning["issueLevel"] == "warning"
    assert warning["issueCount"] == 1
    issue = warning["issues"][0]
    assert issue["levelLabel"] == "待修改"
    assert issue["titleZh"] == "图片"
    assert issue["localized"] is False and issue["descriptionZh"] is None
    assert issue["original"]["message"] == "Проверьте изображение"
    assert issue["suggestionZh"]

    error_item = by_pid["1003"]
    assert error_item["status"] == "error" and error_item["statusLabel"] == "错误"
    assert error_item["issueLevel"] == "error" and error_item["issueCount"] == 1
    assert error_item["issues"][0]["titleZh"] == "图片"
    assert error_item["issues"][0]["original"]["description"] == "Описание"

    offline = by_pid["1004"]
    assert offline["status"] == "offline" and offline["statusLabel"] == "已下架"
    av = offline["statusDetail"]["availabilities"][0]
    assert av["availabilityLabel"] == "隐藏"
    assert av["reasons"][0] == {"id": 55, "text": "Скрыт"}
    assert "缺少有效价格" in offline["statusDetail"]["availabilityHints"]

    archived = by_pid["1005"]
    assert archived["status"] == "archived" and archived["statusLabel"] == "已归档"

    # 分桶（旧键保留 + 新键）
    counts = api_client.get("/api/online-products/count-by-filter").json()
    stats = counts["stats"]
    assert stats["onsale"] == 2 and stats["error"] == 1 and stats["offline"] == 1
    assert stats["archived"] == 1 and stats["needs_fix"] == 1 and stats["not_updated"] == 0
    assert stats["stale"] == 0
    assert counts["total"] == 5 and counts["staleCount"] == 0
    assert api_client.get("/api/online-products/stats").json()["stats"] == stats

    # 筛选：待修改别名 / issueLevel / error
    needs_fix = api_client.get("/api/online-products", params={"status": "needs_fix", "pageSize": 10}).json()
    assert needs_fix["total"] == 1 and needs_fix["list"][0]["ozonProductId"] == "1002"
    by_issue_level = api_client.get("/api/online-products", params={"issueLevel": "warning", "pageSize": 10}).json()
    assert by_issue_level["total"] == 1 and by_issue_level["list"][0]["ozonProductId"] == "1002"
    error_list = api_client.get("/api/online-products", params={"status": "error", "pageSize": 10}).json()
    assert error_list["total"] == 1 and error_list["list"][0]["ozonProductId"] == "1003"

    db_session.expire_all()
    runs = db_session.query(OnlineStatusSyncRun).all()
    assert len(runs) == 1
    assert runs[0].store_id == store["id"] and runs[0].trigger == "manual"
    assert runs[0].status == "ok" and runs[0].succeeded == 5


def test_401_preserves_old_snapshot_and_never_synced_becomes_not_updated(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    old_payload = service.from_ozon_info(_item("1001"), store_name="店铺A", store_id=store["id"])
    old_item = service.upsert(db_session, old_payload)
    db_session.commit()
    old_checked_at = old_item["statusCheckedAt"]
    new_row = _seed(db_session, store_id=store["id"], product_id="1002", store="店铺A", status="reviewing")

    def fail_401(ids, **kw):
        raise OzonAPIError("Ozon API 错误: Unauthorized", 401)

    monkeypatch.setattr(ozon_client, "get_product_info_list", fail_401)
    res = api_client.post("/api/online-products/sync-status", json={"ids": [old_item["id"], new_row.id]})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["checked"] == 2 and body["updated"] == 0 and body["failed"] == 2
    summary = body["storeSummary"][0]
    assert summary["status"] == "failed"
    assert "401" in summary["message"] and "凭证" in summary["message"]

    old_now = api_client.get(f"/api/online-products/{old_item['id']}").json()
    assert old_now["status"] == "onsale" and old_now["statusLabel"] == "在售中"
    assert old_now["statusCheckedAt"] == old_checked_at
    assert old_now["statusDetail"]["checkedAt"] == old_checked_at
    assert old_now["issueLevel"] == "none"
    assert "401" in old_now["statusSyncError"]

    new_now = api_client.get(f"/api/online-products/{new_row.id}").json()
    assert new_now["status"] == "not_updated" and new_now["statusLabel"] == "未更新"
    assert new_now["statusStale"] is True
    assert new_now["statusDetail"]["checkedAt"] is None
    assert "401" in new_now["statusSyncError"]

    # 单商品接口 401 同样保留旧快照
    single = api_client.post(f"/api/online-products/{old_item['id']}/sync-status")
    assert single.status_code == 401
    assert "凭证" in single.json()["detail"]
    after_single = api_client.get(f"/api/online-products/{old_item['id']}").json()
    assert after_single["status"] == "onsale"
    assert after_single["statusCheckedAt"] == old_checked_at


def test_missing_credentials_skipped_and_old_snapshot_kept(api_client, db_session, monkeypatch):
    store = store_service.create_store(db_session, store_id="nocred-1", alias="无凭证店", auth_status="pending")
    db_session.commit()
    fresh_row = _seed(db_session, store_id=store.id, store="无凭证店", product_id="2001", status="reviewing")
    old_row = _seed(
        db_session, store_id=store.id, store="无凭证店", product_id="2002", status="onsale",
        ozon_status="active",
        status_checked_at="2020-01-01 00:00:00",
        status_snapshot={"statuses": {"status": "active"}, "availabilities": [{"availability": "AVAILABLE"}],
                         "visibilityDetails": {"hasPrice": True, "hasStock": True},
                         "isArchived": False, "isAutoArchived": False},
        issues_json=[], issue_level="none", issue_count=0,
    )
    # 未配置凭证不调用 Ozon
    def should_not_call(*a, **kw):
        raise AssertionError("no credentials should not call Ozon")

    monkeypatch.setattr(ozon_client, "get_product_info_list", should_not_call)
    res = api_client.post("/api/online-products/sync-status", json={"ids": [fresh_row.id, old_row.id]})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["skipped"] == 2 and body["checked"] == 0 and body["failed"] == 0
    summary = body["storeSummary"][0]
    assert summary["status"] == "skipped" and "凭证" in summary["message"]

    fresh_now = api_client.get(f"/api/online-products/{fresh_row.id}").json()
    assert fresh_now["status"] == "not_updated" and fresh_now["statusStale"] is True
    old_now = api_client.get(f"/api/online-products/{old_row.id}").json()
    assert old_now["status"] == "onsale"  # 旧状态保留
    assert old_now["statusStale"] is True  # 过期但从未删除快照
    assert old_now["statusDetail"]["checkedAt"] == "2020-01-01 00:00:00"
    assert "凭证" in old_now["statusSyncError"]


def test_sync_single_status_endpoint_success_and_errors(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    row = _seed(db_session, store_id=store["id"], product_id="3001", store="店铺A", status="reviewing")
    pending = _item("3001", statuses={"status": "pending", "moderate_status": "processing", "validation_status": "validation_state_pending"})
    monkeypatch.setattr(
        ozon_client, "get_product_info_list",
        lambda ids, **kw: [pending] if "3001" in [str(x) for x in ids] else [],
    )
    res = api_client.post(f"/api/online-products/{row.id}/sync-status")
    assert res.status_code == 200, res.text
    item = res.json()
    assert item["id"] == row.id and item["sku"] == row.sku
    assert item["status"] == "reviewing" and item["statusLabel"] == "审核中"
    assert item["statusDetail"]["moderateStatus"] == "processing"
    assert item["statusStale"] is False

    assert api_client.post("/api/online-products/99999/sync-status").status_code == 404

    no_id_row = _seed(db_session, store_id=store["id"], product_id="", offer_id="", store="店铺A", status="reviewing")
    assert api_client.post(f"/api/online-products/{no_id_row.id}/sync-status").status_code == 400

    # Ozon 失败 502：不覆盖旧快照
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: (_ for _ in ()).throw(OzonAPIError("boom", 500)))
    failed = api_client.post(f"/api/online-products/{row.id}/sync-status")
    assert failed.status_code == 502
    assert "Ozon 调用失败" in failed.json()["detail"] or "boom" in failed.json()["detail"]
    after = api_client.get(f"/api/online-products/{row.id}").json()
    assert after["status"] == "reviewing" and after["statusLabel"] == "审核中"
    assert after["statusDetail"]["checkedAt"] == item["statusDetail"]["checkedAt"]

    # Ozon 未返回该商品 -> 502，保留旧快照
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [])
    missing = api_client.post(f"/api/online-products/{row.id}/sync-status")
    assert missing.status_code == 502
    assert api_client.get(f"/api/online-products/{row.id}").json()["status"] == "reviewing"


def test_single_store_401_no_credentials_single_endpoint(api_client, db_session, monkeypatch):
    store = store_service.create_store(db_session, store_id="nocred-single", alias="无凭证单品店", auth_status="pending")
    db_session.commit()
    row = _seed(db_session, store_id=store.id, store="无凭证单品店", product_id="3101", status="onsale",
                status_checked_at="2020-01-01 00:00:00", issues_json=[], issue_level="none", issue_count=0)
    distinct_before = api_client.get(f"/api/online-products/{row.id}").json()["statusCheckedAt"]
    res = api_client.post(f"/api/online-products/{row.id}/sync-status")
    assert res.status_code == 401
    after = api_client.get(f"/api/online-products/{row.id}").json()
    assert after["status"] == "onsale" and after["statusCheckedAt"] == distinct_before
    assert "凭证" in after["statusSyncError"]


def test_ozon_429_retry_readonly_and_no_retry_for_write(monkeypatch):
    class FakeResponse:
        def __init__(self, status_code, data=None, headers=None, text=""):
            self.status_code = status_code
            self._data = data if data is not None else {}
            self.headers = headers or {}
            self.text = text or str(self._data)

        def json(self):
            return self._data

    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(ozon_client.time, "sleep", fake_sleep)
    responses = [
        FakeResponse(429, {"message": "rate limit"}, {"Retry-After": "2", "Ratelimit-Remaining": "0"}),
        FakeResponse(429, {"message": "rate limit"}, {"Retry-After": "0.5"}),
        FakeResponse(200, {"items": [{"id": "1"}]}, {"Ratelimit-Remaining": "49"}),
    ]
    calls = []

    def fake_post(url, **kwargs):
        calls.append(kwargs)
        return responses.pop(0)

    monkeypatch.setattr(ozon_client.requests, "post", fake_post)
    data = ozon_client._call_ozon_api("/v3/product/info/list", {"product_id": [1]}, "cid", "key")
    assert data == {"items": [{"id": "1"}]}
    assert sleeps == [2.0, 0.5]
    assert len(calls) == 3
    assert ozon_client.LAST_RATE_LIMIT_REMAINING == "49"

    # 连续 429 最多重试 2 次后失败，不无限循环
    sleeps.clear()
    calls.clear()
    responses.extend([
        FakeResponse(429, {"message": "rate limit"}, {"Retry-After": "1"}),
        FakeResponse(429, {"message": "rate limit"}, {"Retry-After": "1"}),
        FakeResponse(429, {"message": "rate limit"}, {"Retry-After": "1"}),
    ])
    try:
        ozon_client._call_ozon_api("/v3/product/info/list", {"product_id": [1]}, "cid", "key")
        assert False, "should raise"
    except OzonAPIError as exc:
        assert exc.status_code == 429 and "429" in exc.message
    assert sleeps == [1.0, 1.0]
    assert len(calls) == 3

    # 写接口 429 不自动重试
    sleeps.clear()
    calls.clear()
    responses.append(FakeResponse(429, {"message": "rate limit"}, {"Retry-After": "1"}))
    try:
        ozon_client._call_ozon_api("/v1/product/import/prices", {"prices": []}, "cid", "key")
        assert False, "should raise"
    except OzonAPIError as exc:
        assert exc.status_code == 429
    assert sleeps == [] and len(calls) == 1


def test_ozon_client_info_list_batch_and_list_products_visibility(monkeypatch):
    captured = {}

    def fake_call(endpoint, body, client_id=None, api_key=None, **kwargs):
        captured["endpoint"] = endpoint
        captured["body"] = body
        captured["kwargs"] = kwargs
        return {"items": []}

    monkeypatch.setattr(ozon_client, "_call_ozon_api", fake_call)
    ozon_client.get_product_info_list([str(i) for i in range(1, 1201)], "cid", "key", max_ids=500)
    assert len(captured["body"]["product_id"]) == 500
    assert captured["kwargs"].get("readonly") is True
    ozon_client.get_product_info_list([str(i) for i in range(1, 1201)], "cid", "key")
    assert len(captured["body"]["product_id"]) == 100  # 旧默认保持 100
    ozon_client.get_product_info_list([], "cid", "key", offer_ids=["OFF-1", "OFF-2"], max_ids=500)
    assert captured["body"] == {"offer_id": ["OFF-1", "OFF-2"]}

    ozon_client.list_products(status_filter="active", client_id="cid", api_key="key")
    assert captured["endpoint"] == "/v3/product/list"
    assert captured["body"]["filter"] == {"visibility": "VISIBLE"}
    assert "status" not in captured["body"]["filter"]
    ozon_client.list_products(status_filter="ARCHIVED", client_id="cid", api_key="key")
    assert captured["body"]["filter"] == {"visibility": "ARCHIVED"}
    ozon_client.list_products(visibility="AUTO_ARCHIVED", client_id="cid", api_key="key")
    assert captured["body"]["filter"] == {"visibility": "AUTO_ARCHIVED"}
    ozon_client.list_products(status_filter="unsupported-old-value", client_id="cid", api_key="key")
    assert captured["body"]["filter"] == {"visibility": "ALL"}


def test_sync_status_batches_and_ids_limit(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    rows = [
        OnlineProduct(
            sku=f"SKU-{i}", title=f"批量 {i}", store="店铺A", store_id=store["id"],
            status="reviewing", ozon_product_id=f"P-{i}", ozon_offer_id=f"O-{i}",
        )
        for i in range(550)
    ]
    db_session.add_all(rows)
    db_session.commit()
    batch_sizes = []

    def fake_info(ids, **kwargs):
        ids = [str(i) for i in ids]
        batch_sizes.append(len(ids))
        return [{"id": pid, "offer_id": f"O-{pid.split('-')[-1]}",
                 "statuses": {"status": "active", "is_created": True},
                 "availabilities": [{"availability": "AVAILABLE"}]} for pid in ids]

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    res = api_client.post("/api/online-products/sync-status", json={})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["checked"] == 550 and body["updated"] == 550 and body["failed"] == 0
    assert batch_sizes == [500, 50]
    listed = api_client.get("/api/online-products", params={"pageSize": 10}).json()
    assert listed["total"] == 550
    assert listed["list"][0]["status"] == "onsale"

    too_many = api_client.post("/api/online-products/sync-status", json={"ids": list(range(1, 5002))})
    assert too_many.status_code == 422


def test_single_store_failure_does_not_block_other_stores(api_client, db_session, monkeypatch):
    store_a = _create_store(api_client, store_id="store-a", alias="店铺A", client_id="cid-a", api_key="key-a")
    store_b = _create_store(api_client, store_id="store-b", alias="店铺B", client_id="cid-b", api_key="key-b")
    row_a = _seed(db_session, store_id=store_a["id"], store="店铺A", product_id="A-1", status="onsale",
                  status_checked_at="2020-01-01 00:00:00", issues_json=[], issue_level="none", issue_count=0)
    row_b = _seed(db_session, store_id=store_b["id"], store="店铺B", product_id="B-1", status="reviewing")

    def fake_info(ids, **kwargs):
        keys = [str(i) for i in ids]
        if any(k.startswith("A-") for k in keys):
            raise OzonAPIError("server error", 500)
        return [{"id": "B-1", "statuses": {"status": "active", "is_created": True},
                 "availabilities": [{"availability": "AVAILABLE"}]}]

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    res = api_client.post("/api/online-products/sync-status", json={})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["checked"] == 2 and body["updated"] == 1 and body["failed"] == 1
    summaries = {s["storeName"]: s for s in body["storeSummary"]}
    assert summaries["店铺A"]["status"] == "failed"
    assert "Ozon 调用失败" in summaries["店铺A"]["message"]
    assert summaries["店铺B"]["status"] == "ok" and summaries["店铺B"]["updated"] == 1
    assert api_client.get(f"/api/online-products/{row_b.id}").json()["status"] == "onsale"
    assert api_client.get(f"/api/online-products/{row_a.id}").json()["status"] == "onsale"  # old kept


def test_archive_writes_snapshot_cleanup_protects_archived_and_unarchive_parses_real_status(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    payload = service.from_ozon_info(_item("4001"), store_name="店铺A", store_id=store["id"])
    active_item = service.upsert(db_session, payload)
    other_row = _seed(db_session, store_id=store["id"], product_id="4002", store="店铺A", status="onsale")
    db_session.commit()

    monkeypatch.setattr(ozon_client, "archive_products", lambda ids, **kw: {"result": True})
    monkeypatch.setattr(ozon_client, "unarchive_products", lambda ids, **kw: {"result": True})
    archived = api_client.post(f"/api/online-products/{active_item['id']}/archive", json={"archived": True})
    assert archived.status_code == 200, archived.text
    archived_item = archived.json()["item"]
    assert archived_item["status"] == "archived" and archived_item["statusLabel"] == "已归档"
    assert archived_item["statusDetail"]["archived"] is True
    assert archived_item["statusCheckedAt"]

    # cleanup_orphans 不删除本地归档行
    deleted = service.cleanup_orphans(db_session, ["9999"], store_id=store["id"])
    db_session.commit()
    assert deleted == 1  # 仅非归档的 4002 被清理
    assert db_session.get(OnlineProduct, active_item["id"]) is not None
    assert db_session.get(OnlineProduct, other_row.id) is None

    # 取消归档：调用 info/list 解析真实状态（pending -> reviewing），不再无条件 onsale
    pending = _item("4001", statuses={"status": "pending", "moderate_status": "processing", "validation_status": "validation_state_pending"})
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [pending])
    unarchived = api_client.post(f"/api/online-products/{active_item['id']}/archive", json={"archived": False})
    assert unarchived.status_code == 200, unarchived.text
    item = unarchived.json()["item"]
    assert item["status"] == "reviewing" and item["statusLabel"] == "审核中"
    assert item["statusDetail"]["archived"] is False


def test_full_sync_uses_parser_and_archived_cleanup_protection(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    # 本地已有归档行
    _seed(db_session, store_id=store["id"], product_id="5009", store="店铺A", status="archived")
    captured_calls = []

    def fake_list_all(**kwargs):
        captured_calls.append(dict(kwargs))
        return [{"product_id": "5001"}]

    monkeypatch.setattr(ozon_client, "list_all_products", fake_list_all)
    monkeypatch.setattr(
        ozon_client, "get_product_info_list",
        lambda ids, **kw: [_item("5001", errors=[{"level": "WARNING", "field": "price"}])],
    )
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [])
    res = api_client.post("/api/online-products/sync", json={"storeId": str(store["id"])})
    assert res.status_code == 200, res.text
    assert res.json()["inserted"] == 1
    assert res.json()["orphanDeleted"] == 0
    assert captured_calls[0].get("visibility") is None
    assert captured_calls[1].get("visibility") == "ARCHIVED"
    listed = api_client.get("/api/online-products", params={"pageSize": 10}).json()
    by_pid = {r["ozonProductId"]: r for r in listed["list"]}
    assert "5009" in by_pid and by_pid["5009"]["status"] == "archived"
    assert by_pid["5001"]["status"] == "onsale"
    assert by_pid["5001"]["issueLevel"] == "warning" and by_pid["5001"]["issueCount"] == 1


def test_old_data_compat_and_ttl_stale(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    old = _seed(db_session, store_id=store["id"], product_id="6001", store="店铺A", status="onsale")
    res = api_client.get("/api/online-products", params={"pageSize": 10}).json()
    row = res["list"][0]
    assert row["status"] == "onsale" and row["statusLabel"] == "在售中"
    assert row["issues"] == [] and row["issueLevel"] == "" and row["issueCount"] == 0
    assert row["statusStale"] is True and row["staleReason"]
    assert row["statusDetail"]["stale"] is True
    assert row["statusDetail"]["checkedAt"] is None
    stats = api_client.get("/api/online-products/count-by-filter").json()["stats"]
    assert stats["onsale"] == 1 and stats["not_updated"] == 0 and stats["stale"] == 1

    # TTL 环境变量生效：超过 TTL 才 stale，旧状态与快照永不删除
    checked = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    old.status_checked_at = checked
    old.status_snapshot = {"statuses": {"status": "active"}, "isArchived": False, "isAutoArchived": False}
    old.issues_json = []
    old.issue_level = "none"
    db_session.commit()
    monkeypatch.setenv("ONLINE_STATUS_TTL_SECONDS", "999999")
    fresh_resp = api_client.get(f"/api/online-products/{old.id}").json()
    assert fresh_resp["status"] == "onsale" and fresh_resp["statusStale"] is False
    monkeypatch.setenv("ONLINE_STATUS_TTL_SECONDS", "60")
    stale_resp = api_client.get(f"/api/online-products/{old.id}").json()
    assert stale_resp["status"] == "onsale" and stale_resp["statusStale"] is True
    assert stale_resp["statusDetail"]["checkedAt"] == checked
