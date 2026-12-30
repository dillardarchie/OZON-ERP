"""publish 模块测试：Ozon HTTP 与后台队列均 mock。"""
from __future__ import annotations

from contextlib import contextmanager

from erp.modules.catalog import service as catalog_service
from erp.modules.publish import service as publish_service
from erp.shared import ozon_client


def _store(api_client):
    return api_client.post(
        "/api/stores",
        json={
            "storeId": "publish-store",
            "alias": "发布店铺",
            "currency": "RUB",
            "clientId": "cid-publish",
            "apiKey": "key-publish",
            "authStatus": "active",
        },
    ).json()


def _product(api_client):
    return api_client.post(
        "/api/products/collect",
        json={
            "title": "待发布商品",
            "platform": "manual",
            "price": 1200,
            "oldPrice": 1500,
            "images": ["https://img.example/product.jpg"],
            "skus": [{"offerId": "offer-publish", "price": 1200, "stock": 5}],
            "sourceId": "source-1",
            "sourceName": "1688分销",
            "descriptionCategoryId": 17028741,
            "typeId": 92851,
            "attributes": [{"id": 1000, "value": "测试属性"}],
            "sourceLink": "https://detail.1688.com/item.htm?id=1",
        },
    ).json()


def test_build_items_and_create_record(api_client, db_session, monkeypatch):
    store = _store(api_client)
    product = _product(api_client)
    items = publish_service.build_items(product, price_offset=10)
    assert len(items) == 1
    assert items[0]["offer_id"] == "offer-publish"
    # Ozon /v3/product/import 的 price/old_price 是顶层字符串（不是改价接口的嵌套形状）
    assert float(items[0]["price"]) == 1210.0
    assert float(items[0]["old_price"]) == 1510.0
    assert items[0]["description_category_id"] == 17028741
    assert items[0]["type_id"] == 92851
    assert items[0]["currency_code"]
    assert items[0]["vat"] == "0"
    assert items[0]["sources"][0]["offer_id"] == "offer-publish"
    assert float(items[0]["sources"][0]["price"]) == 1210.0

    queued = []
    monkeypatch.setattr(publish_service.jobs, "submit", lambda *args, **kwargs: queued.append(args) or {"id": "job"})
    task, record = publish_service.create_task(db_session, product["id"], store["id"], price_offset=10)
    assert task.status == "pending"
    assert record.status == "pending"
    assert task.product_id == product["id"]
    assert queued and queued[0][0] == "publish"

    records = api_client.get("/api/publish-records").json()
    assert records["total"] == 1
    assert records["list"][0]["title"] == "待发布商品"
    stats = api_client.get("/api/publish-records/stats").json()
    assert stats["stats"]["pending"] == 1


def test_submit_publish_success_without_real_ozon(api_client, db_session, monkeypatch):
    store = _store(api_client)
    product = _product(api_client)
    queued = []
    monkeypatch.setattr(publish_service.jobs, "submit", lambda *args, **kwargs: queued.append(args) or {"id": "job"})
    response = api_client.post(
        "/api/publish",
        json={"productIds": [product["id"]], "storeId": store["id"], "priceOffset": 0},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["count"] == 1
    assert len(data["taskIds"]) == 1
    assert data["failedCount"] == 0
    assert queued[0][0] == "publish"

    task = api_client.get(f"/api/publish/{data['taskIds'][0]}/status").json()
    assert task["status"] == "pending"


def test_execute_task_failure_is_persisted(api_client, db_session, monkeypatch):
    store = _store(api_client)
    product = _product(api_client)
    monkeypatch.setattr(publish_service.ozon_client, "import_products", lambda *a, **k: (_ for _ in ()).throw(ozon_client.OzonAPIError("mock Ozon failure", 502)))
    task = publish_service.PublishTask(
        id="task-failure-1", product_id=product["id"], store_id=store["id"], status="pending", progress={}
    )
    db_session.add(task)
    db_session.flush()
    record = publish_service.PublishRecord(product_id=product["id"], title=product["title"], store_id=store["id"], status="pending")
    db_session.add(record)
    db_session.commit()

    @contextmanager
    def test_scope():
        yield db_session

    monkeypatch.setattr(publish_service, "session_scope", test_scope)
    publish_service._execute_task(task.id)
    row = api_client.get(f"/api/publish/{task.id}/status").json()
    assert row["status"] == "failed"
    assert "mock Ozon failure" in row["error"]


def test_retry_requires_failed_and_requeues(api_client, db_session, monkeypatch):
    product = _product(api_client)
    store = _store(api_client)
    task = publish_service.PublishTask(id="task-retry-1", product_id=product["id"], store_id=store["id"],
                                       status="failed", error="old", progress={"offerIds": ["old"]})
    db_session.add(task)
    db_session.commit()
    queued = []
    monkeypatch.setattr(publish_service.jobs, "submit", lambda *args, **kwargs: queued.append(args) or {"id": "job"})
    response = api_client.post(f"/api/publish/{task.id}/retry")
    assert response.status_code == 200
    assert response.json()["status"] == "pending"
    assert queued and queued[0][0] == "publish"

    pending = publish_service.PublishTask(id="task-pending-1", product_id=product["id"], status="pending", progress={})
    db_session.add(pending)
    db_session.commit()
    rejected = api_client.post(f"/api/publish/{pending.id}/retry")
    assert rejected.status_code == 400


def test_submit_existing_record_reuses_it(api_client, db_session, monkeypatch):
    store = _store(api_client)
    product = _product(api_client)
    record = api_client.post('/api/publish-records', json={'productId': product['id'], 'storeId': store['id']}).json()
    assert record['title'] == '待发布商品'
    queued = []
    monkeypatch.setattr(publish_service.jobs, 'submit', lambda *args, **kwargs: queued.append(args) or {'id': 'job'})
    task = api_client.post(f"/api/publish-records/{record['id']}/submit").json()
    records = api_client.get('/api/publish-records').json()
    assert records['total'] == 1
    assert records['list'][0]['publishTaskId'] == task['id']
    assert queued


def test_refresh_processing_updates_record_and_product(api_client, db_session, monkeypatch):
    store = _store(api_client)
    product = _product(api_client)
    task = publish_service.PublishTask(
        id='task-poll-1', product_id=product['id'], store_id=store['id'],
        status='processing', ozon_task_id='ozon-task-1', progress={},
    )
    record = publish_service.PublishRecord(
        product_id=product['id'], title=product['title'], store_id=store['id'],
        status='processing', publish_task_id='task-poll-1', ozon_task_id='ozon-task-1',
    )
    db_session.add_all([task, record])
    db_session.commit()
    monkeypatch.setattr(ozon_client, 'get_import_info', lambda *a, **k: {'result': {'items': [{'status': 'imported', 'product_id': 'ozon-product-9'}]}})

    refreshed = api_client.post('/api/publish/refresh-processing')
    assert refreshed.status_code == 200
    assert refreshed.json()['updated'] == 1
    assert api_client.get(f"/api/publish/{task.id}/status").json()['status'] == 'published'
    published_product = api_client.get(f"/api/products/{product['id']}").json()
    assert published_product['status'] == 'published'
    assert published_product['ozonProductId'] == 'ozon-product-9'
    assert api_client.get('/api/publish-records').json()['list'][0]['status'] == 'published'


def test_publish_records_batch_and_delete(api_client, db_session, monkeypatch):
    product = _product(api_client)
    response = api_client.post("/api/publish-records/batch", json={"productIds": [product["id"]]})
    assert response.status_code == 200
    assert response.json()["count"] == 1
    records = api_client.get("/api/publish-records").json()["list"]
    record_id = records[0]["id"]
    assert api_client.put(f"/api/publish-records/{record_id}", json={"note": "审核备注", "publisher": "管理员"}).status_code == 200
    assert api_client.get(f"/api/publish-records/{record_id}").json()["note"] == "审核备注"
    assert api_client.post("/api/publish-records/batch/delete", json={"ids": [record_id]}).json()["deleted"] == 1


def test_submit_publish_persists_warehouse_stock_and_store_resolution(api_client, db_session, monkeypatch):
    """POST /api/publish 契约：storeId 支持本地主键/Ozon 店铺 ID；warehouseId/stock 落库语义。"""
    store = _store(api_client)
    product = _product(api_client)
    monkeypatch.setattr(publish_service.jobs, "submit", lambda *args, **kwargs: {"id": "job"})

    # 本地主键 + 仓库 + stock=0：0 是明确设置的库存，必须原样落库 0
    response = api_client.post(
        "/api/publish",
        json={
            "productIds": [product["id"]],
            "platform": "ozon",
            "storeId": store["id"],
            "warehouseId": 123456,
            "stock": 0,
            "publishMode": "split",
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["count"] == 1
    assert data["failedCount"] == 0
    assert data["errors"] == []
    db_session.expire_all()
    task = db_session.get(publish_service.PublishTask, data["taskIds"][0])
    assert task is not None
    assert task.store_id == store["id"]
    assert task.warehouse_id == 123456
    assert task.stock == 0
    assert task.publish_mode == "split"

    # Ozon 店铺 ID 字符串解析到本地主键；stock=None（不设库存）保持 None
    response2 = api_client.post(
        "/api/publish",
        json={"productIds": [product["id"]], "storeId": "publish-store", "stock": None},
    )
    assert response2.status_code == 200, response2.text
    task2_id = response2.json()["taskIds"][0]
    db_session.expire_all()
    task2 = db_session.get(publish_service.PublishTask, task2_id)
    assert task2 is not None
    assert task2.store_id == store["id"]
    assert task2.warehouse_id is None
    assert task2.stock is None


def test_submit_publish_partial_failure_and_all_failure_contract(api_client, monkeypatch):
    """多商品部分失败返回 200 + failedCount/errors；全部失败返回 400 detail={tasks, errors}。"""
    store = _store(api_client)
    product = _product(api_client)
    monkeypatch.setattr(publish_service.jobs, "submit", lambda *args, **kwargs: {"id": "job"})

    partial = api_client.post(
        "/api/publish",
        json={"productIds": [product["id"], "missing-product-1"], "storeId": store["id"]},
    )
    assert partial.status_code == 200, partial.text
    body = partial.json()
    assert body["count"] == 1
    assert body["failedCount"] == 1
    assert len(body["taskIds"]) == 1
    assert body["errors"] == [{"productId": "missing-product-1", "error": "商品不存在"}]

    failed = api_client.post(
        "/api/publish",
        json={"productIds": ["missing-product-1", "missing-product-2"], "storeId": store["id"]},
    )
    assert failed.status_code == 400
    detail = failed.json()["detail"]
    assert detail["tasks"] == []
    assert [item["productId"] for item in detail["errors"]] == ["missing-product-1", "missing-product-2"]
    assert all(item["error"] == "商品不存在" for item in detail["errors"])


def test_stores_publish_options_active_compatible_and_single_store_error_isolated(api_client, monkeypatch):
    """stores-publish-options 兼容 active/已授权，单店仓库/额度失败不阻断其它店。"""
    active = api_client.post(
        "/api/stores",
        json={"storeId": "opt-active", "alias": "激活店", "authStatus": "active"},
    ).json()
    authorized = api_client.post(
        "/api/stores",
        json={"storeId": "opt-authorized", "alias": "已授权店", "authStatus": "已授权"},
    ).json()
    api_client.post(
        "/api/stores",
        json={"storeId": "opt-pending", "alias": "待授权店", "authStatus": "pending"},
    )

    calls = []

    def fake_warehouses(session, store_id):
        calls.append(("warehouse", store_id))
        if store_id == active["id"]:
            raise ValueError("仓库接口失败")
        return [{"warehouseId": 1001, "name": "主仓", "status": "working", "isRfbs": False}]

    def fake_limits(session, store_id):
        calls.append(("limits", store_id))
        if store_id == active["id"]:
            raise ValueError("额度接口失败")
        return {
            "dailyRemain": 30,
            "dailyLimit": 50,
            "dailyUsage": 20,
            "totalRemain": 100,
            "totalLimit": 200,
            "totalUsage": 100,
        }

    monkeypatch.setattr(publish_service, "list_warehouses", fake_warehouses)
    monkeypatch.setattr(publish_service, "get_limits", fake_limits)

    response = api_client.get("/api/publish/stores-publish-options")
    assert response.status_code == 200
    stores = {item["storeId"]: item for item in response.json()["stores"]}
    assert set(stores) == {"opt-active", "opt-authorized"}

    failed_store = stores["opt-active"]
    assert failed_store["id"] == active["id"]
    assert failed_store["warehouses"] == []
    assert "仓库接口失败" in failed_store["warehouseError"]
    assert failed_store["limits"] is None
    assert "额度接口失败" in failed_store["limitError"]

    ok_store = stores["opt-authorized"]
    assert ok_store["id"] == authorized["id"]
    assert ok_store["warehouseError"] is None
    assert ok_store["warehouses"][0]["warehouseId"] == 1001
    assert ok_store["limitError"] is None
    assert ok_store["limits"]["dailyRemain"] == 30
    assert {call[1] for call in calls} == {active["id"], authorized["id"]}
