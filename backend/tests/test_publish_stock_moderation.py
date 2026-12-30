"""库存审核等待与自动补设库存测试（Ozon HTTP 全部 mock）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import event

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


def _product_info(pid, *, status="price_sent", moderate="approved", failed="", errors=None):
    return {
        "id": pid,
        "offer_id": f"offer-{pid}",
        "statuses": {
            "status": status,
            "status_failed": failed,
            "moderate_status": moderate,
            "validation_status": "success",
            "is_created": True,
        },
        "errors": errors or [],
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


def test_ten_stock_rows_with_duplicate_moderation_rejection_fail_task_and_record_once(api_client, db_session, monkeypatch):
    store = _store(api_client)
    task, record = _task_with_record(
        db_session, store["id"], task_id="task-duplicate-ten",
        status="published", stock_status="pending_moderation",
        ozon_product_ids=[str(7500000000 + index) for index in range(10)],
    )
    items = [{
        "status": "imported", "product_id": 7500000000 + index,
        "offer_id": f"offer-{index}", "errors": [],
    } for index in range(10)]
    duplicate = {
        **_pending_info(),
        "statuses": {"status": "failed", "moderate_status": "declined",
                      "status_failed": "crossborder_duplicate_limit"},
        "errors": [{
            "code": "crossborder_duplicate_limit",
            "texts": {"message": "Одинаковых товаров уже достаточно, товар недоступен к созданию"},
        }],
    }
    lookups = []
    stock_calls = []
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": items}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: lookups.append(1) or duplicate)
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda *a, **k: [duplicate] * 10)
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: stock_calls.append(a) or {"result": []})

    response = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "failed"
    assert data["stockStatus"] == "failed"
    assert "库存设置失败" not in data["error"]
    assert "重复商品" in data["error"]
    assert data["progress"]["moderation_rejected"] is True
    assert data["progress"]["stock_terminal"] is True
    assert stock_calls == []
    db_session.refresh(record)
    assert record.status == "failed"
    assert record.error == data["error"]

    previous_lookups = len(lookups)
    response = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert response.status_code == 200, response.text
    assert len(lookups) == previous_lookups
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
        1001: _product_info(1001),
        1002: _product_info(1002),
    }
    calls = []
    batch_calls = []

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

    def _batch(ids, **kwargs):
        batch_calls.append((list(ids), kwargs))
        return [info_map[int(pid)] for pid in ids if int(pid) in info_map]

    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [item1, item2]}})
    monkeypatch.setattr(
        ozon_client,
        "get_product_info",
        lambda product_id=None, **k: info_map[int(product_id)],
    )
    monkeypatch.setattr(ozon_client, "get_product_info_list", _batch)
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
    assert len(batch_calls) == 1 and batch_calls[0][0] == [1001, 1002]

    resp2 = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert resp2.status_code == 200, resp2.text
    data2 = resp2.json()
    assert data2["stockStatus"] == "done"
    assert not (data2["error"] or "")
    assert data2["progress"].get("stock_sync_attempts") == 0
    assert "stock_done_keys" not in data2["progress"]
    assert len(calls) == 2
    assert [row["product_id"] for row in calls[1]] == [1002]
    assert len(batch_calls) == 1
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
    info_map = {2001: _product_info(2001), 2002: _product_info(2002)}
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [item1, item2]}})
    monkeypatch.setattr(
        ozon_client,
        "get_product_info_list",
        lambda ids, **k: [info_map[int(pid)] for pid in ids if int(pid) in info_map],
    )
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _product_info(2001))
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


def test_repeated_multi_permanent_errors_do_not_accumulate(api_client, db_session, monkeypatch):
    store = _store(api_client)
    item1 = {"status": "imported", "product_id": 3001, "offer_id": "offer-1", "errors": []}
    item2 = {"status": "imported", "product_id": 3002, "offer_id": "offer-2", "errors": []}
    task, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-multi-permanent",
        status="published",
        stock_status="failed",
        error="平台提示：需补充属性；库存设置失败: 旧错误A；旧错误B",
        ozon_product_ids=["3001", "3002"],
    )
    info_map = {3001: _product_info(3001), 3002: _product_info(3002)}
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [item1, item2]}})
    monkeypatch.setattr(
        ozon_client,
        "get_product_info_list",
        lambda ids, **k: [info_map[int(pid)] for pid in ids if int(pid) in info_map],
    )
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _product_info(3001))
    monkeypatch.setattr(
        ozon_client,
        "update_stocks",
        lambda *a, **k: {"result": [
            {"product_id": 3001, "updated": False, "errors": [
                {"code": "WAREHOUSE_NOT_FOUND", "message": "Warehouse not found"}
            ]},
            {"product_id": 3002, "updated": False, "errors": [
                {"code": "INVALID_WAREHOUSE", "message": "Warehouse is invalid"}
            ]},
        ]},
    )

    for _ in range(2):
        resp = api_client.post(f"/api/publish/{task.id}/sync-stock")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        err = data["error"]
        assert err.startswith("平台提示：需补充属性；库存设置失败: ")
        assert err.count("库存设置失败") == 1
        assert err.count("Warehouse not found") == 1
        assert err.count("Warehouse is invalid") == 1
        assert data["stockStatus"] == "failed"
        assert data["progress"].get("stock_terminal") is None


def test_repeated_rejected_multi_errors_do_not_accumulate(api_client, db_session, monkeypatch):
    store = _store(api_client)
    task, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-rejected-dedup",
        status="published",
        stock_status="pending_moderation",
        error="平台提示：需补充属性；库存设置失败: 旧错误A；旧错误B",
    )
    rejected = _product_info(
        7470180845,
        status="processing",
        moderate="declined",
        failed="MODERATION_DECLINED",
        errors=[
            {"level": "error", "code": "MODERATION_DECLINED", "texts": {"description": "Product declined by moderation"}},
            {"level": "error", "code": "BRAND_MISSING", "texts": {"description": "Brand is not specified"}},
        ],
    )
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: rejected)
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: {"result": []})

    first_err = None
    for _ in range(2):
        resp = api_client.post(f"/api/publish/{task.id}/sync-stock")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        rejected_msg = data["progress"]["stock_rejected_messages"]["pid:7470180845"]
        assert rejected_msg.count("；") == 1
        err = data["error"]
        assert err == f"平台提示：需补充属性；库存设置失败: {rejected_msg}"
        assert err.count("库存设置失败") == 1
        assert err.count(rejected_msg) == 1
        assert data["stockStatus"] == "failed"
        assert data["progress"].get("stock_terminal") is True
        if first_err is None:
            first_err = err
        else:
            assert err == first_err


def test_rejected_sku_keeps_waiting_sku_retrying_until_ready_then_terminal(api_client, db_session, monkeypatch):
    store = _store(api_client)
    old = publish_service.now() - timedelta(seconds=600)
    item1 = {"status": "imported", "product_id": 5001, "offer_id": "offer-1", "errors": []}
    item2 = {"status": "imported", "product_id": 5002, "offer_id": "offer-2", "errors": []}
    task, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-rejected-waiting",
        status="published",
        stock_status="failed",
        updated_at=old,
        ozon_product_ids=["5001", "5002"],
    )
    info_map = {
        5001: _product_info(
            5001,
            status="processing",
            moderate="declined",
            failed="MODERATION_DECLINED",
            errors=[
                {"level": "error", "code": "MODERATION_DECLINED", "texts": {"description": "Product declined by moderation"}},
                {"level": "error", "code": "BRAND_MISSING", "texts": {"description": "Brand is not specified"}},
            ],
        ),
        5002: _product_info(5002, status="processing", moderate="pending", failed=""),
    }

    def _batch(ids, **k):
        return [info_map[int(pid)] for pid in ids if int(pid) in info_map]

    def _single(product_id=None, **k):
        return info_map[int(product_id)]

    stock_calls = []

    def _update(rows, **kwargs):
        stock_calls.append(rows)
        return {"result": [
            {"product_id": row["product_id"], "updated": True, "errors": []}
            for row in rows
        ]}

    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [item1, item2]}})
    monkeypatch.setattr(ozon_client, "get_product_info_list", _batch)
    monkeypatch.setattr(ozon_client, "get_product_info", _single)
    monkeypatch.setattr(ozon_client, "update_stocks", _update)

    resp1 = api_client.post("/api/publish/refresh-processing")
    assert resp1.status_code == 200, resp1.text
    assert resp1.json()["updated"] == 1
    db_session.refresh(task)
    assert task.stock_status == "failed"
    assert stock_calls == []
    assert task.progress.get("stock_terminal") is None
    assert task.progress["stock_rejected_keys"] == ["pid:5001"]
    rejected_msg = task.progress["stock_rejected_messages"]["pid:5001"]
    assert task.error == f"库存设置失败: {rejected_msg}"
    assert task.error.count("库存设置失败") == 1

    info_map[5002] = _product_info(5002)
    task.updated_at = publish_service.now() - timedelta(seconds=600)
    db_session.commit()
    resp2 = api_client.post("/api/publish/refresh-processing")
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["updated"] == 1
    db_session.refresh(task)
    assert len(stock_calls) == 1
    assert [row["product_id"] for row in stock_calls[0]] == [5002]
    assert task.stock_status == "failed"
    assert task.progress.get("stock_terminal") is True
    assert task.progress["stock_done_keys"] == ["pid:5002"]
    assert task.progress["stock_rejected_keys"] == ["pid:5001"]
    assert task.progress["stock_rejected_messages"]["pid:5001"] == rejected_msg
    err = task.error
    assert err == f"库存设置失败: {rejected_msg}"
    assert err.count("库存设置失败") == 1
    assert err.count(rejected_msg) == 1

    task.updated_at = publish_service.now() - timedelta(seconds=600)
    db_session.commit()
    resp3 = api_client.post("/api/publish/refresh-processing")
    assert resp3.status_code == 200, resp3.text
    assert resp3.json()["total"] == 0
    assert len(stock_calls) == 1

    manual = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert manual.status_code == 200, manual.text
    assert manual.json()["error"] == err
    assert len(stock_calls) == 1


def test_multi_sku_prefetches_product_infos_in_single_batch(api_client, db_session, monkeypatch):
    store = _store(api_client)
    items = [
        {"status": "imported", "product_id": pid, "offer_id": f"offer-{pid}", "errors": []}
        for pid in (6001, 6002, 6003)
    ]
    info_map = {pid: _product_info(pid) for pid in (6001, 6002, 6003)}
    task, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-batch-prefetch",
        status="published",
        stock_status="pending_moderation",
        ozon_product_ids=["6001", "6002", "6003"],
    )
    batch_calls = []
    single_calls = []
    update_calls = []

    def _batch(ids, **kwargs):
        batch_calls.append((list(ids), kwargs))
        return [info_map[int(pid)] for pid in ids if int(pid) in info_map]

    def _single(*args, **kwargs):
        single_calls.append((args, kwargs))
        return info_map[6001]

    def _update(rows, **kwargs):
        update_calls.append(rows)
        return {"result": [
            {"product_id": row["product_id"], "updated": True, "errors": []}
            for row in rows
        ]}

    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": items}})
    monkeypatch.setattr(ozon_client, "get_product_info_list", _batch)
    monkeypatch.setattr(ozon_client, "get_product_info", _single)
    monkeypatch.setattr(ozon_client, "update_stocks", _update)

    resp = api_client.post(f"/api/publish/{task.id}/sync-stock")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["stockStatus"] == "done"
    assert not (data["error"] or "")
    assert len(batch_calls) == 1
    assert batch_calls[0][0] == [6001, 6002, 6003]
    assert single_calls == []
    assert len(update_calls) == 1 and len(update_calls[0]) == 3
    db_session.refresh(task)
    assert task.stock_status == "done"
    assert task.progress.get("stock_sync_attempts") == 0


def test_refresh_processing_filters_terminal_and_capped_in_sql_with_limit(api_client, db_session, monkeypatch):
    store = _store(api_client)
    now = publish_service.now()
    terminal_task, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-sql-terminal",
        status="published",
        stock_status="failed",
        updated_at=now - timedelta(seconds=900),
        progress={"stock_terminal": True, "stock_sync_attempts": 3},
    )
    capped_task, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-sql-capped",
        status="published",
        stock_status="failed",
        updated_at=now - timedelta(seconds=800),
        progress={"stock_sync_attempts": publish_service.STOCK_SYNC_MAX_ATTEMPTS},
    )
    active_task, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-sql-active-1",
        status="published",
        stock_status="failed",
        updated_at=now - timedelta(seconds=700),
        progress={"stock_sync_attempts": 2},
    )
    active_task2, _ = _task_with_record(
        db_session,
        store["id"],
        task_id="task-sql-active-2",
        status="published",
        stock_status="failed",
        updated_at=now - timedelta(seconds=600),
        progress={"stock_sync_attempts": 2},
    )
    monkeypatch.setattr(ozon_client, "get_import_info", lambda *a, **k: {"result": {"items": [_import_item()]}})
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _approved_info())
    monkeypatch.setattr(
        ozon_client,
        "update_stocks",
        lambda *a, **k: {"result": [{"updated": True, "errors": []}]},
    )

    statements = []
    bind = db_session.get_bind()

    def _capture(conn, cursor, statement, parameters, context, executemany):
        if "FROM publish_tasks" in statement and "ORDER BY publish_tasks.updated_at" in statement:
            statements.append((statement, parameters))

    event.listen(bind, "before_cursor_execute", _capture)
    try:
        result = publish_service.refresh_processing_tasks(db_session, limit=1)
    finally:
        event.remove(bind, "before_cursor_execute", _capture)

    assert result["total"] == 1
    assert result["updated"] == 1
    assert len(statements) == 1
    sql, params = statements[0]
    assert "LIMIT" in sql.upper()
    sql_and_params = sql + " " + repr(params)
    assert "stock_terminal" in sql_and_params
    assert "stock_sync_attempts" in sql_and_params

    db_session.refresh(terminal_task)
    db_session.refresh(capped_task)
    db_session.refresh(active_task)
    db_session.refresh(active_task2)
    assert terminal_task.stock_status == "failed"
    assert terminal_task.progress["stock_sync_attempts"] == 3
    assert capped_task.stock_status == "failed"
    assert capped_task.progress["stock_sync_attempts"] == publish_service.STOCK_SYNC_MAX_ATTEMPTS
    assert active_task.stock_status == "done"
    assert active_task.progress.get("stock_sync_attempts") == 0
    assert active_task2.stock_status == "failed"
    assert active_task2.progress["stock_sync_attempts"] == 2


def test_manual_record_refresh_probes_published_tasks_without_extra_stock_write(api_client, db_session, monkeypatch):
    store = _store(api_client)
    old = publish_service.now() - timedelta(seconds=600)
    done_task, done_record = _task_with_record(
        db_session,
        store["id"],
        task_id="task-refresh-done",
        status="published",
        stock_status="done",
        updated_at=old,
    )
    error_task, error_record = _task_with_record(
        db_session,
        store["id"],
        task_id="task-refresh-no-stock",
        status="published_with_errors",
        stock_status="",
        stock=None,
        error="平台提示：需补充属性",
        updated_at=old,
    )
    import_calls = []
    stock_calls = []
    monkeypatch.setattr(
        ozon_client,
        "get_import_info",
        lambda task_id, **k: import_calls.append(task_id) or {"result": {"items": [_import_item()]}},
    )
    monkeypatch.setattr(ozon_client, "get_product_info", lambda *a, **k: _approved_info())
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **k: stock_calls.append(a) or {"result": []})

    resp1 = api_client.post(f"/api/publish-records/{done_record.id}/refresh")
    assert resp1.status_code == 200, resp1.text
    resp2 = api_client.post(f"/api/publish-records/{error_record.id}/refresh")
    assert resp2.status_code == 200, resp2.text
    assert len(import_calls) == 2
    assert stock_calls == []

    db_session.refresh(done_task)
    db_session.refresh(error_task)
    db_session.refresh(error_record)
    assert done_task.status == "published"
    assert done_task.stock_status == "done"
    assert done_task.updated_at > old
    assert error_task.status == "published_with_errors"
    assert error_task.stock is None
    assert error_task.error == "平台提示：需补充属性"
    assert error_task.updated_at > old
    assert error_task.progress.get("step") == "polled"
    assert error_record.status == "published_with_errors"
    assert error_record.error == "平台提示：需补充属性"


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


def test_refresh_task_preserves_raw_ozon_errors_and_translates_for_display(api_client, db_session, monkeypatch):
    from erp.modules.publish.models import PublishRecord, PublishTask

    store = _store(api_client)
    task, record = _task_with_record(
        db_session, store["id"], task_id="task-raw-ozon-errors", status="processing"
    )
    raw_error = {
        "code": "ERROR_ATTRIBUTE_IS_NOT_COLLECTION",
        "attribute_id": 85,
        "attribute_name": "Бренд",
        "description": "В поле можно выбрать только одно значение. Удалите лишние значения",
        "level": "error",
        "state": "error",
        "message": "single value attribute",
    }
    monkeypatch.setattr(
        ozon_client,
        "get_import_info",
        lambda *a, **k: {"result": {"items": [{
            "status": "failed",
            "offer_id": "offer-raw",
            "errors": [raw_error],
        }]}},
    )

    result = publish_service.refresh_task(db_session, task.id)
    assert result["status"] == "failed"
    expected = "单值属性超限：属性 Бренд（ID 85）仅允许填写 1 个值，不能填写多个"
    assert result["error"] == expected
    assert result["errors"] == [expected]
    assert result["error"] != ""

    db_session.expire_all()
    stored_task = db_session.get(PublishTask, task.id)
    stored_record = db_session.get(PublishRecord, record.id)
    assert stored_task.error == expected
    # 原始错误对象保留在已有 JSON 字段中（task.errors / progress.ozonErrors / record.errors）
    assert isinstance(stored_task.errors, list)
    raw_stored = stored_task.errors[0]
    assert raw_stored["code"] == "ERROR_ATTRIBUTE_IS_NOT_COLLECTION"
    assert raw_stored["attribute_id"] == 85
    assert raw_stored["attribute_name"] == "Бренд"
    assert raw_stored["description"] == raw_error["description"]
    assert raw_stored["level"] == "error"
    assert raw_stored["message"] == "single value attribute"
    assert stored_task.progress["ozonErrors"][0]["code"] == "ERROR_ATTRIBUTE_IS_NOT_COLLECTION"
    assert stored_task.progress["ozonErrors"][0]["attribute_id"] == 85
    assert stored_record.errors == stored_task.errors

    # 前端展示接口仍返回翻译后的 string[]
    displayed = publish_service.record_dict(stored_record, stored_task)
    assert displayed["errors"] == [expected]
    assert all(isinstance(item, str) for item in displayed["errors"])
