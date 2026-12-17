"""在线商品同步：选中同步、全量完整/去重、失败隔离、跨店保护与批内并发。"""
from __future__ import annotations

import pytest

from erp.modules.online_products import category_label, sync_jobs
from erp.modules.online_products.models import OnlineProduct, OnlineSyncJob
from erp.shared import ozon_client
from erp.shared.ozon_client import OzonAPIError


@pytest.fixture(autouse=True)
def _avoid_category_tree_network(monkeypatch):
    monkeypatch.setattr(
        category_label,
        "resolve_or_number",
        lambda session, description_category_id, type_id=None: (
            f"Ozon类目#{description_category_id}" if description_category_id not in (None, "") else ""
        ),
    )


def _create_store(client, *, store_id="store-1", alias="测试店铺", client_id="cid-1",
                  api_key="key-1", auth_status="active", auth_type="api"):
    response = client.post(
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


def _seed_row(db_session, *, store_id, store_name, ozon_pid, title="旧标题", offer=None, sku=None):
    row = OnlineProduct(
        sku=sku or f"SKU-{ozon_pid}",
        title=title,
        status="onsale",
        store=store_name,
        store_id=store_id,
        ozon_product_id=ozon_pid,
        ozon_offer_id=offer or f"offer-{ozon_pid}",
        product_id=ozon_pid,
    )
    db_session.add(row)
    db_session.commit()
    return row.id


def _sync_worker(monkeypatch):
    monkeypatch.setattr(
        sync_jobs,
        "_start_worker",
        lambda job_id, factory, kind, store_id: sync_jobs._run_job(job_id, factory, kind, store_id),
    )


def _stub_common(monkeypatch, *, info_factory=None, prices=None, stocks=None, ratings=None):
    monkeypatch.setattr(ozon_client, "get_product_info_list", info_factory or (
        lambda ids, **kw: [_ozon_info(pid, f"offer-{pid}", 8000 + index)
                           for index, pid in enumerate(ids)]
    ))
    monkeypatch.setattr(ozon_client, "get_product_prices", prices or (lambda **kw: []))
    monkeypatch.setattr(ozon_client, "get_product_stocks", stocks or (lambda **kw: []))
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", ratings or (lambda skus, **kw: []))
    monkeypatch.setattr(ozon_client, "list_warehouses", lambda **kw: {"warehouses": []})


# ===== 选中同步：只动所选、不清理孤儿、跨店分组 =====


def test_products_selected_sync_only_selected_rows_and_no_full_list_or_cleanup(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store_a = _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    store_b = _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")
    a_sel = _seed_row(db, store_id=store_a["id"], store_name="店铺A", ozon_pid="A-SEL", title="A旧选中")
    a_other = _seed_row(db, store_id=store_a["id"], store_name="店铺A", ozon_pid="A-OTHER", title="A未选")
    _seed_row(db, store_id=store_a["id"], store_name="店铺A", ozon_pid="A-ORPHAN", title="A孤儿")
    b_sel = _seed_row(db, store_id=store_b["id"], store_name="店铺B", ozon_pid="B-SEL", title="B旧选中")
    db.close()

    def fail_list(**kwargs):
        raise AssertionError("选中同步不应调用全量 list_all_products")

    monkeypatch.setattr(ozon_client, "list_all_products", fail_list)
    info_calls: list[tuple[str, list[str]]] = []

    def fake_info(ids, client_id=None, **kwargs):
        info_calls.append((str(client_id), [str(pid) for pid in ids]))
        titles = {"A-SEL": "A新选中", "B-SEL": "B新选中"}
        return [_ozon_info(pid, f"offer-{pid}", 9000 + index, name=titles.get(str(pid), "不该同步"))
                for index, pid in enumerate(ids)]

    _stub_common(monkeypatch, info_factory=fake_info)

    response = client.post("/api/online-products/sync-jobs", json={
        "kind": "products", "ids": [a_sel, b_sel],
    })
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "succeeded"
    assert body["total"] == 2 and body["processed"] == 2
    assert body["inserted"] == 0 and body["updated"] == 2 and body["failed"] == 0
    assert body["orphanDeleted"] == 0
    assert body["result"]["request"]["ids"] == [a_sel, b_sel]
    assert [store["storeId"] for store in body["result"]["stores"]] == [store_a["id"], store_b["id"]]
    # 每店只回读选中的 Ozon product_id
    assert info_calls == [("cid-a", ["A-SEL"]), ("cid-b", ["B-SEL"])]

    with api_env["factory"]() as check:
        rows = {row.ozon_product_id: row for row in check.query(OnlineProduct).all()}
        assert len(rows) == 4
        assert rows["A-SEL"].title == "A新选中" and rows["A-SEL"].store_id == store_a["id"]
        assert rows["B-SEL"].title == "B新选中" and rows["B-SEL"].store_id == store_b["id"]
        assert rows["A-OTHER"].title == "A未选"
        assert rows["A-ORPHAN"].title == "A孤儿"


def test_products_selected_sync_with_store_id_rejects_cross_store_and_validates_ids(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store_a = _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    store_b = _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")
    a_sel = _seed_row(db, store_id=store_a["id"], store_name="店铺A", ozon_pid="A-1")
    _seed_row(db, store_id=store_a["id"], store_name="店铺A", ozon_pid="A-2")
    b_sel = _seed_row(db, store_id=store_b["id"], store_name="店铺B", ozon_pid="B-1")
    no_store = _seed_row(db, store_id=None, store_name="", ozon_pid="X-1")
    db.close()

    empty = client.post("/api/online-products/sync-jobs", json={"kind": "products", "ids": []})
    assert empty.status_code == 422
    assert "勾选" in empty.json()["detail"] or "ids" in empty.json()["detail"]

    missing = client.post("/api/online-products/sync-jobs", json={"kind": "products", "ids": [999999]})
    assert missing.status_code == 422 and "不存在" in missing.json()["detail"]

    negative = client.post("/api/online-products/sync-jobs", json={"kind": "products", "ids": [-1]})
    assert negative.status_code == 422 and "无效" in negative.json()["detail"]

    cross = client.post("/api/online-products/sync-jobs", json={
        "kind": "products", "storeId": store_a["id"], "ids": [b_sel],
    })
    assert cross.status_code == 422 and "不属于指定店铺" in cross.json()["detail"]

    unbound = client.post("/api/online-products/sync-jobs", json={
        "kind": "products", "ids": [no_store],
    })
    assert unbound.status_code == 422 and "未关联店铺" in unbound.json()["detail"]

    with api_env["factory"]() as check:
        assert check.query(OnlineSyncJob).count() == 0

    called: list[str] = []
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: (_ for _ in ()).throw(AssertionError("不应全量")))
    seen_ids: list[list[str]] = []

    def fake_info(ids, client_id=None, **kwargs):
        seen_ids.append([str(pid) for pid in ids])
        return [_ozon_info(pid, f"offer-{pid}", 7100 + index, name="同店选中更新")
                for index, pid in enumerate(ids)]

    _stub_common(monkeypatch, info_factory=fake_info)
    ok = client.post("/api/online-products/sync-jobs", json={
        "kind": "products", "storeId": store_a["id"], "ids": [a_sel],
    })
    assert ok.status_code == 202 and ok.json()["status"] == "succeeded"
    assert seen_ids == [["A-1"]]
    with api_env["factory"]() as check:
        rows = {row.ozon_product_id: row for row in check.query(OnlineProduct).all()}
        assert rows["A-1"].title == "同店选中更新"
        assert rows["A-2"].title == "旧标题"
    assert called == []


def test_products_selected_sync_partial_when_one_selected_store_unauthorized(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    good = _create_store(client, store_id="good", alias="正常店铺", client_id="cid-good", api_key="secret-good")
    bad = _create_store(client, store_id="bad", alias="待授权店铺", client_id="cid-bad", api_key="",
                        auth_status="active", auth_type="cookie")
    good_id = _seed_row(db, store_id=good["id"], store_name="正常店铺", ozon_pid="G-1")
    bad_id = _seed_row(db, store_id=bad["id"], store_name="待授权店铺", ozon_pid="B-1")
    db.close()

    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: (_ for _ in ()).throw(AssertionError("不应全量")))
    calls: list[str] = []

    def fake_info(ids, client_id=None, **kwargs):
        calls.append(str(client_id))
        return [_ozon_info(pid, f"offer-{pid}", 6100, name="正常更新") for pid in ids]

    _stub_common(monkeypatch, info_factory=fake_info)
    body = client.post("/api/online-products/sync-jobs", json={
        "kind": "products", "ids": [good_id, bad_id],
    }).json()
    assert calls == ["cid-good"]
    assert body["status"] == "partial"
    assert body["total"] == 2 and body["processed"] == 2
    assert body["updated"] == 1 and body["failed"] == 1
    assert body["orphanDeleted"] == 0
    skipped = body["result"]["skippedStores"]
    assert skipped and skipped[0]["alias"] == "待授权店铺" and skipped[0]["reason"]
    assert "secret-good" not in str(body)
    with api_env["factory"]() as check:
        rows = {row.ozon_product_id: row for row in check.query(OnlineProduct).all()}
        assert rows["G-1"].title == "正常更新"
        assert rows["B-1"].title == "旧标题"


# ===== 全量：多店遍历、翻页、去重、插入计数与孤儿清理保护 =====


def test_products_job_full_multi_store_paginates_all_pages_and_counts_each_store(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")

    page_limits: list[int] = []

    def fake_list_products(status_filter=None, last_id="", limit=100, client_id=None, api_key=None, visibility=None):
        page_limits.append(limit)
        pages = {
            "cid-a": {
                "": {"items": [{"product_id": "101"}, {"product_id": "102"}], "last_id": "cursor-1"},
                "cursor-1": {"items": [{"product_id": "103"}], "last_id": ""},
            },
            "cid-b": {
                "": {"items": [{"product_id": "201"}], "last_id": "cursor-2"},
                "cursor-2": {"items": [{"product_id": "202"}], "last_id": ""},
            },
        }
        return {"result": pages[str(client_id)][last_id]}

    monkeypatch.setattr(ozon_client, "list_products", fake_list_products)
    _stub_common(monkeypatch, info_factory=lambda ids, client_id=None, **kw: [
        _ozon_info(pid, f"offer-{pid}", 5000 + int(str(pid)), name=f"商品{pid}") for pid in ids
    ])

    body = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert body["status"] == "succeeded"
    assert body["total"] == 5 and body["processed"] == 5
    assert body["inserted"] == 5 and body["updated"] == 0 and body["failed"] == 0
    assert page_limits == [1000, 1000, 1000, 1000]  # 每店 2 页，默认单页上限 1000
    store_totals = {row["store"]: row["total"] for row in body["result"]["stores"]}
    assert store_totals == {"店铺A": 3, "店铺B": 2}
    with api_env["factory"]() as check:
        rows = list(check.query(OnlineProduct).all())
        assert len(rows) == 5
        assert len({row.ozon_product_id for row in rows}) == 5
        assert {row.store for row in rows} == {"店铺A", "店铺B"}


def test_products_job_dedupes_product_ids_and_insert_with_price_detail_counts_once(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    store = _create_store(client)
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [
        {"product_id": "3001"}, {"product_id": "3001"}, {"product_id": "3002"},
    ])
    price_payload = {
        "offer_id": "offer-3001",
        "price": {"price": "100", "old_price": "120"},
        "commissions": {"sales_percent_fbo": 10},
        "price_indexes": {},
    }
    _stub_common(
        monkeypatch,
        info_factory=lambda ids, **kw: [
            _ozon_info(pid, f"offer-{pid}", 4000 + int(pid)) for pid in ids
        ],
        prices=lambda **kw: [price_payload],
    )

    first = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert first["status"] == "succeeded"
    assert first["total"] == 2 and first["processed"] == 2
    assert first["inserted"] == 2 and first["updated"] == 0 and first["failed"] == 0
    listed = client.get("/api/online-products").json()
    assert listed["total"] == 2
    row = next(item for item in listed["list"] if item["ozonProductId"] == "3001")
    assert row["storeId"] == store["id"]
    assert row["priceDetail"] and row["priceDetail"]["salePrice"] == 100.0

    second = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert second["inserted"] == 0 and second["updated"] == 2 and second["failed"] == 0
    assert client.get("/api/online-products").json()["total"] == 2


def test_products_job_partial_failure_skips_orphan_cleanup_then_success_cleans(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store = _create_store(client)
    orphan_id = _seed_row(db, store_id=store["id"], store_name="测试店铺", ozon_pid="OLD-ORPHAN", title="待清理孤儿")
    db.close()

    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": "4001"}])
    _stub_common(monkeypatch)
    monkeypatch.setattr(
        ozon_client,
        "get_product_info_list",
        lambda ids, **kw: (_ for _ in ()).throw(OzonAPIError("Ozon API 错误: boom", 502)),
    )
    failed = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert failed["status"] == "failed" and failed["failed"] == 1
    assert failed["orphanDeleted"] == 0
    with api_env["factory"]() as check:
        assert check.get(OnlineProduct, orphan_id) is not None

    monkeypatch.setattr(ozon_client, "get_product_info_list", lambda ids, **kw: [
        _ozon_info(pid, f"offer-{pid}", 4200) for pid in ids
    ])
    success = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert success["status"] == "succeeded"
    assert success["orphanDeleted"] == 1
    with api_env["factory"]() as check:
        assert check.get(OnlineProduct, orphan_id) is None
        assert check.query(OnlineProduct).count() == 1


def test_products_job_skips_invalid_skus_and_does_not_mark_false_partial(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    _create_store(client)
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": "5001"}])
    rating_calls: list[list] = []

    def fake_ratings(skus, **kwargs):
        rating_calls.append(list(skus))
        return []

    _stub_common(
        monkeypatch,
        info_factory=lambda ids, **kw: [_ozon_info("5001", "offer-1", 0)],
        ratings=fake_ratings,
    )
    body = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert body["status"] == "succeeded"
    assert body["inserted"] == 1 and body["failed"] == 0
    assert body["result"]["subErrors"]["ratings"] == 0
    assert rating_calls == []


def test_get_product_content_ratings_filters_non_positive_and_duplicate_skus(monkeypatch):
    captured: list[dict] = []

    def fake_call(endpoint, body, client_id=None, api_key=None, **kwargs):
        captured.append({"endpoint": endpoint, "body": body})
        return {"result": [{"sku": 123, "rating": 80}]}

    monkeypatch.setattr(ozon_client, "_call_ozon_api", fake_call)
    rows = ozon_client.get_product_content_ratings([0, "0", -5, 123, "123", 456], client_id="c", api_key="k")
    assert rows and rows[0]["rating"] == 80
    assert captured[-1]["endpoint"] == "/v1/product/rating-by-sku"
    assert captured[-1]["body"]["skus"] == [123, 456]

    captured.clear()
    assert ozon_client.get_product_content_ratings([0, "-1", None], client_id="c", api_key="k") == []
    assert captured == []


def test_products_job_store_scoped_upsert_does_not_overwrite_other_store_row(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store_a = _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    store_b = _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")
    a_row = _seed_row(db, store_id=store_a["id"], store_name="店铺A", ozon_pid="shared-pid", title="A旧标题")
    db.close()

    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": "shared-pid"}])

    def fake_info(ids, client_id=None, **kwargs):
        assert client_id == "cid-b"
        return [_ozon_info("shared-pid", "offer-shared", 3333, name="B新标题")]

    _stub_common(monkeypatch, info_factory=fake_info)
    body = client.post("/api/online-products/sync-jobs", json={
        "kind": "products", "storeId": store_b["id"],
    }).json()
    assert body["status"] == "succeeded"
    assert body["inserted"] == 1 and body["updated"] == 0
    with api_env["factory"]() as check:
        a = check.get(OnlineProduct, a_row)
        assert a.title == "A旧标题" and a.store_id == store_a["id"]
        b_rows = list(check.query(OnlineProduct).filter_by(store_id=store_b["id"]).all())
        assert len(b_rows) == 1
        assert b_rows[0].title == "B新标题" and b_rows[0].ozon_product_id == "shared-pid"


# ===== 批内并发子请求与仓库缓存 =====


def test_products_job_calls_sub_requests_once_per_batch_and_caches_warehouses(api_env, monkeypatch):
    client = api_env["client"]
    _sync_worker(monkeypatch)
    _create_store(client)
    product_ids = [str(6000 + index) for index in range(250)]
    counters = {"info": 0, "prices": 0, "stocks": 0, "ratings": 0, "warehouses": 0}

    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": pid} for pid in product_ids])

    def fake_info(ids, **kwargs):
        counters["info"] += 1
        return [_ozon_info(pid, f"offer-{pid}", 6000 + int(pid) - 6000) for pid in ids]

    def fake_prices(**kwargs):
        counters["prices"] += 1
        return []

    def fake_stocks(**kwargs):
        counters["stocks"] += 1
        return [{"product_id": kwargs["product_ids"][0], "offer_id": "x", "stocks": [
            {"type": "fbs", "present": 5, "warehouse_ids": ["w1"]},
        ]}]

    def fake_ratings(skus, **kwargs):
        counters["ratings"] += 1
        return []

    def fake_warehouses(**kwargs):
        counters["warehouses"] += 1
        return {"warehouses": [{"warehouse_id": "w1", "name": "主仓", "warehouse_type": "fbs"}]}

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    monkeypatch.setattr(ozon_client, "get_product_prices", fake_prices)
    monkeypatch.setattr(ozon_client, "get_product_stocks", fake_stocks)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", fake_ratings)
    monkeypatch.setattr(ozon_client, "list_warehouses", fake_warehouses)

    body = client.post("/api/online-products/sync-jobs", json={"kind": "products"}).json()
    assert body["status"] == "succeeded"
    assert body["total"] == 250 and body["inserted"] == 250
    assert counters == {"info": 3, "prices": 3, "stocks": 3, "ratings": 3, "warehouses": 1}


# ===== ratings 选中同步 + 旧接口兼容 =====


def test_ratings_selected_ids_only_update_selected_and_reject_cross_store(api_env, monkeypatch):
    client = api_env["client"]
    db = api_env["factory"]()
    _sync_worker(monkeypatch)
    store_a = _create_store(client, store_id="a", alias="店铺A", client_id="cid-a", api_key="key-a")
    store_b = _create_store(client, store_id="b", alias="店铺B", client_id="cid-b", api_key="key-b")
    a1 = _seed_row(db, store_id=store_a["id"], store_name="店铺A", ozon_pid="RA-1", offer="offer-RA-1", sku="SKU-RA-1")
    _seed_row(db, store_id=store_a["id"], store_name="店铺A", ozon_pid="RA-2", offer="offer-RA-2", sku="SKU-RA-2")
    _seed_row(db, store_id=store_b["id"], store_name="店铺B", ozon_pid="RB-1", offer="offer-RB-1", sku="SKU-RB-1")
    db.close()

    cross = client.post("/api/online-products/sync-jobs", json={
        "kind": "ratings", "storeId": store_b["id"], "ids": [a1],
    })
    assert cross.status_code == 422 and "不属于指定店铺" in cross.json()["detail"]

    def fake_info(ids, client_id=None, **kwargs):
        assert client_id == "cid-a"
        return [_ozon_info(pid, f"offer-{pid}", 1234) for pid in ids]

    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda skus, **kw: [
        {"sku": sku, "rating": 77.0} for sku in skus
    ])
    body = client.post("/api/online-products/sync-jobs", json={
        "kind": "ratings", "ids": [a1],
    }).json()
    assert body["status"] == "succeeded"
    assert body["total"] == 1 and body["processed"] == 1 and body["updated"] == 1
    assert body["result"]["request"]["ids"] == [a1]
    with api_env["factory"]() as check:
        rows = {row.ozon_product_id: row for row in check.query(OnlineProduct).all()}
        assert rows["RA-1"].content_score == 77.0
        assert rows["RA-2"].content_score is None
        assert rows["RB-1"].content_score is None


def test_legacy_single_store_sync_checks_credentials_consistently(api_env, monkeypatch):
    client = api_env["client"]
    bad = _create_store(client, store_id="bad", alias="未授权店铺", client_id="cid-bad", api_key="",
                        auth_status="active", auth_type="cookie")
    called: list[int] = []
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: called.append(1) or [])
    response = client.post("/api/online-products/sync", json={"storeId": str(bad["id"])})
    assert response.status_code == 401
    assert "Cookie" in response.json()["detail"] or "CK" in response.json()["detail"]
    assert called == []
