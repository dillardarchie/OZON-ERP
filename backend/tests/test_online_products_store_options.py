"""在线商品店铺联动：store-options 聚合、凭证判定、storeId/unbound 筛选、逐店同步。"""
from __future__ import annotations

from erp.modules.online_products import service
from erp.modules.online_products.models import OnlineProduct
from erp.modules.store import service as store_service
from erp.modules.store.models import OzonSellerShop, Store
from erp.shared import ozon_client
from erp.shared.ozon_client import OzonAPIError


def _make_store(api_client, *, store_id: str, alias: str, client_id: str, api_key: str = "key",
                auth_status: str = "active", auth_type: str = "api"):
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


def _seed_products(db_session, store_id: int | None, count: int, prefix: str, store_name: str | None = None) -> None:
    db_session.add_all([
        OnlineProduct(
            sku=f"{prefix}-{i}",
            title=f"商品 {prefix}-{i}",
            status="onsale",
            store=prefix if store_name is None else store_name,
            store_id=store_id,
            ozon_product_id=f"{prefix}-pid-{i}",
            ozon_offer_id=f"{prefix}-offer-{i}",
            last_synced_at="2026-12-17 10:00:00",
        )
        for i in range(count)
    ])
    db_session.commit()


def test_store_options_six_stores_counts_and_no_store_cache(api_client, db_session):
    names = ["AI-18", "AI-13", "AI-14", "AI-15", "AI-16", "AI-17"]
    ozon_ids = ["5894564", "5894373", "5894426", "5894492", "5894509", "5894537"]
    created = [
        _make_store(api_client, store_id=ozon_ids[i], alias=names[i], client_id=ozon_ids[i], api_key=f"secret-{i}")
        for i in range(6)
    ]
    first = created[0]
    _seed_products(db_session, first["id"], 688, "AI18", store_name="AI-18")

    response = api_client.get("/api/online-products/store-options")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    body = response.json()
    assert body["totalStores"] == 6
    assert body["syncableStores"] == 6
    assert body["unboundProductCount"] == 0
    assert [row["alias"] for row in body["list"]] == names
    assert [row["id"] for row in body["list"]] == [s["id"] for s in created]
    assert body["list"][0]["productCount"] == 688
    assert body["list"][0]["lastSyncedAt"] == "2026-12-17 10:00:00"
    for index, row in enumerate(body["list"]):
        assert row["ozonStoreId"] == ozon_ids[index]
        assert row["authType"] == "api"
        assert row["authStatus"] == "active"
        assert row["credentialStatus"] == "ok"
        assert row["syncable"] is True
        assert row["reason"] == ""
        if index > 0:
            assert row["productCount"] == 0
            assert row["lastSyncedAt"] is None
    # 响应不泄露密钥/密文
    text = response.text
    assert "secret-0" not in text and "enc$v1$" not in text


def test_credential_statuses_and_api_store_not_penalized_by_missing_ck(api_client, db_session):
    ok_store = _make_store(api_client, store_id="api-1", alias="API 正常", client_id="c-api-1", api_key="secret-ok")
    pending = _make_store(api_client, store_id="pending-1", alias="待授权", client_id="c-pending", api_key="",
                          auth_status="pending")
    missing_key = _make_store(api_client, store_id="nokey-1", alias="缺密钥", client_id="c-nokey", api_key="",
                              auth_status="active")
    broken = _make_store(api_client, store_id="broken-1", alias="解密失败", client_id="c-broken", api_key="x",
                         auth_status="active")
    cookie_expired = _make_store(api_client, store_id="ck-exp", alias="CK 失效", client_id="c-ck-exp", api_key="",
                                 auth_status="active", auth_type="cookie")
    cookie_alive = _make_store(api_client, store_id="ck-ok", alias="CK 有效", client_id="c-ck-ok", api_key="",
                               auth_status="active", auth_type="cookie")
    # 直接改坏加密串模拟解密失败
    row = db_session.get(Store, broken["id"])
    row.api_key = "enc$v1$not-a-valid-cipher"
    db_session.add_all([
        OzonSellerShop(
            shop_name="CK 失效", client_id="c-ck-exp", api_key="", profile_dir="p1", ck_status="expired",
        ),
        OzonSellerShop(
            shop_name="CK 有效", client_id="c-ck-ok", api_key="", profile_dir="p2", ck_status="active",
        ),
    ])
    db_session.commit()

    body = api_client.get("/api/online-products/store-options").json()
    by_id = {row["id"]: row for row in body["list"]}
    assert body["totalStores"] == 6
    assert by_id[ok_store["id"]]["credentialStatus"] == "ok"
    assert by_id[ok_store["id"]]["syncable"] is True
    assert by_id[pending["id"]]["credentialStatus"] == "unauthorized"
    assert by_id[pending["id"]]["syncable"] is False and by_id[pending["id"]]["reason"]
    assert by_id[missing_key["id"]]["credentialStatus"] == "unauthorized"
    assert by_id[missing_key["id"]]["syncable"] is False and by_id[missing_key["id"]]["reason"]
    assert by_id[broken["id"]]["credentialStatus"] == "unauthorized"
    assert by_id[broken["id"]]["syncable"] is False
    assert by_id[cookie_expired["id"]]["credentialStatus"] == "ck_expired"
    assert by_id[cookie_expired["id"]]["syncable"] is False
    assert "Cookie" in by_id[cookie_expired["id"]]["reason"]
    assert by_id[cookie_alive["id"]]["credentialStatus"] == "no_api_credential"
    assert by_id[cookie_alive["id"]]["syncable"] is False
    assert "API" in by_id[cookie_alive["id"]]["reason"]
    assert body["syncableStores"] == 1

    # 可同步店铺列表只返回 API 凭证完整的 ok_store
    syncable = store_service.list_syncable_stores(db_session)
    assert [s.id for s in syncable] == [ok_store["id"]]

    # API 店无 CK 池记录：ckStatus 仍兼容“已失效”，但 credentialStatus=ok，店铺列表不误判未授权
    stores = {row["id"]: row for row in api_client.get("/api/stores").json()["list"]}
    assert stores[ok_store["id"]]["ckStatus"] == "已失效"
    assert stores[ok_store["id"]]["credentialStatus"] == "ok"


def test_store_id_filter_unbound_rename_and_same_alias(api_client, db_session):
    store_a = _make_store(api_client, store_id="f-a", alias="同名店", client_id="c-fa", api_key="k")
    store_b = _make_store(api_client, store_id="f-b", alias="同名店", client_id="c-fb", api_key="k")
    _seed_products(db_session, store_a["id"], 3, "A", store_name="同名店")
    _seed_products(db_session, store_b["id"], 2, "B", store_name="同名店")
    _seed_products(db_session, None, 1, "NULL", store_name="")
    _seed_products(db_session, 99999, 1, "DELETED", store_name="")

    listing_a = api_client.get("/api/online-products", params={"storeId": store_a["id"]}).json()
    assert listing_a["total"] == 3
    assert all(row["storeId"] == store_a["id"] for row in listing_a["list"])
    listing_b = api_client.get("/api/online-products", params={"storeId": store_b["id"]}).json()
    assert listing_b["total"] == 2
    empty = api_client.get("/api/online-products", params={"storeId": 88888})
    assert empty.status_code == 200 and empty.json()["total"] == 0

    counts_a = api_client.get("/api/online-products/count-by-filter", params={"storeId": store_a["id"]}).json()
    assert counts_a["total"] == 3 == listing_a["total"]

    unbound = api_client.get("/api/online-products", params={"storeId": "unbound"}).json()
    assert unbound["total"] == 2
    assert {row["sku"] for row in unbound["list"]} == {"NULL-0", "DELETED-0"}
    displays = {row["sku"]: row["store"] for row in unbound["list"]}
    assert displays["NULL-0"] == "未关联店铺"
    assert displays["DELETED-0"] == "已删除店铺"
    counts_unbound = api_client.get("/api/online-products/count-by-filter", params={"storeId": "unbound"}).json()
    assert counts_unbound["total"] == 2
    options = api_client.get("/api/online-products/store-options").json()
    assert options["unboundProductCount"] == 2

    assert api_client.get("/api/online-products", params={"storeId": "abc"}).status_code == 422
    assert api_client.get("/api/online-products/count-by-filter", params={"storeId": "abc"}).status_code == 422

    # 改名：options 显示新名，按 storeId 仍筛到商品，列表行展示新别名
    renamed = api_client.put(f"/api/stores/{store_a['id']}", json={"alias": "改名单店"})
    assert renamed.status_code == 200
    options = api_client.get("/api/online-products/store-options").json()
    assert {row["id"]: row["alias"] for row in options["list"]}[store_a["id"]] == "改名单店"
    listing_after = api_client.get("/api/online-products", params={"storeId": store_a["id"]}).json()
    assert listing_after["total"] == 3
    assert all(row["store"] == "改名单店" for row in listing_after["list"])
    # 同名店铺不会串店
    listing_b_after = api_client.get("/api/online-products", params={"storeId": store_b["id"]}).json()
    assert listing_b_after["total"] == 2
    # 旧 store 名称筛选参数仍兼容（同名店铺会合并命中，新前端只用 storeId 避免串店）
    legacy = api_client.get("/api/online-products", params={"store": "同名店"}).json()
    assert legacy["total"] == 5


def test_sync_all_iterates_syncable_stores_with_isolation(api_client, db_session, monkeypatch):
    good_stores = [
        _make_store(api_client, store_id=f"s-{i}", alias=f"AI-{i}", client_id=f"cid-{i}", api_key=f"key-{i}")
        for i in range(5)
    ]
    bad = _make_store(api_client, store_id="s-bad", alias="AI-bad", client_id="cid-bad", api_key="key-bad")
    skipped = _make_store(api_client, store_id="s-skip", alias="AI-skip", client_id="cid-skip", api_key="",
                          auth_status="pending")
    # 预置各店旧残留，验证 orphan 清理只作用于本店
    _seed_products(db_session, good_stores[0]["id"], 1, "OLD0", store_name="AI-0")
    _seed_products(db_session, good_stores[1]["id"], 1, "OLD1", store_name="AI-1")

    calls: list[tuple[str, str]] = []

    def fake_list_all_products(*, client_id, api_key, status_filter=None):
        calls.append((client_id, api_key))
        if client_id == "cid-bad":
            raise OzonAPIError("Unauthorized", status_code=401)
        return [{"product_id": f"pid-{client_id}"}]

    def fake_info_list(ids, *, client_id, api_key):
        return [{
            "id": pid,
            "offer_id": f"offer-{pid}",
            "name": f"商品 {pid}",
            "sku": abs(hash(pid)) % 100000,
            "price": "100",
            "old_price": "120",
            "stocks": {"stocks": [{"present": 1}]},
            "status": "active",
        } for pid in ids]

    monkeypatch.setattr(ozon_client, "list_all_products", fake_list_all_products)
    monkeypatch.setattr(ozon_client, "get_product_info_list", fake_info_list)
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_stocks", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "update_prices", lambda *a, **kw: {})
    monkeypatch.setattr(ozon_client, "update_stocks", lambda *a, **kw: {})
    monkeypatch.setattr(service.category_label, "resolve_or_number", lambda *a, **kw: "测试类目")

    response = api_client.post("/api/online-products/sync", json={})
    assert response.status_code == 200, response.text
    body = response.json()
    results = body["storeResults"]
    assert len(results) == 6
    assert [row["storeId"] for row in results] == [s["id"] for s in good_stores] + [bad["id"]]
    assert all(row["ok"] for row in results[:5]), results
    bad_result = results[5]
    assert bad_result["ok"] is False
    assert "401" in bad_result["error"]
    assert body["skippedStores"] == [{
        "storeId": skipped["id"],
        "ozonStoreId": "s-skip",
        "alias": "AI-skip",
        "credentialStatus": "unauthorized",
        "reason": "未授权：缺少 API 凭证或店铺未激活",
    }]

    # 6 家可同步店各调用一次（含失败店），跳过店未调用
    assert sorted(calls) == sorted([(f"cid-{i}", f"key-{i}") for i in range(5)] + [("cid-bad", "key-bad")])
    assert len(calls) == 6

    # 顶层旧聚合字段保留（只累计成功部分）
    assert body["total"] == 5
    assert body["synced"] == 5 and body["inserted"] == 5 and body["updated"] == 0
    assert body["failed"] == 0 and body["orphanDeleted"] == 2

    # 商品落对 storeId/store，旧残留按店清理
    listing = api_client.get("/api/online-products", params={"pageSize": 100}).json()
    assert listing["total"] == 5
    by_store = {row["storeId"]: row["store"] for row in listing["list"]}
    assert by_store == {s["id"]: s["alias"] for s in good_stores}
    assert all(not row["sku"].startswith("OLD") for row in listing["list"])

    # 单店调用保持旧结构兼容
    monkeypatch.setattr(ozon_client, "list_all_products", lambda **kw: [{"product_id": "pid-single"}])
    monkeypatch.setattr(service.category_label, "resolve_or_number", lambda *a, **kw: "测试类目")
    monkeypatch.setattr(
        ozon_client, "get_product_info_list",
        lambda ids, **kw: [{"id": ids[0], "offer_id": "single-offer", "name": "单品", "sku": 1,
                            "price": "10", "status": "active"}],
    )
    single = api_client.post("/api/online-products/sync", json={"storeId": str(good_stores[0]["id"])})
    assert single.status_code == 200, single.text
    single_body = single.json()
    assert single_body["total"] == 1 and single_body["inserted"] == 1
    assert single_body["storeId"] == str(good_stores[0]["id"])
    assert single_body["storeName"] == good_stores[0]["alias"]
    assert "storeResults" not in single_body


def test_sync_all_limit_is_per_store(api_client, db_session, monkeypatch):
    stores = [
        _make_store(api_client, store_id=f"lim-{i}", alias=f"LIM-{i}", client_id=f"lim-c-{i}", api_key="k")
        for i in range(2)
    ]
    monkeypatch.setattr(
        ozon_client, "list_all_products",
        lambda *, client_id, **kw: [
            {"product_id": f"{client_id}-1"},
            {"product_id": f"{client_id}-2"},
            {"product_id": f"{client_id}-3"},
        ],
    )
    monkeypatch.setattr(
        ozon_client, "get_product_info_list",
        lambda ids, **kw: [{"id": ids[0], "offer_id": f"offer-{ids[0]}", "name": "商品", "sku": 7,
                            "price": "1", "status": "active"}],
    )
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_stocks", lambda **kw: [])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [])
    monkeypatch.setattr(service.category_label, "resolve_or_number", lambda *a, **kw: "测试类目")

    body = api_client.post("/api/online-products/sync", json={"limit": 1}).json()
    assert len(body["storeResults"]) == 2
    assert all(row["ok"] and row["total"] == 1 and row["inserted"] == 1 for row in body["storeResults"])
    assert body["total"] == 2
    listing = api_client.get("/api/online-products").json()
    assert listing["total"] == 2
    assert {row["storeId"] for row in listing["list"]} == {s["id"] for s in stores}
