"""在线商品后台同步任务测试（Ozon HTTP 全部 mock，不触发真实同步/写入）。"""
from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from erp.modules.online_products import category_label, sync_jobs
from erp.modules.online_products.models import OnlineProduct, OnlineSyncJob
from erp.shared import ozon_client
from erp.shared.ozon_client import OzonAPIError


@pytest.fixture(autouse=True)
def _avoid_category_tree_network(monkeypatch):
    """类目路径仅用于展示；测试中禁止因本地类目库为空而真实请求 Ozon 类目树。"""
    monkeypatch.setattr(
        category_label,
        "resolve_or_number",
        lambda session, description_category_id, type_id=None: (
            f"Ozon类目#{description_category_id}" if description_category_id not in (None, "") else ""
        ),
    )


@pytest.fixture(autouse=True)
def _fast_retry_sleep(monkeypatch):
    """任务级只读重试退避在单元测试中不真正 sleep。"""
    monkeypatch.setattr(sync_jobs, "_sleep", lambda _seconds: None)


def _create_store(api_client, *, store_id="store-1", alias="测试店铺", client_id="cid-1",
                  api_key="key-1", auth_status="active", auth_type="api"):
    response = api_client.post(
        "/api/stores",
        json={
            "storeId": store_id,
            "alias": alias,
            "currency": "RUB",
            "clientId": client_id,
            "apiKey": api_key,
            "authStatus": auth_status,
            "authType": auth_type,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _ozon_info(product_id, offer_id, sku, *, name="测试商品", price="1200", old_price="1500"):
    return {
        "id": product_id,
        "offer_id": offer_id,
        "name": name,
        "primary_image": ["https://img.example/1.jpg"],
        "price": price,
        "old_price": old_price,
        "stocks": {"stocks": [{"present": 7}]},
        "sources": [{"source": "ozon", "count": 9}],
        "description_category_id": 17028741,
        "sku": sku,
        "status": "active",
    }


def _seed_products(db_session, store_id, count, prefix, *, store_name="测试店铺"):
    rows = [
        OnlineProduct(
            sku=f"{prefix}-SKU-{index}",
            title=f"本地商品 {prefix}-{index}",
            status="onsale",
            store=store_name,
            store_id=store_id,
            ozon_product_id=f"{prefix}-PID-{index}",
            ozon_offer_id=f"{prefix}-OFFER-{index}",
        )
        for index in range(count)
    ]
    db_session.add_all(rows)
    db_session.commit()
    return rows


def _sync_worker(monkeypatch):
    """让 job worker 在当前线程同步完成，便于断言终态（不依赖后台线程时序）。"""
    def _run(job_id, factory, kind, store_id):
        sync_jobs._run_job(job_id, factory, kind, store_id)
    monkeypatch.setattr(sync_jobs, "_start_worker", _run)


def _noop_worker(monkeypatch):
    monkeypatch.setattr(sync_jobs, "_start_worker", lambda *args, **kwargs: None)


# ===== 动态迁移 =====


def _revision(name):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sync_jobs_migration_upgrade_downgrade_and_reupgrade():
    revision = _revision("0040_online_sync_jobs")
    assert revision.revision == "0040_online_sync_jobs"
    assert revision.down_revision == "0039_optimizer_parallel"
    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        revision.upgrade()
        columns = {column["name"] for column in inspect(conn).get_columns("online_sync_jobs")}
        assert {
            "id", "kind", "store_id", "status", "total", "processed", "inserted", "updated",
            "unrated", "failed", "orphan_deleted", "error", "result_json",
        }.issubset(columns)
        assert {"created_at", "started_at", "finished_at", "updated_at", "cancel_requested"}.issubset(columns)
        indexes = {index["name"]: index["column_names"] for index in inspect(conn).get_indexes("online_sync_jobs")}
        assert indexes["ix_online_sync_jobs_kind_status_created_at"] == ["kind", "status", "created_at"]

        conn.exec_driver_sql(
            "INSERT INTO online_sync_jobs(id, kind, status, result_json) "
            "VALUES ('job-1', 'products', 'queued', '{}')"
        )
        assert conn.exec_driver_sql(
            "SELECT kind, status, total, processed, failed FROM online_sync_jobs WHERE id='job-1'"
        ).one() == ("products", "queued", 0, 0, 0)

        revision.downgrade()
        assert "online_sync_jobs" not in inspect(conn).get_table_names()

        revision.upgrade()
        assert "result_json" in {column["name"] for column in inspect(conn).get_columns("online_sync_jobs")}
        conn.exec_driver_sql(
            "INSERT INTO online_sync_jobs(id, kind, status) VALUES ('job-2', 'ratings', 'running')"
        )
        assert conn.exec_driver_sql("SELECT kind FROM online_sync_jobs").scalar_one() == "ratings"


# ===== POST 幂等 / latest / progress =====


def test_create_job_idempotent_by_kind_and_new_job_after_terminal(api_env, monkeypatch):
    client = api_env["client"]
    factory = api_env["factory"]
    _noop_worker(monkeypatch)

    first = client.post("/api/online-products/sync-jobs", json={"kind": "products"})
    assert first.status_code == 202
    payload = first.json()
    assert payload["jobId"] and payload["status"] == "queued" and payload["kind"] == "products"
    assert payload["percent"] == 0

    second = client.post("/api/online-products/sync-jobs", json={"kind": "products"})
    assert second.status_code == 202
    assert second.json()["jobId"] == payload["jobId"]

    ratings = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"})
    assert ratings.status_code == 202
    assert ratings.json()["jobId"] != payload["jobId"]

    with factory() as db:
        assert db.query(OnlineSyncJob).filter_by(kind="products").count() == 1
        job = db.get(OnlineSyncJob, payload["jobId"])
        job.status = "succeeded"
        db.commit()

    third = client.post("/api/online-products/sync-jobs", json={"kind": "products"})
    assert third.status_code == 202
    assert third.json()["jobId"] != payload["jobId"]

    latest = client.get("/api/online-products/sync-jobs/latest", params={"kind": "products"})
    assert latest.status_code == 200
    assert latest.json()["jobId"] == third.json()["jobId"]
    assert client.get("/api/online-products/sync-jobs/latest", params={"kind": "unknown"}).status_code == 400
    assert client.get("/api/online-products/sync-jobs/not-found").status_code == 404
    assert client.post("/api/online-products/sync-jobs", json={"kind": "other"}).status_code == 422


def test_job_progress_dto_and_latest(api_env):
    client = api_env["client"]
    factory = api_env["factory"]
    with factory() as db:
        job = OnlineSyncJob(
            id="job-progress", kind="products", store_id=None, status="running",
            total=688, processed=300, inserted=250, updated=40, failed=10, orphan_deleted=2,
            unrated=0, error="", result_json={"stores": []},
        )
        db.add(job)
        db.commit()
    body = client.get("/api/online-products/sync-jobs/job-progress").json()
    assert body["jobId"] == "job-progress"
    assert body["total"] == 688 and body["processed"] == 300
    assert body["percent"] == 43
    assert body["inserted"] == 250 and body["updated"] == 40
    assert body["failed"] == 10 and body["orphanDeleted"] == 2
    latest = client.get("/api/online-products/sync-jobs/latest", params={"kind": "products"}).json()
    assert latest["jobId"] == "job-progress"


# ===== products：全量进度、计数、仓库缓存 =====


def test_products_job_batches_150_products_progress_and_counts(api_env, monkeypatch):
    client = api_env["client"]
    factory = api_env["factory"]
    store = _create_store(client)
    _sync_worker(monkeypatch)
    batch_sizes = []
    warehouse_calls = []
    product_ids = [str(1000 + index) for index in range(150)]

    def fake_info_list(ids, **kwargs):
        batch_sizes.append(len(ids))
        rows = []
        for pid in ids:
            index = int(pid) - 1000
            rows.append(_ozon_info(pid, f"offer-{pid}", 5000 + index))
        return rows

    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": pid} for pid in product_ids])
    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info_list)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda skus, **kw: [
        {"sku": sku, "rating": 88.0} for sku in skus
    ])
    monkeypatch.setattr(ozon_client, "get_product_stocks", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "list_warehouses", lambda **kw: warehouse_calls.append(1) or {"warehouses": []})

    response = client.post("/api/online-products/sync-jobs", json={"kind": "products"})
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "succeeded"
    assert body["total"] == 150
    assert body["processed"] == 150
    assert body["percent"] == 100
    assert body["inserted"] == 150
    assert body["updated"] == 0
    assert body["failed"] == 0
    assert body["error"] == ""
    assert batch_sizes == [100, 50]
    # list_warehouses 提到任务级缓存：即使有两批也只调用一次（get_product_stocks 为空时不触发则最多一次）
    assert len(warehouse_calls) <= 1

    listed = client.get("/api/online-products", params={"pageSize": 500}).json()
    assert listed["total"] == 150
    assert all(row["storeId"] == store["id"] for row in listed["list"])
    with factory() as db:
        job = db.get(OnlineSyncJob, body["jobId"])
        assert job.status == "succeeded" and job.result_json["stores"][0]["total"] == 150


def test_products_job_second_run_updates_existing_rows(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    _create_store(client)
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": "1001"}])
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [_ozon_info("1001", "offer-1", 5678)])
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_stocks", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "list_warehouses", lambda **kw: {"warehouses": []})

    first = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert first["inserted"] == 1 and first["updated"] == 0
    second = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert second["jobId"] != first["jobId"]
    assert second["inserted"] == 0 and second["updated"] == 1 and second["failed"] == 0


def test_products_job_partial_and_all_failed(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    _create_store(client)
    product_ids = [str(1000 + index) for index in range(150)]
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": pid} for pid in product_ids])
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_stocks", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "list_warehouses", lambda **kw: {"warehouses": []})

    calls = {"count": 0}

    def flaky_info(ids, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OzonAPIError("Ozon API 错误: rate limit", 429)
        return [_ozon_info(pid, f"offer-{pid}", 5000 + int(pid)) for pid in ids]

    monkeypatch.setattr(ozon_client, "get_product_info_list", flaky_info)
    partial = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert partial["status"] == "partial"
    assert partial["processed"] == 150
    assert partial["failed"] == 100
    assert partial["inserted"] == 50
    assert "详情获取失败" in partial["error"]
    assert partial["result"]["errorCount"] >= 1
    assert client.get("/api/online-products", params={"pageSize": 500}).json()["total"] == 50

    def always_fail(ids, **kwargs):
        raise OzonAPIError("Ozon API 错误: boom", 500)

    monkeypatch.setattr(ozon_client, "get_product_info_list", always_fail)
    all_failed = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert all_failed["status"] == "failed"
    assert all_failed["failed"] == 150
    assert all_failed["processed"] == 150
    assert all_failed["inserted"] == 0
    assert "详情获取失败" in all_failed["error"]


def test_products_job_subcall_failures_are_counted_not_swallowed(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    _create_store(client)
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": "1001"}])
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [_ozon_info("1001", "offer-1", 5678)])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: (_ for _ in ()).throw(OzonAPIError("prices down", 502)))
    monkeypatch.setattr(ozon_client, "get_product_stocks", lambda **kw: (_ for _ in ()).throw(OzonAPIError("stocks down", 502)))
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **kw: (_ for _ in ()).throw(OzonAPIError("ratings down", 502)))

    body = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert body["status"] == "partial"
    assert body["inserted"] == 1 and body["failed"] == 0
    sub = body["result"]["subErrors"]
    assert sub["prices"] == 1 and sub["stocks"] == 1 and sub["ratings"] == 1
    assert "价格明细获取失败" in body["error"]
    assert "库存获取失败" in body["error"]
    assert "内容评分拉取失败" in body["error"]


# ===== products：多店范围 / 未授权跳过 / 单店 =====


def test_products_job_all_syncable_stores_skips_unauthorized_with_reason(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    good = _create_store(client, store_id="good", alias="正常店铺", client_id="cid-good", api_key="secret-good")
    _create_store(client, store_id="bad", alias="待授权店铺", client_id="cid-bad", api_key="",
                  auth_status="active", auth_type="cookie")
    called_clients = []

    def fake_list(**kw):
        called_clients.append(kw.get("client_id"))
        return [{"product_id": "1001"}]

    monkeypatch.setattr(ozon_client, "list_all_products", fake_list)
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [_ozon_info("1001", "offer-1", 5678)])
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_stocks", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "list_warehouses", lambda **kw: {"warehouses": []})

    body = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert called_clients == ["cid-good"]
    assert body["status"] == "partial"
    assert body["total"] == 1 and body["inserted"] == 1
    skipped = body["result"]["skippedStores"]
    assert len(skipped) == 1
    assert skipped[0]["alias"] == "待授权店铺"
    assert "Cookie" in skipped[0]["reason"] or "CK" in skipped[0]["reason"]
    assert "secret-good" not in str(body)
    rows = client.get("/api/online-products").json()["list"]
    assert [row["storeId"] for row in rows] == [good["id"]]


def test_products_job_single_store_scope(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    store_a = _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")
    called_clients = []

    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: called_clients.append(kw.get("client_id")) or [{"product_id": "2001"}])
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [_ozon_info("2001", "offer-a", 7001)])
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_stocks", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "list_warehouses", lambda **kw: {"warehouses": []})

    body = client.post("/api/online-products/sync-jobs", json={"kind": "products", "storeId": str(store_a["id"])}).json()
    assert called_clients == ["cid-a"]
    assert body["status"] == "succeeded"
    assert body["storeId"] == store_a["id"]
    rows = client.get("/api/online-products").json()["list"]
    assert len(rows) == 1 and rows[0]["storeId"] == store_a["id"]

    assert client.post("/api/online-products/sync-jobs", json={"kind": "products", "storeId": "missing-store"}).status_code == 404


def test_products_job_single_unauthorized_store_fails_with_reason(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    bad = _create_store(client, store_id="bad", alias="未授权店铺", client_id="cid-bad", api_key="",
                        auth_status="active", auth_type="cookie")
    called = []
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: called.append(1) or [])
    body = client.post("/api/online-products/sync-jobs", json={"kind": "products", "storeId": bad["id"]}).json()
    assert body["status"] == "failed"
    assert called == []
    assert "Cookie" in body["error"] or "CK" in body["error"]
    assert body["result"]["skippedStores"][0]["reason"]


# ===== ratings：计数、严格 SKU、storeId 过滤、未授权失败原因 =====


def test_ratings_job_updates_scores_counts_unrated_and_unauthorized(api_env, monkeypatch):
    client = api_env["client"]
    db_session = api_env["factory"]()
    _sync_worker(monkeypatch)
    good = _create_store(client, store_id="good", alias="正常店铺", client_id="cid-good", api_key="secret-good")
    bad = _create_store(client, store_id="bad", alias="失效店铺", client_id="cid-bad", api_key="",
                        auth_status="active", auth_type="cookie")
    _seed_products(db_session, good["id"], 3, "A", store_name="正常店铺")
    _seed_products(db_session, bad["id"], 2, "B", store_name="失效店铺")
    db_session.close()

    def fake_info_list(ids, client_id=None, **kwargs):
        assert client_id == "cid-good", "失效店铺不应发起 Ozon 调用"
        rows = []
        for pid in ids:
            index = int(str(pid).split("-")[-1])
            rows.append(_ozon_info(pid, f"offer-{pid}", 9000 + index))
        return rows

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info_list)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda skus, **kw: [
        {"sku": 9000, "rating": 88.5, "groups": [
            {"key": "media", "name": "media", "weight": 50, "rating": 80, "conditions": []},
        ]},
        # 返回了不在本批的 SKU：必须严格按 SKU 匹配，不能串给其它商品。
        {"sku": 123456, "rating": 99.0},
    ])

    body = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()
    assert body["total"] == 5 and body["processed"] == 5
    assert body["updated"] == 1
    assert body["unrated"] == 2
    assert body["failed"] == 2
    assert body["status"] == "partial"
    assert "失效店铺" in body["error"] and ("Cookie" in body["error"] or "CK" in body["error"])
    errors = body["result"]["storeErrors"]
    assert errors and errors[0]["count"] == 2 and errors[0]["reason"]
    assert "secret-good" not in str(body)

    with api_env["factory"]() as db:
        rows = {row.sku: row for row in db.query(OnlineProduct).all()}
        updated = rows["A-SKU-0"]
        assert updated.content_score == 88.5
        assert updated.content_groups and updated.content_groups["groups"]
        assert updated.last_synced_at
        for sku in ("A-SKU-1", "A-SKU-2"):
            assert rows[sku].content_score is None
            assert rows[sku].last_synced_at is None


def test_ratings_job_supports_store_id_filter(api_env, monkeypatch):
    client = api_env["client"]
    db_session = api_env["factory"]()
    _sync_worker(monkeypatch)
    store_a = _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    store_b = _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")
    _seed_products(db_session, store_a["id"], 2, "A")
    _seed_products(db_session, store_b["id"], 2, "B")
    db_session.close()

    called = []

    def fake_info(ids, client_id=None, **kwargs):
        called.append(client_id)
        rows = []
        for pid in ids:
            prefix, index = str(pid).split("-")[0], int(str(pid).split("-")[-1])
            rows.append(_ozon_info(pid, f"offer-{pid}", 100 + (0 if prefix == "A" else 10) + index))
        return rows

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda skus, **kw: [
        {"sku": sku, "rating": 70.0} for sku in skus
    ])
    body = client.post("/api/online-products/sync-jobs", json={"kind": "ratings", "storeId": store_a["id"]}).json()
    assert called == ["cid-a"]
    assert body["total"] == 2 and body["processed"] == 2
    assert body["updated"] == 2 and body["unrated"] == 0 and body["failed"] == 0
    assert body["status"] == "succeeded"
    with api_env["factory"]() as db:
        rows = {row.sku: row for row in db.query(OnlineProduct).all()}
        assert rows["A-SKU-0"].content_score == 70.0
        assert rows["A-SKU-1"].content_score == 70.0
        assert rows["B-SKU-0"].content_score is None


def test_ratings_job_batch_exception_counts_failed_and_continues(api_env, monkeypatch):
    client = api_env["client"]
    db_session = api_env["factory"]()
    _sync_worker(monkeypatch)
    store = _create_store(client)
    _seed_products(db_session, store["id"], 150, "P")
    db_session.close()
    calls = {"n": 0}

    def flaky_info(ids, **kwargs):
        calls["n"] += 1
        if calls["n"] <= sync_jobs.RATINGS_READ_RETRIES + 1:
            raise OzonAPIError("Ozon API 错误: timeout", 504)
        return [
            _ozon_info(pid, f"offer-{pid}", 8000 + int(str(pid).split("-")[-1]))
            for pid in ids
        ]

    monkeypatch.setattr(ozon_client, "get_product_info_list", flaky_info)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda skus, **kw: [
        {"sku": sku, "rating": 75.0} for sku in skus
    ])
    body = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()
    assert body["status"] == "partial"
    assert body["total"] == 150 and body["processed"] == 150
    assert body["failed"] == 100
    assert body["updated"] == 50
    assert "详情获取失败" in body["error"]
    assert body["result"]["retries"] == sync_jobs.RATINGS_READ_RETRIES
    # 首店失败批次写入检查点，可续跑重试失败项
    checkpoint = body["result"]["ratingsCheckpoint"]
    assert checkpoint["retryIds"]


# ===== 取消 / 启动遗留 interrupted / 旧接口兼容 =====


def test_cancel_job_sets_flag_and_worker_stops_between_batches(api_env, monkeypatch):
    client = api_env["client"]
    db_session = api_env["factory"]()
    _noop_worker(monkeypatch)
    store = _create_store(client)
    _seed_products(db_session, store["id"], 1, "P")
    db_session.close()
    created = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()
    job_id = created["jobId"]
    cancelled = client.post(f"/api/online-products/sync-jobs/{job_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["cancelRequested"] is True

    calls = []
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: calls.append(ids) or [])
    sync_jobs._run_job(job_id, api_env["factory"], "ratings", None)
    after = client.get(f"/api/online-products/sync-jobs/{job_id}").json()
    assert after["status"] == "cancelled"
    assert after["processed"] == 0
    assert calls == []
    assert "取消" in after["error"]
    assert client.post(f"/api/online-products/sync-jobs/{job_id}/cancel").status_code == 409


def test_mark_interrupted_marks_leftover_active_jobs_without_restart(api_env):
    client = api_env["client"]
    factory = api_env["factory"]
    with factory() as db:
        db.add_all([
            OnlineSyncJob(id="stale-queued", kind="products", status="queued"),
            OnlineSyncJob(id="stale-running", kind="ratings", status="running", total=10, processed=4),
            OnlineSyncJob(id="done", kind="products", status="succeeded", total=1, processed=1),
        ])
        db.commit()
    count = sync_jobs.mark_interrupted(factory)
    assert count == 2
    assert sync_jobs.mark_interrupted(factory) == 0
    queued = client.get("/api/online-products/sync-jobs/stale-queued").json()
    running = client.get("/api/online-products/sync-jobs/stale-running").json()
    assert queued["status"] == "interrupted" and running["status"] == "interrupted"
    assert "中断" in queued["error"] and queued["finishedAt"]
    assert running["processed"] == 4
    assert client.get("/api/online-products/sync-jobs/done").json()["status"] == "succeeded"


def test_legacy_sync_endpoints_keep_response_contract(api_env, monkeypatch):
    client = api_env["client"]
    store = _create_store(client)
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": "1001"}])
    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [_ozon_info("1001", "offer-1", 5678)])
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda skus, **kw: [
        {"sku": sku, "rating": 66.0} for sku in skus
    ])
    monkeypatch.setattr(ozon_client, "get_product_stocks", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "list_warehouses", lambda **kw: {"warehouses": []})

    synced = client.post("/api/online-products/sync", json={"storeId": str(store["id"])}).json()
    assert synced["total"] == 1 and synced["inserted"] == 1 and synced["failed"] == 0
    assert synced["storeId"] == str(store["id"]) and synced["storeName"] == "测试店铺"
    assert synced["orphanDeleted"] == 0

    ratings = client.post("/api/online-products/sync-content-scores").json()
    assert ratings == {"total": 1, "updated": 1, "unrated": 0, "failed": 0}

# ===== ratings：全量分页、SKU 过滤/严格匹配、重试、续跑、勾选、多店隔离 =====


def test_ratings_job_processes_over_1000_products_without_truncation_and_splits_batches(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store_a = _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    store_b = _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")
    rows_a = _seed_products(db, store_a["id"], 650, "A", store_name="店铺A")
    rows_b = _seed_products(db, store_b["id"], 550, "B", store_name="店铺B")
    expected_a = [row for row in rows_a if int(str(row.ozon_product_id).split("-")[-1]) % 60 != 0]
    expected_b = [row for row in rows_b if int(str(row.ozon_product_id).split("-")[-1]) % 60 != 0]
    db.close()

    info_batch_sizes: dict[str, list[int]] = {}
    rating_batches: list[tuple[str, int]] = []
    seen_skus: list[int] = []

    def fake_info(ids, client_id=None, **kwargs):
        info_batch_sizes.setdefault(client_id, []).append(len(ids))
        assert len(ids) <= 100
        rows = []
        for pid in ids:
            prefix = str(pid).split("-")[0]
            assert (prefix == "A" and client_id == "cid-a") or (prefix == "B" and client_id == "cid-b")
            index = int(str(pid).split("-")[-1])
            sku = 0 if index % 60 == 0 else (100000 if prefix == "A" else 200000) + index
            rows.append(_ozon_info(pid, f"offer-{pid}", sku))
        return rows

    def fake_ratings(skus, client_id=None, **kwargs):
        assert len(skus) <= 100
        assert all(int(sku) > 0 for sku in skus)
        rating_batches.append((client_id, len(skus)))
        seen_skus.extend(int(sku) for sku in skus)
        rows = []
        for sku in skus:
            rows.append({"sku": sku, "rating": 80.0, "groups": [
                {"key": "media", "name": "media", "weight": 100, "rating": 80, "conditions": []},
            ]})
            rows.append({"sku": 999999999, "rating": 10.0})  # 本批外 SKU 必须忽略
        return rows

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", fake_ratings)
    body = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()

    assert body["total"] == 1200 and body["processed"] == 1200
    assert body["updated"] == len(expected_a) + len(expected_b) == 1179
    assert body["unrated"] == 21 and body["failed"] == 0
    assert body["status"] == "succeeded"
    assert sum(info_batch_sizes["cid-a"]) == 650 and sum(info_batch_sizes["cid-b"]) == 550
    assert all(size <= 100 for sizes in info_batch_sizes.values() for size in sizes)
    assert sum(size for _cid, size in rating_batches) == 1179
    assert all(1 <= size <= 100 for _cid, size in rating_batches)
    assert len(seen_skus) == len(set(seen_skus))
    assert body["result"]["unratedBreakdown"] == {"noSku": 21, "notReturned": 0}
    assert body["result"]["ratingsCheckpoint"]["completedStores"]
    with api_env["factory"]() as check:
        assert check.query(OnlineProduct).filter(OnlineProduct.content_score.is_not(None)).count() == 1179
        assert check.query(OnlineProduct).filter(OnlineProduct.content_score.is_(None)).count() == 21


def test_ratings_job_distinguishes_no_sku_unreturned_and_missing_info_and_handles_list_sku(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store = _create_store(client, store_id="s", alias="店铺S", client_id="cid-s", api_key="key-s")
    _seed_products(db, store["id"], 5, "S", store_name="店铺S")
    db.close()
    sent_skus: list[int] = []

    def fake_info(ids, **kwargs):
        rows = []
        for pid in ids:
            index = int(str(pid).split("-")[-1])
            if index == 0:
                sku = 0
            elif index == 1:
                sku = [123456, 456789]  # 列表 SKU：首项无评分，次项有评分
            elif index == 2:
                sku = 777777
            elif index == 4:
                sku = -5
            else:
                continue  # index 3：Ozon 详情未返回
            rows.append(_ozon_info(pid, f"offer-{pid}", sku))
        return rows

    def fake_ratings(skus, **kwargs):
        sent_skus.extend(int(s) for s in skus)
        out = [{"sku": 123456, "rating": None}]
        if 456789 in [int(s) for s in skus]:
            out.append({"sku": 456789, "rating": 77.5, "groups": []})
        out.append({"sku": 999999, "rating": 88.0})  # 不在批次内，不能串给任何商品
        return out

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", fake_ratings)
    body = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()

    assert body["total"] == 5 and body["processed"] == 5
    assert body["updated"] == 1
    assert body["unrated"] == 3 and body["failed"] == 1
    assert body["status"] == "partial"
    assert body["result"]["unratedBreakdown"] == {"noSku": 2, "notReturned": 1}
    assert "详情未返回" in body["error"]
    assert all(sku > 0 for sku in sent_skus)
    assert 0 not in sent_skus and -5 not in sent_skus
    with api_env["factory"]() as check:
        rows = {row.sku: row for row in check.query(OnlineProduct).all()}
        assert rows["S-SKU-1"].content_score == 77.5
        assert rows["S-SKU-1"].content_groups["rating"] == 77.5
        for sku in ("S-SKU-0", "S-SKU-2", "S-SKU-3", "S-SKU-4"):
            assert rows[sku].content_score is None


def test_ratings_job_retries_transient_429_5xx_timeout_with_backoff_and_continues(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store_a = _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    store_b = _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")
    _seed_products(db, store_a["id"], 150, "A", store_name="店铺A")
    _seed_products(db, store_b["id"], 50, "B", store_name="店铺B")
    db.close()
    delays: list[float] = []
    monkeypatch.setattr(sync_jobs, "_sleep", lambda seconds: delays.append(seconds))
    state = {"info_calls_a": 0, "rating_calls_b": 0}

    def fake_info(ids, client_id=None, **kwargs):
        if client_id == "cid-a":
            state["info_calls_a"] += 1
            if state["info_calls_a"] == 1:
                raise OzonAPIError("rate limit", 429)
            if state["info_calls_a"] == 2:
                raise OzonAPIError("bad gateway", 502)
        rows = []
        for pid in ids:
            prefix = str(pid).split("-")[0]
            index = int(str(pid).split("-")[-1])
            base = 100000 if prefix == "A" else 200000
            rows.append(_ozon_info(pid, f"offer-{pid}", base + index))
        return rows

    def fake_ratings(skus, client_id=None, **kwargs):
        if client_id == "cid-b":
            state["rating_calls_b"] += 1
            if state["rating_calls_b"] == 1:
                raise TimeoutError("read timeout")
        return [{"sku": sku, "rating": 85.0} for sku in skus]

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", fake_ratings)
    body = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()

    assert body["status"] == "succeeded"
    assert body["total"] == 200 and body["processed"] == 200
    assert body["updated"] == 200 and body["unrated"] == 0 and body["failed"] == 0
    assert body["result"]["retries"] == 3
    assert delays == [1.0, 2.0, 1.0]
    assert state["info_calls_a"] == 4 and state["rating_calls_b"] == 2


def test_ratings_job_all_failed_after_bounded_retries_reports_failed(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store = _create_store(client)
    _seed_products(db, store["id"], 50, "P")
    db.close()
    calls = {"n": 0}

    def always_down(ids, **kwargs):
        calls["n"] += 1
        raise OzonAPIError("service unavailable", 503)

    monkeypatch.setattr(ozon_client, "get_product_info_list", always_down)
    body = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()
    assert body["status"] == "failed"
    assert body["total"] == 50 and body["processed"] == 50
    assert body["failed"] == 50 and body["updated"] == 0
    assert body["result"]["retries"] == sync_jobs.RATINGS_READ_RETRIES
    assert calls["n"] == sync_jobs.RATINGS_READ_RETRIES + 1
    assert "详情获取失败" in body["error"]


def test_ratings_job_resume_retries_only_failed_checkpoint_items(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store = _create_store(client)
    _seed_products(db, store["id"], 250, "P")
    db.close()
    state = {"fail_first_batch": True, "resume_info_ids": []}

    def fake_info(ids, **kwargs):
        indices = [int(str(pid).split("-")[-1]) for pid in ids]
        if state["fail_first_batch"] and min(indices) < 100:
            raise OzonAPIError("timeout", 504)
        if not state["fail_first_batch"]:
            state["resume_info_ids"].extend(str(pid) for pid in ids)
        return [
            _ozon_info(pid, f"offer-{pid}", 8000 + int(str(pid).split("-")[-1]))
            for pid in ids
        ]

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda skus, **kw: [
        {"sku": sku, "rating": 75.0} for sku in skus
    ])
    first = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()
    assert first["status"] == "partial"
    assert first["total"] == 250 and first["processed"] == 250
    assert first["updated"] == 150 and first["failed"] == 100
    checkpoint = first["result"]["ratingsCheckpoint"]
    assert checkpoint["retryIds"]
    failed_local_ids = checkpoint["retryIds"][str(store["id"])]
    assert len(failed_local_ids) == 100
    with api_env["factory"]() as check:
        assert check.query(OnlineProduct).filter(OnlineProduct.content_score.is_not(None)).count() == 150

    state["fail_first_batch"] = False
    response = client.post(f"/api/online-products/sync-jobs/{first['jobId']}/resume")
    assert response.status_code == 202, response.text
    resumed = response.json()
    assert resumed["jobId"] != first["jobId"]
    assert resumed["status"] == "succeeded"
    assert resumed["total"] == 100 and resumed["processed"] == 100
    assert resumed["updated"] == 100 and resumed["failed"] == 0
    assert resumed["result"]["resumedFromJobId"] == first["jobId"]
    assert len(state["resume_info_ids"]) == 100
    with api_env["factory"]() as check:
        assert check.query(OnlineProduct).filter(OnlineProduct.content_score.is_not(None)).count() == 250
        failed_local_ids_from_db = {
            row.id for row in check.query(OnlineProduct).filter(
                OnlineProduct.ozon_product_id.in_(
                    [f"P-PID-{index}" for index in range(100)]
                )
            )
        }
        assert set(failed_local_ids) == failed_local_ids_from_db
    # 已成功任务不能重复续跑
    assert client.post(f"/api/online-products/sync-jobs/{resumed['jobId']}/resume").status_code == 409


def test_ratings_job_selected_ids_only_and_products_resume_rejected(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store = _create_store(client)
    rows = _seed_products(db, store["id"], 5, "P")
    ids = [row.id for row in rows]
    db.close()
    sent_pids: list[str] = []

    def fake_info(ids_, **kwargs):
        sent_pids.extend(str(pid) for pid in ids_)
        return [
            _ozon_info(pid, f"offer-{pid}", 9000 + int(str(pid).split("-")[-1]))
            for pid in ids_
        ]

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda skus, **kw: [
        {"sku": sku, "rating": 66.0} for sku in skus
    ])
    body = client.post(
        "/api/online-products/sync-jobs",
        json={"kind": "ratings", "ids": [ids[0], ids[2], 999999]},
    ).json()
    assert body["total"] == 2 and body["updated"] == 2 and body["status"] == "succeeded"
    assert set(sent_pids) == {"P-PID-0", "P-PID-2"}
    with api_env["factory"]() as check:
        rows_by_sku = {row.sku: row for row in check.query(OnlineProduct).all()}
        assert rows_by_sku["P-SKU-0"].content_score == 66.0
        assert rows_by_sku["P-SKU-2"].content_score == 66.0
        for index in (1, 3, 4):
            assert rows_by_sku[f"P-SKU-{index}"].content_score is None

    # 手动构造一个 products 任务用于验证语义拒绝（不改 products 逻辑）
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [])
    prod = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert prod["status"] in ("succeeded", "partial", "failed")
    assert client.post(f"/api/online-products/sync-jobs/{prod['jobId']}/resume").status_code in (400, 409)
    assert client.post("/api/online-products/sync-jobs/missing/resume").status_code == 404


def test_ratings_job_isolates_same_product_id_across_stores(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store_a = _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    store_b = _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")
    db.add_all([
        OnlineProduct(sku="OFF-A", title="A", status="onsale", store="店铺A", store_id=store_a["id"],
                      ozon_product_id="999", ozon_offer_id="OFF-A"),
        OnlineProduct(sku="OFF-B", title="B", status="onsale", store="店铺B", store_id=store_b["id"],
                      ozon_product_id="999", ozon_offer_id="OFF-B"),
    ])
    db.commit()
    db.close()

    def fake_info(ids, client_id=None, **kwargs):
        sku = 111 if client_id == "cid-a" else 222
        return [_ozon_info(pid, f"offer-{client_id}", sku) for pid in ids]

    def fake_ratings(skus, client_id=None, **kwargs):
        assert skus == [111] if client_id == "cid-a" else skus == [222]
        return [{"sku": sku, "rating": 90.0 if client_id == "cid-a" else 60.0} for sku in skus]

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", fake_ratings)
    body = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()
    assert body["status"] == "succeeded" and body["updated"] == 2
    with api_env["factory"]() as check:
        by_sku = {row.sku: row for row in check.query(OnlineProduct).all()}
        assert by_sku["OFF-A"].content_score == 90.0
        assert by_sku["OFF-B"].content_score == 60.0


def test_ratings_job_single_item_write_failure_does_not_poison_batch_and_can_resume(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store = _create_store(client)
    _seed_products(db, store["id"], 3, "P")
    db.close()
    real_apply = sync_jobs._apply_rating_to_product
    state = {"failed_once": False}

    def flaky_apply(session, product, payload):
        if product.get("ozonProductId") == "P-PID-1" and not state["failed_once"]:
            state["failed_once"] = True
            raise RuntimeError("模拟单条写入异常")
        return real_apply(session, product, payload)

    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [
        _ozon_info(pid, f"offer-{pid}", 8000 + int(str(pid).split("-")[-1])) for pid in ids
    ])
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda skus, **kw: [
        {"sku": sku, "rating": 71.0} for sku in skus
    ])
    monkeypatch.setattr(sync_jobs, "_apply_rating_to_product", flaky_apply)
    body = client.post("/api/online-products/sync-jobs", json={"kind": "ratings"}).json()
    assert body["status"] == "partial"
    assert body["total"] == 3 and body["processed"] == 3
    assert body["updated"] == 2 and body["failed"] == 1
    assert "评级写入失败" in body["error"]
    checkpoint = body["result"]["ratingsCheckpoint"]
    assert len(checkpoint["retryIds"][str(store["id"])]) == 1
    with api_env["factory"]() as check:
        rows = {row.sku: row for row in check.query(OnlineProduct).all()}
        assert rows["P-SKU-0"].content_score == 71.0
        assert rows["P-SKU-1"].content_score is None
        assert rows["P-SKU-2"].content_score == 71.0
