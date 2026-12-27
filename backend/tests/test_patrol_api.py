"""巡查跟卖 API：列表/筛选/搜索/小黑盒/改价/摆脱跟卖/导出/日志。"""
from __future__ import annotations

import csv
import io
from datetime import datetime

import pytest

from erp.modules.patrol import audit, exporter, writes
from erp.modules.patrol.models import PatrolMonitorTask, PatrolOperationLog, PatrolProduct
from erp.modules.pricing.models import PricingConfig
from erp.modules.store.models import OzonSellerShop, Store
from erp.shared.security import encrypt_secret


def _store(db, store_id="shop-1", alias="测试店铺", currency="CNY", *, client_id=None, api_key=None,
           auth_status=None):
    if auth_status is None:
        auth_status = "active" if (api_key or client_id) else "pending"
    store = Store(
        store_id=store_id, alias=alias, currency=currency, client_id=client_id,
        api_key=encrypt_secret(api_key) if api_key else None, auth_status=auth_status,
    )
    db.add(store)
    db.flush()
    return store


def _product(db, store, **kw):
    data = {
        "store_pk": store.id, "store_id": store.store_id, "shop_name": store.alias,
        "care_status": "0", "patrol_status": "0", "patrol_staos": "0",
        "currency_code": store.currency,
    }
    data.update(kw)
    row = PatrolProduct(**data)
    db.add(row)
    db.flush()
    return row


def _seed_catalog(db):
    db.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    s1 = _store(db, "shop-1", "店铺一")
    s2 = _store(db, "shop-2", "店铺二")
    a = _product(
        db, s1, product_id="401", sku="SKU-A", offer_id="OFF-A", name="Widget Alpha",
        image="https://cdn.example/a.jpg", xh="XH-1", color="Red", filter="IN_SALE",
        care_status="1", patrol_status="2", patrol_staos="2", patrol_number=2,
        patrol_min="1 100 ₽", patrol_max="1 400 ₽", card_price="1 200 ₽",
        price=99, old_price=119, min_price=79,
    )
    b = _product(
        db, s1, product_id="402", sku="SKU-B", offer_id="OFF-B", name="Widget Beta",
        filter="TO_SUPPLY", care_status="0", patrol_status="0", patrol_staos="0",
        patrol_number=None, price=50,
    )
    c = _product(
        db, s2, product_id="403", sku="SKU-C", offer_id="OFF-C", name="Gadget Gamma",
        filter="IN_SALE", care_status="0", patrol_status="2", patrol_staos="1",
        patrol_number=0, patrol_min="2 000 ₽", card_price="1 900 ₽", price=200,
    )
    d = _product(
        db, s2, product_id="404", sku="SKU-A2", offer_id="OFF-D", name="Archive Delta",
        filter="ARCHIVED", patrol_number=None, price=10,
    )
    return s1, s2, a, b, c, d


def test_shops_and_exchange_rate(api_env, db_session):
    client = api_env["client"]
    s1 = _store(db_session, "shop-1", "店铺一", client_id="client-1")
    s2 = _store(db_session, "shop-2", "店铺二")
    db_session.add(OzonSellerShop(
        shop_name="保活店铺", client_id="client-1", cookie_header="__Secure-access-token=abc",
        profile_dir="test-profile", ck_status="active",
    ))
    db_session.commit()

    missing = client.get("/api/patrol/exchange-rate")
    assert missing.status_code == 200
    assert missing.json() == {"rubPerCny": None, "cnyPerRub": None}

    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    db_session.commit()

    shops = client.get("/api/patrol/shops")
    assert shops.status_code == 200
    items = shops.json()["items"]
    assert [item["id"] for item in items] == [s1.id, s2.id]
    assert items[0] == {
        "id": s1.id, "keyName": "店铺一", "currencyCode": "CNY",
        "shopUsername": "shop-1", "cookieBound": True,
    }
    assert items[1]["cookieBound"] is False
    assert items[1]["shopUsername"] == "shop-2"
    assert "__Secure-access-token" not in shops.text and "abc" not in shops.text

    rate = client.get("/api/patrol/exchange-rate")
    assert rate.status_code == 200
    body = rate.json()
    assert body["cnyPerRub"] == 12.5
    assert body["rubPerCny"] == pytest.approx(0.08)


def test_products_list_filters_search_sort_and_counts(api_env, db_session):
    client = api_env["client"]
    s1, s2, a, b, c, d = _seed_catalog(db_session)
    db_session.commit()

    first = client.get("/api/patrol/products")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["total"] == 4 and body["page"] == 1 and body["pageSize"] == 10
    assert [row["id"] for row in body["items"]] == [d.id, c.id, b.id, a.id]
    assert body["lastId"] == a.id
    row_a = next(row for row in body["items"] if row["id"] == a.id)
    assert row_a["shopId"] == s1.id and row_a["shopName"] == "店铺一"
    assert row_a["productId"] == "401" and row_a["offerId"] == "OFF-A"
    assert row_a["filter"] == "IN_SALE" and row_a["careStatus"] == "1"
    assert row_a["patrolStatus"] == "2" and row_a["patrolStaos"] == "2"
    assert row_a["patrolNumber"] == 2 and row_a["patrolMin"] == "1 100 ₽"
    assert row_a["price"] == 99.0 and row_a["oldPrice"] == 119.0 and row_a["minPrice"] == 79.0
    assert row_a["createdPatrol"] is None and row_a["psdStatus"] is None
    row_c = next(row for row in body["items"] if row["id"] == c.id)
    assert row_c["patrolNumber"] == 0
    row_b = next(row for row in body["items"] if row["id"] == b.id)
    assert row_b["patrolNumber"] is None

    paged = client.get("/api/patrol/products", params={"page": 1, "pageSize": 2}).json()
    assert [row["id"] for row in paged["items"]] == [d.id, c.id]
    assert paged["total"] == 4 and paged["lastId"] == c.id
    paged2 = client.get("/api/patrol/products", params={"page": 2, "pageSize": 2}).json()
    assert [row["id"] for row in paged2["items"]] == [b.id, a.id]
    beyond = client.get("/api/patrol/products", params={"page": 9, "pageSize": 2}).json()
    assert beyond["items"] == [] and beyond["lastId"] is None

    def ids(**params):
        response = client.get("/api/patrol/products", params=params)
        assert response.status_code == 200, response.text
        return [row["id"] for row in response.json()["items"]]

    assert ids(shopId=s1.id) == [b.id, a.id]
    assert ids(shopId=s1.id, status="IN_SALE") == [a.id]
    assert ids(status="IN_SALE") == [c.id, a.id]
    assert ids(patrolStatus="2") == [c.id, a.id]
    assert ids(patrolStaos="2") == [a.id]
    assert ids(careStatus="1") == [a.id]
    assert ids(pas="0") == [a.id]
    assert ids(pas="1") == [a.id]
    assert ids(pas="2") == [c.id]

    assert ids(skus="SKU-A,SKU-C") == [c.id, a.id]
    assert ids(skus="SKU-A SKU-B") == [b.id, a.id]
    assert ids(skus="SKU-A") == [d.id, a.id]
    assert ids(offerId="OFF-B") == [b.id]
    assert ids(offerId="OFF-A,OFF-C") == [c.id, a.id]
    assert ids(name="  widget   alpha ") == [a.id]
    assert ids(name="WIDGET") == [b.id, a.id]

    asc = ids(sortBy="patrolMin", sortDir="asc")
    assert asc[:2] == [a.id, c.id]
    assert set(asc[2:]) == {b.id, d.id}
    desc = ids(sortBy="patrolMin", sortDir="desc")
    assert desc[:2] == [c.id, a.id]
    assert set(desc[2:]) == {b.id, d.id}
    assert ids(sortBy="patrolMax", sortDir="asc")[0] == a.id
    assert client.get("/api/patrol/products", params={"sortBy": "name"}).status_code == 422

    counts = client.get("/api/patrol/products/counts").json()["counts"]
    assert counts == {
        "ALL": 4, "IN_SALE": 2, "TO_SUPPLY": 1, "VALIDATION_STATE_FAIL": 0,
        "PARTIAL_APPROVED": 0, "REMOVED_FROM_SALE": 0, "ARCHIVED": 1, "MANUAL_ARCHIVED": 0,
    }
    by_shop = client.get("/api/patrol/products/counts", params={"shopId": s1.id}).json()["counts"]
    assert by_shop["ALL"] == 2 and by_shop["IN_SALE"] == 1 and by_shop["TO_SUPPLY"] == 1
    assert by_shop["ARCHIVED"] == 0


def test_product_detail_offers_and_price_info(api_env, db_session):
    client = api_env["client"]
    s1, _, a, b, c, _ = _seed_catalog(db_session)
    db_session.commit()

    detail = client.get(f"/api/patrol/products/{a.id}")
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["product"]["id"] == a.id
    assert payload["latestSnapshot"] is None and payload["proof"] is None
    assert client.get("/api/patrol/products/99999").status_code == 404
    assert client.get(f"/api/patrol/products/{a.id}/offers").json() == {"items": [], "total": 0}

    sellers = [
        {"name": "Other Seller", "logoImageUrl": "https://cdn.example/logo.png",
         "price": "1 100 ₽", "priceCny": 88.0, "sku": "302", "content": "1 шт",
         "reviewsCount": 5, "totalScore": 4.8,
         "productLink": "https://www.ozon.ru/product/302/"},
        {"name": "Second", "logoImageUrl": None, "price": "1 400 ₽", "priceCny": 112.0,
         "sku": "303", "content": None, "reviewsCount": None, "totalScore": None,
         "productLink": "https://www.ozon.ru/product/303/"},
    ]
    from erp.modules.patrol.models import PatrolRun, PatrolSnapshot

    run = PatrolRun(scope="selected", driver="browser_tab", total=1, status="completed")
    db_session.add(run)
    db_session.flush()
    db_session.add(PatrolSnapshot(
        run_id=run.id, product_id=a.id, competitor_count=2, min_price=1100, max_price=1400,
        currency="RUB", hijacked=True, sellers=sellers, status="success",
        checked_at=datetime(2026, 1, 2, 3, 4, 5),
    ))
    db_session.commit()

    detail = client.get(f"/api/patrol/products/{a.id}").json()
    snapshot = detail["latestSnapshot"]
    assert snapshot["competitorCount"] == 2
    assert snapshot["minPrice"] == 1100.0 and snapshot["maxPrice"] == 1400.0
    assert snapshot["currency"] == "RUB" and snapshot["hijacked"] is True
    assert snapshot["status"] == "success"
    assert snapshot["checkedAt"] == "2026-01-02 03:04:05"
    assert snapshot["sellers"] == sellers

    offers = client.get(f"/api/patrol/products/{a.id}/offers").json()
    assert offers["total"] == 2 and offers["items"] == sellers

    info = client.post("/api/patrol/products/price-info", json={"shopId": s1.id, "offerId": "OFF-A"})
    assert info.status_code == 200, info.text
    assert info.json() == {"items": [{
        "offerId": "OFF-A", "productId": "401",
        "price": {"currencyCode": "CNY", "price": 99.0, "oldPrice": 119.0, "minPrice": 79.0},
    }]}
    missing = client.post("/api/patrol/products/price-info", json={"shopId": s1.id, "offerId": "NOPE"})
    assert missing.status_code == 404
    assert client.post("/api/patrol/products/price-info", json={"shopId": 0, "offerId": "OFF-A"}).status_code == 422


def test_care_status_single_and_batch(api_env, db_session):
    client = api_env["client"]
    _, _, a, b, _, _ = _seed_catalog(db_session)
    db_session.commit()

    single = client.put(f"/api/patrol/products/{a.id}/care-status", json={"careStatus": "1"})
    assert single.status_code == 200
    assert single.json() == {"ok": True, "careStatus": "1"}
    db_session.expire_all()
    assert db_session.get(PatrolProduct, a.id).care_status == "1"

    batch = client.post("/api/patrol/products/batch-care-status",
                        json={"ids": [a.id, b.id], "careStatus": "0"})
    assert batch.status_code == 200 and batch.json() == {"updated": 2}
    db_session.expire_all()
    assert db_session.get(PatrolProduct, a.id).care_status == "0"
    assert db_session.get(PatrolProduct, b.id).care_status == "0"

    failed = client.post("/api/patrol/products/batch-care-status",
                         json={"ids": [a.id, 99999], "careStatus": "1"})
    assert failed.status_code == 404
    db_session.expire_all()
    assert db_session.get(PatrolProduct, a.id).care_status == "0"
    assert client.put(f"/api/patrol/products/{a.id}/care-status", json={"careStatus": "3"}).status_code == 422
    assert client.put("/api/patrol/products/99999/care-status", json={"careStatus": "1"}).status_code == 404
    logs = [row for row in db_session.query(PatrolOperationLog).all() if row.action == "care-status"]
    assert logs and all(row.status == "success" for row in logs)


def test_price_write_confirm_audit_honest_failure_and_idempotency(api_env, db_session, monkeypatch):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    no_cred = _store(db_session, "shop-nocred", "无凭据店铺")
    ok_store = _store(db_session, "shop-ok", "可写店铺", client_id="client-ok", api_key="secret-ok")
    p_nocred = _product(db_session, no_cred, product_id="501", offer_id="OFF-N", sku="SKU-N", name="NoCred",
                        filter="IN_SALE", price=100)
    p_ok = _product(db_session, ok_store, product_id="501", offer_id="OFF-O", sku="SKU-O", name="Ok",
                    filter="IN_SALE", price=100, old_price=120, min_price=80)
    db_session.commit()

    url = f"/api/patrol/products/{p_nocred.id}/price"
    base = {"price": 109, "oldPrice": 119, "minPrice": 79, "currencyCode": "CNY"}
    assert client.post(url, json=base).status_code == 422
    assert client.post(url, json={**base, "confirm": False}).status_code == 422
    assert client.post(url, json={**base, "confirm": True, "price": ""}).status_code == 422
    assert client.post(url, json={**base, "confirm": True, "currencyCode": "CN"}).status_code == 422

    no_cred_resp = client.post(url, json={**base, "confirm": True})
    assert no_cred_resp.status_code == 400
    body = no_cred_resp.json()
    assert body["ok"] is False and body["detail"] == body["message"]
    assert "缺少有效的 Ozon API 凭据" in body["message"]
    db_session.expire_all()
    log = db_session.query(PatrolOperationLog).filter_by(action="price").order_by(PatrolOperationLog.id.desc()).first()
    assert log.status == "failed" and log.result == {"ok": False, "message": body["message"]}

    ok_url = f"/api/patrol/products/{p_ok.id}/price"
    ok_body = {"price": 109, "oldPrice": 119, "minPrice": 79, "currencyCode": "CNY", "confirm": True}
    mismatch = client.post(ok_url, json={**ok_body, "currencyCode": "RUB"})
    assert mismatch.status_code == 400 and "币种不一致" in mismatch.json()["message"]
    bad_old = client.post(ok_url, json={**ok_body, "price": 109, "oldPrice": 100})
    assert bad_old.status_code == 400 and "折扣前价格低于售价" in bad_old.json()["message"]
    bad_min = client.post(ok_url, json={**ok_body, "price": 109, "minPrice": 130})
    assert bad_min.status_code == 400 and "最低价高于售价" in bad_min.json()["message"]

    calls = []

    def fake_call(endpoint, payload, client_id, api_key, max_attempts=1):
        calls.append((endpoint, payload, client_id, api_key, max_attempts))
        return {"result": [{"updated": True, "offer_id": "OFF-O", "product_id": "501"}]}

    monkeypatch.setattr(writes.ozon_client, "_call_ozon_api", fake_call)

    headers = {"Idempotency-Key": "price-key-1"}
    first = client.post(ok_url, json=ok_body, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json() == {"ok": True, "message": "价格修改成功"}
    assert len(calls) == 1
    endpoint, payload, client_id, api_key, max_attempts = calls[0]
    assert endpoint == "/v1/product/import/prices" and max_attempts == 1
    assert payload == {"prices": [{
        "offer_id": "OFF-O", "currency_code": "CNY",
        "price": "109.00", "old_price": "119.00", "min_price": "79.00",
    }]}
    assert client_id == "client-ok" and api_key == "secret-ok"
    db_session.expire_all()
    cached = db_session.get(PatrolProduct, p_ok.id)
    assert cached.price == 109 and cached.old_price == 119 and cached.min_price == 79
    logs_before = db_session.query(PatrolOperationLog).filter_by(action="price").count()

    replay = client.post(ok_url, json=ok_body, headers=headers)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert len(calls) == 1
    db_session.expire_all()
    assert db_session.query(PatrolOperationLog).filter_by(action="price").count() == logs_before

    conflict = client.post(ok_url, json={**ok_body, "price": 111}, headers=headers)
    assert conflict.status_code == 409

    blank = client.post(ok_url, headers={"Idempotency-Key": "price-key-blank"},
                        json={"price": "110", "oldPrice": "", "minPrice": "", "currencyCode": "cny",
                              "confirm": True})
    assert blank.status_code == 200, blank.text
    assert calls[-1][1] == {"prices": [{"offer_id": "OFF-O", "currency_code": "CNY", "price": "110.00"}]}

    monkeypatch.setattr(writes.ozon_client, "_call_ozon_api",
                        lambda *args, **kwargs: {"result": [{"updated": False, "errors": [{"message": "bad"}]}]})
    rejected = client.post(ok_url, json={**ok_body, "price": 112},
                           headers={"Idempotency-Key": "price-key-reject"})
    assert rejected.status_code == 400
    assert "Ozon 未确认该商品改价成功" in rejected.json()["message"]
    db_session.expire_all()
    assert db_session.get(PatrolProduct, p_ok.id).price == 110

    monkeypatch.setattr(writes.ozon_client, "_call_ozon_api",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    failed = client.post(ok_url, json={**ok_body, "price": 113},
                         headers={"Idempotency-Key": "price-key-error"})
    assert failed.status_code == 400
    assert "请求 Ozon 改价异常" in failed.json()["message"]
    db_session.expire_all()
    assert db_session.get(PatrolProduct, p_ok.id).price == 110
    assert db_session.query(PatrolOperationLog).filter_by(action="price", status="failed").count() >= 2


def test_dispense_confirm_audit_honest_failure_and_idempotency(api_env, db_session):
    client = api_env["client"]
    store = _store(db_session, "shop-1", "店铺一")
    bad = _product(db_session, store, product_id="0", sku="SKU-0", offer_id="OFF-0", name="Zero",
                   filter="IN_SALE")
    ok = _product(db_session, store, product_id="501", sku="SKU-1", offer_id="OFF-1", name="One",
                  filter="IN_SALE")
    db_session.commit()

    url = f"/api/patrol/products/{ok.id}/dispense"
    assert client.post(url, json={}).status_code == 422
    assert client.post(url, json={"confirm": False}).status_code == 422

    zero = client.post(f"/api/patrol/products/{bad.id}/dispense", json={"confirm": True})
    assert zero.status_code == 400
    assert "平台商品编号为空或为 0" in zero.json()["message"]

    headers = {"Idempotency-Key": "dispense-key-1"}
    first = client.post(url, json={"confirm": True}, headers=headers)
    assert first.status_code == 400
    payload = first.json()
    assert payload["ok"] is False and payload["detail"] == payload["message"]
    assert "尚未接入" in payload["message"] and "未提交" in payload["message"]
    db_session.expire_all()
    logs = db_session.query(PatrolOperationLog).filter_by(action="dispense").count()
    entry = db_session.query(PatrolOperationLog).filter_by(action="dispense").order_by(
        PatrolOperationLog.id.desc()).first()
    assert entry.status == "failed" and entry.result["ok"] is False

    replay = client.post(url, json={"confirm": True}, headers=headers)
    assert replay.status_code == 400 and replay.json() == payload
    db_session.expire_all()
    assert db_session.query(PatrolOperationLog).filter_by(action="dispense").count() == logs

    second = client.post(url, json={"confirm": True}, headers={"Idempotency-Key": "dispense-key-2"})
    assert second.status_code == 400
    db_session.expire_all()
    assert db_session.query(PatrolOperationLog).filter_by(action="dispense").count() == logs + 1


def test_export_csv_bom_monitor_task_and_download(api_env, db_session, monkeypatch):
    client = api_env["client"]
    s1, _, a, b, c, _ = _seed_catalog(db_session)
    a.name = "Widget, Alpha"
    b.name = "Widget Beta"
    db_session.commit()

    selected = client.post("/api/patrol/products/export", json={"scope": "selected", "ids": [a.id]})
    assert selected.status_code == 200, selected.text
    assert selected.headers["content-type"].startswith("text/csv")
    disposition = selected.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="CoSelling_')
    assert disposition.endswith('.csv"')
    assert selected.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(selected.content.decode("utf-8-sig"))))
    assert rows[0][:6] == ["店铺", "商品名称", "商品图片", "SKU", "货号", "商品ID"]
    assert "跟卖最低价" in rows[0] and "PSD 状态" in rows[0] and "最近巡查时间" in rows[0]
    assert len(rows) == 2
    record = dict(zip(rows[0], rows[1]))
    assert record["店铺"] == "店铺一"
    assert record["商品名称"] == "Widget, Alpha"
    assert record["SKU"] == "SKU-A" and record["货号"] == "OFF-A" and record["商品ID"] == "401"
    assert record["商品状态"] == "销售中" and record["小黑盒"] == "已加入"
    assert record["巡查状态"] == "完成" and record["被跟状态"] == "被跟"
    assert record["跟卖数量"] == "2" and record["跟卖最低价"] == "1 100 ₽"
    assert record["当前售价"] == "99" and record["币种"] == "CNY"

    tasks = client.get("/api/patrol/monitor/tasks", params={"taskTypes": "EXPORT_COSELLING,SYNC"})
    assert tasks.status_code == 200, tasks.text
    monitor = tasks.json()
    assert monitor["total"] == 1
    task_row = monitor["rows"][0]
    assert task_row["taskType"] == "EXPORT_COSELLING" and task_row["status"] == 1
    assert task_row["totalCount"] == 1 and task_row["completedCount"] == 1
    assert task_row["createTime"] and len(task_row["createTime"]) == 19
    assert task_row["outputs"][0]["name"] == disposition.split('filename="')[1].rstrip('"')
    assert task_row["outputs"][0]["url"] == f"/api/patrol/monitor/tasks/{task_row['id']}/download"
    assert task_row["outputs"][0]["size"] == len(selected.content)
    assert monitor["counts"] == {"all": 1, "running": 0, "done": 1, "failed": 0}

    download = client.get(task_row["outputs"][0]["url"])
    assert download.status_code == 200
    assert download.content == selected.content
    assert "CoSelling_" in download.headers["content-disposition"]

    all_sale = client.post("/api/patrol/products/export", json={
        "scope": "all", "query": {"status": "IN_SALE", "page": 1, "pageSize": 10},
    })
    assert all_sale.status_code == 200
    all_rows = list(csv.reader(io.StringIO(all_sale.content.decode("utf-8-sig"))))
    assert len(all_rows) == 3
    assert {row[3] for row in all_rows[1:]} == {"SKU-A", "SKU-C"}

    assert client.post("/api/patrol/products/export", json={"scope": "selected"}).status_code == 422

    xlsx = client.post("/api/patrol/products/export", json={"scope": "selected", "ids": [a.id], "format": "xlsx"})
    assert xlsx.status_code == 200
    assert xlsx.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert xlsx.headers["content-disposition"].endswith('.xlsx"')
    assert xlsx.content.startswith(b"PK")
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(xlsx.content))
    sheet = workbook.active
    assert sheet.title == "CoSelling"
    assert [cell.value for cell in sheet[1]][:4] == ["店铺", "商品名称", "商品图片", "SKU"]
    assert sheet.max_row == 2

    monkeypatch.setattr(exporter, "_xlsx_bytes", lambda *a: (_ for _ in ()).throw(ImportError()))
    fallback = client.post("/api/patrol/products/export",
                           json={"scope": "selected", "ids": [a.id], "format": "xlsx"})
    assert fallback.status_code == 200
    assert fallback.headers["content-type"].startswith("text/csv")
    assert fallback.headers["content-disposition"].endswith('.csv"')
    assert fallback.content.startswith(b"\xef\xbb\xbf")

    bad_status = client.get("/api/patrol/monitor/tasks", params={"status": "2"})
    assert bad_status.status_code == 422
    assert client.get("/api/patrol/monitor/tasks", params={"status": "abc"}).status_code == 422
    done_only = client.get("/api/patrol/monitor/tasks", params={"status": "1", "pageSize": 2}).json()
    assert done_only["total"] == 4 and len(done_only["rows"]) == 2
    assert client.get("/api/patrol/monitor/tasks", params={"status": "3"}).json()["total"] == 0
    assert client.get("/api/patrol/monitor/tasks", params={"taskTypes": "SYNC"}).json()["total"] == 0

    delete = client.delete(f"/api/patrol/monitor/tasks/{task_row['id']}")
    assert delete.status_code == 200 and delete.json() == {"ok": True}
    assert client.get(task_row["outputs"][0]["url"]).status_code == 404
    assert client.delete("/api/patrol/monitor/tasks/99999").status_code == 404


def test_monitor_running_count_and_operation_logs_scrub(api_env, db_session):
    client = api_env["client"]
    db_session.add(PatrolMonitorTask(task_type="SYNC", status=0, total_count=3, completed_count=1))
    db_session.add(PatrolMonitorTask(task_type="EXPORT_COSELLING", status=0, total_count=1, completed_count=0))
    db_session.add(PatrolMonitorTask(task_type="EXPORT_COSELLING", status=1, total_count=1, completed_count=1))
    audit.log(
        db_session, "write-test",
        {"cookie": "c" + "ookie-value", "apiKey": "raw-key", "sku": "SKU-1",
         "nested": {"token": "raw-token", "note": "ok", "authorization": "Bearer raw"},
         "list": [{"ck": "raw-ck"}, {"name": "keep"}]},
        {"headers": {"Cookie": "raw"}, "ok": 1},
        message="cookie=raw-cookie",
    )
    db_session.add(PatrolOperationLog(action="running-job", status="running", message="in flight"))
    db_session.commit()

    assert client.get("/api/patrol/monitor/running/count").json() == {"count": 2}
    assert client.get("/api/patrol/monitor/running/count",
                      params={"taskTypes": "SYNC"}).json() == {"count": 1}
    assert client.get("/api/patrol/monitor/running/count",
                      params={"taskTypes": "EXPORT_COSELLING,SYNC"}).json() == {"count": 2}

    logs = client.get("/api/patrol/operation-logs", params={"action": "write-test"})
    assert logs.status_code == 200
    body = logs.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["action"] == "write-test" and item["status"] == "success"
    assert item["message"] == "[已脱敏]"
    assert item["createdAt"] and len(item["createdAt"]) == 19
    assert item["payload"] == {"sku": "SKU-1", "nested": {"note": "ok"},
                               "list": [{}, {"name": "keep"}]}
    assert item["result"] == {"headers": {}, "ok": 1}
    assert "raw-cookie" not in logs.text and "raw-key" not in logs.text and "raw-token" not in logs.text

    all_logs = client.get("/api/patrol/operation-logs", params={"page": 1, "pageSize": 1}).json()
    assert all_logs["total"] == 2 and len(all_logs["items"]) == 1
    page2 = client.get("/api/patrol/operation-logs", params={"page": 2, "pageSize": 1}).json()
    assert len(page2["items"]) == 1
    assert client.get("/api/patrol/operation-logs", params={"action": "missing"}).json()["total"] == 0
