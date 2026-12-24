"""库存审核等待与自动补设库存测试（Ozon HTTP 全部 mock）。"""
from __future__ import annotations

from datetime import timedelta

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
):
    task = publish_service.PublishTask(
        id=task_id,
        product_id="product-stock",
        store_id=store_id,
        status=status,
        ozon_task_id="ozon-task-stock",
        ozon_product_ids=["7470180845"],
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
    assert task.progress.get("stock_sync_attempts") is None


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
