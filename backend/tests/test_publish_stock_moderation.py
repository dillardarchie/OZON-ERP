"""库存审核等待与自动补设库存测试（Ozon HTTP 全部 mock）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from erp.modules.catalog import service as catalog_service
from erp.modules.publish import service as publish_service
from erp.shared import ozon_client
from erp.shared.ozon_error_translator import translate_ozon_error


def _store(api_client):
    return api_client.post(
        "/api/stores",
        json={
            "storeId": "stock-store",
            "alias": "库存店铺",
            "currency": "RUB",
            "clientId": "cid-stock",
            "apiKey": "key-stock",
            "authStatus": "active",
        },
    ).json()


def _task_with_record(
    db_session,
    store_id,
    *,
    task_id,
    status="processing",
    stock_status="",
    error=None,
    progress=None,
    updated_at=None,
    stock=100,
    warehouse_id=1020005034160990,
    ozon_product_ids=None,
):
    task = publish_service.PublishTask(
        id=task_id,
        product_id="product-stock",
        store_id=store_id,
        status=status,
        ozon_task_id="ozon-task-stock",
        ozon_product_ids=ozon_product_ids if ozon_product_ids is not None else ["7470180845"],
        stock=stock,
        warehouse_id=warehouse_id,
        stock_status=stock_status,
        error=error,
        progress=progress or {},
    )
    if updated_at is not None:
        task.updated_at = updated_at
    record = publish_service.PublishRecord(
        product_id="product-stock",
        title="库存商品",
        store_id=store_id,
        status=status,
        publish_task_id=task_id,
        ozon_task_id="ozon-task-stock",
        error=error,
    )
    db_session.add_all([task, record])
    db_session.commit()
    return task, record


def _import_item():
    return {
        "status": "imported",
        "product_id": 7470180845,
        "offer_id": "id_58511c38b5",
        "errors": [],
    }


def _approved_info():
    return {
        "id": 7470180845,
        "offer_id": "id_58511c38b5",
        "statuses": {
            "status": "price_sent",
            "status_failed": "",
            "moderate_status": "approved",
            "validation_status": "success",
            "is_created": True,
        },
        "errors": [],
    }


def _pending_info():
    return {
        "id": 7470180845,
        "offer_id": "id_58511c38b5",
        "statuses": {
            "status": "processing",
            "status_failed": "",
            "moderate_status": "pending",
            "validation_status": "pending",
            "is_created": True,
        },
        "errors": [],
    }


def test_refresh_unmoderated_sets_pending_without_stock_call(api_client, db_session, monkeypatch):
    store = _store(api_client)
    task, record = _task_with_record(db_session, store["id"], task_id="task-wait-1", status="processing", stock_status="pending")
    stock_calls = []
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _pending_info())
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: stock_calls.append(a) or {"result": []})

    resp = api_client.post("/api/publish/refresh-processing")
    assert resp.status_code == 200, resp.text
    assert resp.json()["updated"] == 1
    assert stock_calls == []

    record_data = api_client.get(f"/api/publish-records/{record.id}").json()
    assert record_data["stockStatus"] == "pending_moderation"
    assert record_data["error"] == publish_service.STOCK_WAIT_MESSAGE
    assert "库存设置失败" not in (record_data["error"] or "")
    db_session.refresh(task)
    assert task.stock_status == "pending_moderation"
    assert task.progress.get("stock_sync_attempts") == 1
    assert task.progress.get("stock_terminal") is None


def test_refresh_approved_syncs_stock_and_clears_historical_error(api_client, db_session, monkeypatch):
    store = _store(api_client)
    old = publish_service.now() - timedelta(seconds=600)
    task, record = _task_with_record(
        db_session,
        store["id"],
        task_id="task-old-failed",
        status="published",
        stock_status="failed",
        error="库存设置失败: Product is not moderated",
        updated_at=old,
    )
    stock_calls = []
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _approved_info())

    def _update_stocks(items, **kwargs):
        stock_calls.append((items, kwargs))
        return {"result": [{"updated": True, "errors": []}]}

    monkeypatch.setattr(ozon_client, "update_stocks", _update_stocks)

    resp = api_client.post("/api/publish/refresh-processing")
    assert resp.status_code == 200, resp.text
    assert resp.json()["updated"] == 1

    assert len(stock_calls) == 1
    sent_items, kwargs = stock_calls[0]
    assert sent_items == [
        {
            "offer_id": "id_58511c38b5",
            "product_id": 7470180845,
            "stock": 100,
            "warehouse_id": 1020005034160990,
        }
    ]
    assert kwargs == {"client_id": "cid-stock", "api_key": "key-stock"}

    record_data = api_client.get(f"/api/publish-records/{record.id}").json()
    assert record_data["stockStatus"] == "done"
    assert not (record_data["error"] or "")
    db_session.refresh(task)
    assert task.stock_status == "done"
    assert task.progress.get("stock_sync_attempts") == 0


def test_refresh_processing_respects_interval_and_attempt_cap(api_client, db_session, monkeypatch):
    store = _store(api_client)
    now = publish_service.now()
    # 最近刚刷新的已发布任务：未到 300s 间隔，不应被领取
    _task_with_record(
        db_session,
        store["id"],
        task_id="task-fresh",
        status="published",
        stock_status="failed",
        updated_at=now,
    )
    # 达到尝试上限的历史任务：不再领取
    _task_with_record(
        db_session,
        store["id"],
        task_id="task-capped",
        status="published",
        stock_status="failed",
        updated_at=now - timedelta(seconds=600),
        progress={"stock_sync_attempts": publish_service.STOCK_SYNC_MAX_ATTEMPTS},
    )
    stock_calls = []
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _approved_info())
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: stock_calls.append(a) or {"result": [{"updated": True, "errors": []}]})

    resp = api_client.post("/api/publish/refresh-processing")
    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 0
    assert stock_calls == []


def test_manual_sync_stock_waits_before_approval_then_succeeds(api_client, db_session, monkeypatch):
    store = _store(api_client)
    old = publish_service.now() - timedelta(seconds=600)
    task, record = _task_with_record(
        db_session,
        store["id"],
        task_id="task-manual",
        status="published",
        stock_status="failed",
        error="库存设置失败: Product is not moderated",
        updated_at=old,
    )
    stock_calls = []
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _pending_info())
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: stock_calls.append(a) or {"result": [{"updated": True, "errors": []}]})

    resp = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert resp.status_code == 200, resp.text
    assert resp.json()["stockStatus"] == "pending_moderation"
    assert resp.json()["error"] == publish_service.STOCK_WAIT_MESSAGE
    assert "库存设置失败" not in (resp.json()["error"] or "")
    assert stock_calls == []

    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _approved_info())
    resp2 = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["stockStatus"] == "done"
    assert not (resp2.json()["error"] or "")
    assert len(stock_calls) == 1
    assert api_client.get(f"/api/publish-records/{record.id}").json()["stockStatus"] == "done"


def test_stock_pending_errors_from_ozon_are_waiting_not_failed(api_client, db_session, monkeypatch):
    store = _store(api_client)
    task1, _ = _task_with_record(
        db_session, store["id"], task_id="task-pending-resp", status="published", stock_status="pending"
    )
    task2, _ = _task_with_record(
        db_session, store["id"], task_id="task-price-err", status="published", stock_status="pending"
    )
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _approved_info())

    def _update_stocks(items, **kwargs):
        raise ozon_client.OzonAPIError('Ozon API 错误: {"code":"PRODUCT_IS_NOT_MODERATED","message":"Product is not moderated"}', 400)

    monkeypatch.setattr(ozon_client, "update_stocks", _update_stocks)
    resp1 = api_client.post(f"/api/publish/{task1.id}/sync-stock").json()
    assert resp1["stockStatus"] == "pending_moderation"
    assert resp1["error"] == publish_service.STOCK_WAIT_MESSAGE
    assert "库存设置失败" not in (resp1["error"] or "")
    assert resp1["progress"].get("stock_sync_attempts") == 1

    def _update_stocks_price(items, **kwargs):
        return {"result": [{"updated": False, "errors": [{"code": "PRICE_IS_NOT_SENT", "message": "Price is not sent"}]}]}

    monkeypatch.setattr(ozon_client, "update_stocks", _update_stocks_price)
    resp2 = api_client.post(f"/api/publish/{task2.id}/sync-stock").json()
    assert resp2["stockStatus"] == "pending_moderation"
    assert resp2["error"] == publish_service.STOCK_PRICE_WAIT_MESSAGE
    assert "库存设置失败" not in (resp2["error"] or "")
    assert resp2["progress"].get("stock_sync_attempts") == 1


def test_stock_error_translator_moderation_and_price():
    for code in ("Product is not moderated", "PRODUCT_IS_NOT_MODERATED"):
        msg = translate_ozon_error(code)
        assert "审核" in msg and "库存" in msg
    for code in ("Price is not sent", "PRICE_IS_NOT_SENT"):
        msg = translate_ozon_error(code)
        assert "价格" in msg and "库存" in msg


def test_stock_wait_cap_sets_failed_and_stops_polling(api_client, db_session, monkeypatch):
    store = _store(api_client)
    old = publish_service.now() - timedelta(seconds=600)
    task, record = _task_with_record(
        db_session,
        store["id"],
        task_id="task-wait-cap",
        status="published",
        stock_status="pending_moderation",
        updated_at=old,
        progress={"stock_sync_attempts": publish_service.STOCK_SYNC_MAX_ATTEMPTS - 1},
    )
    info_calls = []

    def _info(*a, **k):
        info_calls.append(k)
        return _pending_info()

    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", _info)
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: {"result": []})

    resp = api_client.post("/api/publish/refresh-processing")
    assert resp.status_code == 200, resp.text
    assert resp.json()["updated"] == 1

    db_session.refresh(task)
    assert task.status == "published"
    assert task.stock_status == "failed"
    assert task.error == publish_service.STOCK_WAIT_CAP_MESSAGE
    assert task.progress["stock_sync_attempts"] == publish_service.STOCK_SYNC_MAX_ATTEMPTS
    assert task.progress["stock_terminal"] is True
    record_data = api_client.get(f"/api/publish-records/{record.id}").json()
    assert record_data["stockStatus"] == "failed"
    assert record_data["error"] == publish_service.STOCK_WAIT_CAP_MESSAGE

    info_calls.clear()
    resp2 = api_client.post("/api/publish/refresh-processing")
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["total"] == 0
    assert info_calls == []


def test_published_refresh_empty_import_does_not_downgrade_status_or_catalog(api_client, db_session, monkeypatch):
    store = _store(api_client)
    old = publish_service.now() - timedelta(seconds=600)
    task, record = _task_with_record(
        db_session,
        store["id"],
        task_id="task-published-empty",
        status="published",
        stock_status="pending_moderation",
        error="平台提示：需补充属性；库存设置失败: 旧库存错误",
        updated_at=old,
    )
    catalog_calls = []
    monkeypatch.setattr(catalog_service, "update_product", lambda *a, **k: catalog_calls.append((a, k)))
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": []}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _pending_info())
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: {"result": []})

    resp = api_client.post("/api/publish/refresh-processing")
    assert resp.status_code == 200, resp.text
    assert resp.json()["updated"] == 1
    assert catalog_calls == []

    db_session.refresh(task)
    assert task.status == "published"
    assert task.stock_status == "pending_moderation"
    assert task.error == f"平台提示：需补充属性；{publish_service.STOCK_WAIT_MESSAGE}"
    record_data = api_client.get(f"/api/publish-records/{record.id}").json()
    assert record_data["status"] == "published"
    assert record_data["error"] == f"平台提示：需补充属性；{publish_service.STOCK_WAIT_MESSAGE}"


def test_published_refresh_error_updates_interval_and_keeps_status(api_client, db_session, monkeypatch):
    store = _store(api_client)
    old = publish_service.now() - timedelta(seconds=600)
    task, record = _task_with_record(
        db_session,
        store["id"],
        task_id="task-published-error",
        status="published_with_errors",
        stock_status="pending_moderation",
        error="平台提示：需补充属性",
        updated_at=old,
    )
    catalog_calls = []
    monkeypatch.setattr(catalog_service, "update_product", lambda *a, **k: catalog_calls.append((a, k)))

    def _raise(*a, **k):
        raise ozon_client.OzonAPIError("Ozon API 错误: 503 service unavailable", 503)

    monkeypatch.setattr(ozon_client, "get_import_info", _raise)
    resp = api_client.post("/api/publish/refresh-processing")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["failed"] == 1
    assert data["updated"] == 0
    assert catalog_calls == []

    db_session.refresh(task)
    assert task.status == "published_with_errors"
    assert task.stock_status == "pending_moderation"
    assert task.error == "平台提示：需补充属性"
    assert task.updated_at > old
    assert task.progress.get("stock_last_error")
    db_session.refresh(record)
    assert record.status == "published_with_errors"
    assert record.error == "平台提示：需补充属性"

    resp2 = api_client.post("/api/publish/refresh-processing")
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["total"] == 0


def test_product_info_missing_or_error_skips_stock_write(api_client, db_session, monkeypatch):
    store = _store(api_client)
    task_missing, _ = _task_with_record(
        db_session, store["id"], task_id="task-info-missing", status="published", stock_status="pending_moderation"
    )
    task_error, _ = _task_with_record(
        db_session, store["id"], task_id="task-info-error", status="published", stock_status="pending_moderation"
    )
    stock_calls = []
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: None)
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: stock_calls.append(a) or {"result": []})

    resp = api_client.post(f"/api/publish/{task_missing.id}/sync-stock")
    assert resp.status_code == 200, resp.text
    assert resp.json()["stockStatus"] == "pending_moderation"
    assert resp.json()["error"] == publish_service.STOCK_UNKNOWN_MESSAGE
    assert resp.json()["progress"].get("stock_sync_attempts") == 1
    assert stock_calls == []

    def _raise(*a, **k):
        raise RuntimeError("network timeout")

    monkeypatch.setattr(ozon_client, "get_product_info", _raise)
    resp2 = api_client.post(f"/api/publish/{task_error.id}/sync-stock")
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["stockStatus"] == "pending_moderation"
    assert resp2.json()["error"] == publish_service.STOCK_UNKNOWN_MESSAGE
    assert stock_calls == []


def test_rejected_moderation_and_status_failed_are_terminal(api_client, db_session, monkeypatch):
    store = _store(api_client)
    declined = _pending_info()
    declined["statuses"].update({"moderate_status": "declined", "status_failed": "MODERATION_DECLINED"})
    declined["errors"] = [{
        "level": "error",
        "code": "MODERATION_DECLINED",
        "texts": {"description": "Product declined by moderation"},
    }]
    failed_status = _pending_info()
    failed_status["statuses"].update({"moderate_status": "pending", "status_failed": "VALIDATION_FAILED"})

    task1, _ = _task_with_record(
        db_session, store["id"], task_id="task-declined", status="published", stock_status="pending_moderation"
    )
    task2, _ = _task_with_record(
        db_session, store["id"], task_id="task-status-failed", status="published", stock_status="pending_moderation"
    )
    stock_calls = []
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: declined)
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: stock_calls.append(a) or {"result": []})

    resp1 = api_client.post(f"/api/publish/{task1.id}/sync-stock")
    assert resp1.status_code == 200, resp1.text
    data1 = resp1.json()
    assert data1["stockStatus"] == "failed"
    assert "库存设置失败" in data1["error"]
    assert data1["progress"].get("stock_terminal") is True
    assert stock_calls == []

    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: failed_status)
    resp2 = api_client.post(f"/api/publish/{task2.id}/sync-stock")
    assert resp2.status_code == 200, resp2.text
    data2 = resp2.json()
    assert data2["stockStatus"] == "failed"
    assert data2["error"].startswith("库存设置失败: ")
    assert data2["progress"].get("stock_terminal") is True
    assert stock_calls == []


def test_multi_sku_partial_success_keeps_done_keys_and_isolates_errors(api_client, db_session, monkeypatch):
    store = _store(api_client)
    item1 = {"status": "imported", "product_id": 1001, "offer_id": "offer-1", "errors": []}
    item2 = {"status": "imported", "product_id": 1002, "offer_id": "offer-2", "errors": []}
    task, record = _task_with_record(
        db_session,
        store["id"],
        task_id="task-multi-sku",
        status="published",
        stock_status="pending_moderation",
        ozon_product_ids=["1001", "1002"],
    )
    info_map = {
        1001: {"statuses": {"status": "price_sent", "moderate_status": "approved", "status_failed": ""}, "errors": []},
        1002: {"statuses": {"status": "price_sent", "moderate_status": "approved", "status_failed": ""}, "errors": []},
    }
    calls = []

    def _update(items, **kwargs):
        calls.append(items)
        if len(calls) == 1:
            return {"result": [
                {"product_id": 1001, "updated": True, "errors": []},
                {"product_id": 1002, "updated": False, "errors": [
                    {"code": "WAREHOUSE_NOT_FOUND", "message": "Warehouse not found"},
                ]},
            ]}
        return {"result": [{"product_id": 1002, "updated": True, "errors": []}]}

    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [item1, item2]}})
    monkeypatch.setattr(
        ozon_client,
        "get_product_info",
        lambda product_id=None, **k: info_map[int(product_id)],
    )
    monkeypatch.setattr(ozon_client, "update_stocks", _update)

    resp = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["stockStatus"] == "failed"
    assert "库存设置失败" in data["error"]
    assert publish_service.STOCK_WAIT_MESSAGE not in data["error"]
    assert "Warehouse not found" in data["error"]
    db_session.refresh(task)
    assert task.progress["stock_done_keys"] == ["pid:1001"]
    assert task.progress.get("stock_terminal") is None
    assert len(calls) == 1 and len(calls[0]) == 2

    resp2 = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert resp2.status_code == 200, resp2.text
    data2 = resp2.json()
    assert data2["stockStatus"] == "done"
    assert not (data2["error"] or "")
    assert data2["progress"].get("stock_sync_attempts") == 0
    assert "stock_done_keys" not in data2["progress"]
    assert len(calls) == 2
    assert [row["product_id"] for row in calls[1]] == [1002]
    assert api_client.get(f"/api/publish-records/{record.id}").json()["stockStatus"] == "done"


def test_multi_sku_pending_and_permanent_error_is_not_swallowed(api_client, db_session, monkeypatch):
    store = _store(api_client)
    item1 = {"status": "imported", "product_id": 2001, "offer_id": "offer-1", "errors": []}
    item2 = {"status": "imported", "product_id": 2002, "offer_id": "offer-2", "errors": []}
    task, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-mixed-error",
        status="published",
        stock_status="pending_moderation",
        ozon_product_ids=["2001", "2002"],
    )
    approved = {"statuses": {"status": "price_sent", "moderate_status": "approved", "status_failed": ""}, "errors": []}
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [item1, item2]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: approved)
    monkeypatch.setattr(
        ozon_client,
        "update_stocks",
        lambda *a, **k: {"result": [
            {"product_id": 2001, "updated": False, "errors": [
                {"code": "PRODUCT_IS_NOT_MODERATED", "message": "Product is not moderated"}
            ]},
            {"product_id": 2002, "updated": False, "errors": [
                {"code": "INVALID_WAREHOUSE", "message": "Warehouse is invalid"}
            ]},
        ]},
    )

    resp = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["stockStatus"] == "failed"
    assert data["error"].startswith("库存设置失败: ")
    assert "Warehouse is invalid" in data["error"]
    assert data["progress"].get("stock_terminal") is None


def test_repeated_failed_sync_replaces_old_stock_error_without_duplication(api_client, db_session, monkeypatch):
    store = _store(api_client)
    task, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-error-dedup",
        status="published",
        stock_status="failed",
        error="平台提示：需补充属性；库存设置失败: 旧库存错误",
    )
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _approved_info())
    monkeypatch.setattr(
        ozon_client,
        "update_stocks",
        lambda *a, **k: {"result": [{"updated": False, "errors": [
            {"code": "INVALID_WAREHOUSE", "message": "Warehouse is invalid"}
        ]}]},
    )

    for _ in range(2):
        resp = api_client.post(f"/api/publish/{task.id}/sync-stock")
        assert resp.status_code == 200, resp.text
        err = resp.json()["error"]
        assert err.count("库存设置失败") == 1
        assert err.startswith("平台提示：需补充属性；库存设置失败: ")
        assert "Warehouse is invalid" in err


def test_clock_helper_normalizes_database_timestamp():
    aware = datetime(2026, 12, 24, 12, 30, tzinfo=timezone(timedelta(hours=8)))
    assert publish_service._db_now_naive(aware) == datetime(2026, 12, 24, 12, 30)
    assert publish_service._db_now_naive(datetime(2026, 12, 24, 12, 30)) == datetime(2026, 12, 24, 12, 30)

    class _FakeSession:
        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def scalar(self, _stmt):
            return aware

    assert publish_service._clock(_FakeSession()) == datetime(2026, 12, 24, 12, 30)

    class _FailingSession:
        def get_bind(self):
            raise RuntimeError("no bind")

    fallback = publish_service._clock(_FailingSession())
    assert isinstance(fallback, datetime)
