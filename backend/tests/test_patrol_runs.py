"""巡查任务（fake 标签页桥接）、本地加载同步与启动中断核对。"""
from __future__ import annotations

from datetime import datetime
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from erp.modules.online_products.models import OnlineProduct
from erp.modules.patrol import browser_worker, jobs, sync
from erp.modules.patrol.models import (
    PatrolKickItem, PatrolKickRun, PatrolMonitorTask, PatrolOperationLog, PatrolProduct,
    PatrolRun, PatrolRunItem, PatrolSnapshot,
)
from erp.modules.pricing.models import PricingConfig
from erp.modules.store.models import Store
from erp.shared.browser_tab_bridge import ERR_CAPTCHA, TabBridgeError, TabState
from erp.shared.security import encrypt_secret


def _store(db, store_id="shop-1", alias="店铺一", currency="CNY"):
    store = Store(store_id=store_id, alias=alias, currency=currency, auth_status="active",
                  client_id="client-1", api_key=encrypt_secret("secret-key"))
    db.add(store)
    db.flush()
    return store


def _product(db, store, **kw):
    data = {
        "store_pk": store.id, "store_id": store.store_id, "shop_name": store.alias,
        "care_status": "0", "patrol_status": "0", "patrol_staos": "0",
        "currency_code": store.currency, "filter": "IN_SALE",
    }
    data.update(kw)
    row = PatrolProduct(**data)
    db.add(row)
    db.flush()
    return row


class FakeBridge:
    def __init__(self, *, data=None, wait=None, open_error=None, wait_error=None, eval_error=None):
        self.data = data
        self.wait = wait
        self.open_error = open_error
        self.wait_error = wait_error
        self.eval_error = eval_error
        self.on_state = None
        self.opened = []
        self.focuses = []
        self.closed = []
        self.waits = []
        self.expressions = []

    def open_product_tab(self, *, url=None, sku=None, focus=False):
        if self.open_error:
            raise self.open_error
        target = url or f"https://www.ozon.ru/product/{sku}/"
        self.opened.append(target)
        self.focuses.append(focus)
        return SimpleNamespace(page_id=f"page-{len(self.opened)}", url=target)

    def wait_until_ready(self, page_id, *, expected_sku=None, cancel_event=None):
        self.waits.append((page_id, expected_sku))
        if self.wait_error:
            raise self.wait_error
        if self.wait:
            self.wait(self, page_id, cancel_event)

    def eval_json(self, page_id, expression):
        self.expressions.append(expression)
        if self.eval_error:
            raise self.eval_error
        value = self.data
        return value() if callable(value) else value

    def close_tab(self, page_id):
        self.closed.append(page_id)
        return True


class BridgeScript:
    def __init__(self, *bridges):
        self.bridges = list(bridges)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.bridges:
            return self.bridges.pop(0)
        return FakeBridge(data={"sellers": []})


def _inline(monkeypatch):
    def run(session, target, job_id):
        factory = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
        session.commit()
        target(factory, job_id)

    monkeypatch.setattr(jobs, "start_worker", run)


def _noop(monkeypatch):
    monkeypatch.setattr(jobs, "start_worker", lambda *args, **kwargs: None)


def _use_bridge(monkeypatch, *bridges):
    script = BridgeScript(*bridges)
    monkeypatch.setattr(browser_worker, "BRIDGE_FACTORY", script)
    return script


def _offers(sellers=None, own=None):
    return {"sellers": sellers or [], "own": own or {}}


def test_run_success_writes_back_snapshot_and_offers(api_env, db_session, monkeypatch):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    store = _store(db_session)
    product = _product(db_session, store, product_id="9001", sku="30101", offer_id="OFF-1",
                       name="Product One", patrol_number=None)
    db_session.add(PatrolKickItem(shop_id=store.id, user_shop_id=product.id, sku="30101",
                                  shop_name="店铺一", product_id="9001"))
    db_session.commit()
    _inline(monkeypatch)
    bridge = FakeBridge(data=_offers([
        {"sku": "30202", "name": "Other One", "price": "1 100 ₽",
         "logoImageUrl": "https://cdn1.ozonusercontent.com/logo.png?x=1",
         "productLink": "/product/30202/?from=modal"},
        {"sku": "30303", "name": "Other Two", "price": {"cardPrice": "1 400 ₽"}},
        {"sku": "30101", "name": "Self By Sku", "price": "900 ₽"},
        {"sku": "30404", "isSelf": True, "name": "Self Flag", "price": "800 ₽"},
    ], own={"cardPrice": "1 200 ₽", "sprice": "1 250 ₽", "originalPrice": "1 500 ₽"}))
    script = _use_bridge(monkeypatch, bridge)

    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product.id]})
    assert created.status_code == 202, created.text
    run_id = created.json()["runId"]
    assert created.json()["jobId"] == run_id
    assert script.calls == 1

    progress = client.get(f"/api/patrol/runs/{run_id}")
    assert progress.status_code == 200
    body = progress.json()
    assert body["id"] == run_id and body["status"] == "completed"
    assert body["total"] == 1 and body["processed"] == 1
    assert body["succeeded"] == 1 and body["failedCount"] == 0 and body["hijackedCount"] == 1
    assert body["percent"] == 100 and body["stage"] == "completed"
    assert body["verification"] is None and body["error"] is None
    assert body["message"] == "巡查完成"
    assert body["items"] == [{"productId": product.id, "sku": "30101", "status": "success", "error": None}]

    assert bridge.opened == ["https://www.ozon.ru/product/30101/"]
    assert bridge.focuses == [True]
    assert bridge.closed == ["page-1"]
    assert len(bridge.expressions) == 1
    expression = bridge.expressions[0]
    assert "/modal/otherOffersFromSellers?product_id=30101&sort=price&page_changed=true" in expression
    assert "__SKU__" not in expression

    db_session.expire_all()
    row = db_session.get(PatrolProduct, product.id)
    assert row.patrol_number == 2
    assert row.patrol_min == "1 100 ₽" and row.patrol_max == "1 400 ₽"
    assert row.patrol_min_value == 1100 and row.patrol_max_value == 1400
    assert row.patrol_staos == "2" and row.patrol_status == "2"
    assert row.created_patrol is not None
    assert row.card_price == "1 200 ₽" and row.sprice == "1 250 ₽" and row.original_price == "1 500 ₽"
    assert row.card_price_value == 1200
    kick = db_session.scalar(select(PatrolKickItem).where(PatrolKickItem.user_shop_id == product.id))
    assert kick.patrol_number == 2

    snapshot = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == product.id))
    assert snapshot.status == "success" and snapshot.competitor_count == 2
    assert snapshot.min_price == 1100 and snapshot.max_price == 1400
    assert snapshot.currency == "RUB" and snapshot.hijacked is True
    assert len(snapshot.sellers) == 2
    first = snapshot.sellers[0]
    assert first["name"] == "Other One" and first["price"] == "1 100 ₽"
    assert first["priceCny"] == 88.0
    assert first["logoImageUrl"] == "https://cdn1.ozonusercontent.com/logo.png"
    assert first["productLink"] == "https://www.ozon.ru/product/30202/"
    assert snapshot.sellers[1]["price"] == "1 400 ₽"
    assert snapshot.sellers[1]["priceCny"] == 112.0
    assert snapshot.sellers[1]["productLink"] == "https://www.ozon.ru/product/30303/"

    offers = client.get(f"/api/patrol/products/{product.id}/offers").json()
    assert offers["total"] == 2 and offers["items"] == snapshot.sellers
    detail = client.get(f"/api/patrol/products/{product.id}").json()
    assert detail["latestSnapshot"]["competitorCount"] == 2
    assert db_session.scalar(select(PatrolOperationLog).where(PatrolOperationLog.action == "run")) is not None


def test_run_failed_blocked_and_invalid_sku_are_honest(api_env, db_session, monkeypatch):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    store = _store(db_session)
    p_block = _product(db_session, store, product_id="9001", sku="30101", name="Blocked")
    p_parse = _product(db_session, store, product_id="9002", sku="30102", name="Parse")
    p_captcha = _product(db_session, store, product_id="9003", sku="30103", name="Captcha")
    p_bad = _product(db_session, store, product_id="9004", sku="BAD-SKU", name="BadSku")
    db_session.commit()
    _inline(monkeypatch)

    def run_one(product_id):
        response = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product_id]})
        assert response.status_code == 202, response.text
        return client.get(f"/api/patrol/runs/{response.json()['runId']}").json()

    bridge = FakeBridge(data={"http": 403})
    _use_bridge(monkeypatch, bridge)
    blocked = run_one(p_block.id)
    assert blocked["status"] == "failed" and blocked["succeeded"] == 0
    assert blocked["failedCount"] == 1 and blocked["hijackedCount"] == 0 and blocked["percent"] == 100
    assert blocked["items"][0]["status"] == "failed"
    assert blocked["items"][0]["error"] == "Ozon 拦截了报价查询"
    assert blocked["error"] == blocked["message"]
    assert "1 个商品巡查失败" in blocked["message"]
    assert bridge.closed == ["page-1"]
    db_session.expire_all()
    row = db_session.get(PatrolProduct, p_block.id)
    assert row.patrol_number is None and row.patrol_staos == "0" and row.patrol_status == "0"
    assert row.created_patrol is None
    snapshot = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == p_block.id))
    assert snapshot.status == "blocked" and snapshot.error == "Ozon 拦截了报价查询"
    assert snapshot.sellers is None and snapshot.hijacked is None

    bridge = FakeBridge(data={"widgetStates": {}})
    _use_bridge(monkeypatch, bridge)
    parsed = run_one(p_parse.id)
    assert parsed["status"] == "failed"
    assert parsed["items"][0]["error"] == "未取得有效的卖家报价数据，请核对页面结构"
    assert bridge.closed == ["page-1"]

    bridge = FakeBridge(data=_offers(), wait_error=TabBridgeError(ERR_CAPTCHA, "等待人工验证超时"))
    _use_bridge(monkeypatch, bridge)
    captcha = run_one(p_captcha.id)
    assert captcha["status"] == "failed"
    assert captcha["items"][0]["error"] == "等待人工验证超时"
    assert bridge.closed == ["page-1"]

    script = _use_bridge(monkeypatch)
    invalid = run_one(p_bad.id)
    assert invalid["status"] == "failed"
    assert invalid["items"][0]["error"] == "缺少有效的 Ozon SKU"
    assert script.calls == 0


def test_run_partial_and_waiting_verification(api_env, db_session, monkeypatch):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    store = _store(db_session)
    p1 = _product(db_session, store, product_id="9001", sku="30101", name="One")
    p2 = _product(db_session, store, product_id="9002", sku="30102", name="Two")
    db_session.commit()
    _inline(monkeypatch)

    _use_bridge(
        monkeypatch,
        FakeBridge(data=_offers([{"sku": "30202", "name": "Other", "price": "500 ₽"}])),
        FakeBridge(data={"http": 500}),
    )
    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [p1.id, p2.id]})
    assert created.status_code == 202, created.text
    partial = client.get(f"/api/patrol/runs/{created.json()['runId']}").json()
    assert partial["status"] == "partial"
    assert partial["total"] == 2 and partial["processed"] == 2
    assert partial["succeeded"] == 1 and partial["failedCount"] == 1 and partial["hijackedCount"] == 1
    assert partial["percent"] == 100
    assert [item["status"] for item in partial["items"]] == ["success", "failed"]
    assert partial["items"][1]["error"] == "Ozon 报价接口返回 HTTP 500"

    p3 = _product(db_session, store, product_id="9003", sku="30103", name="Three")
    db_session.commit()
    seen = {}
    factory = api_env["factory"]

    def wait(bridge, page_id, cancel_event):
        bridge.on_state(TabState.WAITING_HUMAN)
        with factory() as session:
            run = session.scalar(select(PatrolRun).where(PatrolRun.status.in_(jobs.ACTIVE)))
            seen["runId"] = run.id
            seen["progress"] = jobs.progress(session, run.id)
            seen["productStatus"] = session.get(PatrolProduct, p3.id).patrol_status
        bridge.on_state(TabState.READY)

    bridge = FakeBridge(data=_offers([{"sku": "30202", "name": "Other", "price": "500 ₽"}]), wait=wait)
    _use_bridge(monkeypatch, bridge)
    response = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [p3.id]})
    assert response.status_code == 202, response.text
    run_id = response.json()["runId"]
    assert seen["runId"] == run_id
    waiting = seen["progress"]
    assert waiting["status"] == "waiting_verification"
    assert waiting["stage"] == "waiting_verification"
    assert waiting["verification"] == {
        "needHuman": True, "reason": "antibot_challenge", "sku": "30103",
        "message": "请在浏览器标签页中完成 Ozon 验证", "tabUrl": "https://www.ozon.ru/product/30103/",
    }
    assert waiting["items"][0]["status"] == "waiting_verification"
    assert seen["productStatus"] == "1"
    final = client.get(f"/api/patrol/runs/{run_id}").json()
    assert final["status"] == "completed"
    assert final["verification"] is None and final["succeeded"] == 1
    assert bridge.closed == ["page-1"]


def test_run_validation_idempotency_and_cancel(api_env, db_session, monkeypatch):
    client = api_env["client"]
    store = _store(db_session)
    p1 = _product(db_session, store, product_id="9001", sku="30101", name="One")
    p2 = _product(db_session, store, product_id="9002", sku="30102", name="Two")
    db_session.commit()
    _noop(monkeypatch)

    assert client.post("/api/patrol/runs", json={"scope": "selected"}).status_code == 422
    assert client.post("/api/patrol/runs", json={"scope": "selected", "productIds": []}).status_code == 422
    assert client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [99999]}).status_code == 404
    assert client.post("/api/patrol/runs", json={"scope": "all", "driver": "playwright"}).status_code == 422

    first = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [p1.id]})
    assert first.status_code == 202, first.text
    run_id = first.json()["runId"]
    again = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [p1.id]})
    assert again.status_code == 202 and again.json()["runId"] == run_id

    queued = client.get(f"/api/patrol/runs/{run_id}").json()
    assert queued["status"] == "queued" and queued["total"] == 1 and queued["processed"] == 0
    assert queued["percent"] == 0 and queued["stage"] == "queued"
    assert queued["items"] == [{"productId": p1.id, "sku": "30101", "status": "pending", "error": None}]

    other = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [p2.id]})
    assert other.json()["runId"] != run_id
    whole = client.post("/api/patrol/runs", json={"scope": "all"})
    assert whole.status_code == 202 and whole.json()["runId"] not in (run_id, other.json()["runId"])

    cancel = client.post(f"/api/patrol/runs/{run_id}/cancel")
    assert cancel.status_code == 200 and cancel.json() == {"ok": True}
    cancelled = client.get(f"/api/patrol/runs/{run_id}").json()
    assert cancelled["status"] == "cancelled" and cancelled["processed"] == 1
    assert cancelled["percent"] == 100
    assert cancelled["message"] == "已停止，未完成的商品已跳过"
    assert cancelled["items"][0]["status"] == "skipped"
    assert cancelled["items"][0]["error"] == "已停止，未完成的商品已跳过"
    assert client.post(f"/api/patrol/runs/{run_id}/cancel").json() == {"ok": True}
    assert client.get("/api/patrol/runs/not-a-run").status_code == 404
    assert client.post("/api/patrol/runs/not-a-run/cancel").status_code == 404

    fresh = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [p1.id]})
    assert fresh.status_code == 202 and fresh.json()["runId"] != run_id


def test_run_cancel_while_waiting_verification(api_env, db_session, monkeypatch):
    client = api_env["client"]
    store = _store(db_session)
    product = _product(db_session, store, product_id="9001", sku="30101", name="One")
    db_session.commit()
    _inline(monkeypatch)
    factory = api_env["factory"]

    def wait(bridge, page_id, cancel_event):
        bridge.on_state(TabState.WAITING_HUMAN)
        with factory() as session:
            run = session.scalar(select(PatrolRun).where(PatrolRun.status.in_(jobs.ACTIVE)))
            jobs.cancel(session, run.id)
            session.commit()

    bridge = FakeBridge(data=_offers(), wait=wait)
    _use_bridge(monkeypatch, bridge)
    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product.id]})
    assert created.status_code == 202, created.text
    result = client.get(f"/api/patrol/runs/{created.json()['runId']}").json()
    assert result["status"] == "cancelled"
    assert result["processed"] == 1 and result["percent"] == 100
    assert result["verification"] is None
    assert result["items"][0]["status"] == "skipped"
    assert bridge.expressions == []
    assert bridge.closed == ["page-1"]
    db_session.expire_all()
    assert db_session.get(PatrolProduct, product.id).patrol_status == "0"


def test_run_real_web_seller_list_shape_parses_offers(api_env, db_session, monkeypatch):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    store = _store(db_session)
    product = _product(db_session, store, product_id="9001", sku="6773622090", name="Real Shape")
    db_session.add(PatrolKickItem(shop_id=store.id, user_shop_id=product.id, sku="6773622090",
                                  shop_name="店铺一", product_id="9001"))
    db_session.commit()
    _inline(monkeypatch)
    sellers = [
        {"name": "Shop A", "price": "1 234 ₽", "sku": "30202",
         "logoImageUrl": "https://cdn1.ozonusercontent.com/a.png?x=1",
         "content": "1 шт.", "reviewsCount": 12, "totalScore": 4.8,
         "productLink": "/product/30202/?from=modal"},
        {"name": "Shop B", "price": "2 345 ₽", "sku": "30303",
         "logoImageUrl": "https://cdn1.ozonusercontent.com/b.png",
         "content": "2 шт.", "reviewsCount": 3, "totalScore": 4.5,
         "productLink": "/product/30303/"},
    ]
    bridge = FakeBridge(data={
        "widgetStates": {"webSellerList-3121879-default-1": json.dumps({"sellers": sellers})},
        "own": {"cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽"},
    })
    _use_bridge(monkeypatch, bridge)

    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product.id]})
    assert created.status_code == 202, created.text
    body = client.get(f"/api/patrol/runs/{created.json()['runId']}").json()
    assert body["status"] == "completed"
    assert body["succeeded"] == 1 and body["failedCount"] == 0 and body["hijackedCount"] == 1
    assert bridge.focuses == [True]
    assert bridge.closed == ["page-1"]

    db_session.expire_all()
    row = db_session.get(PatrolProduct, product.id)
    assert row.patrol_number == 2
    assert row.patrol_min == "1 234 ₽" and row.patrol_max == "2 345 ₽"
    assert row.patrol_min_value == 1234 and row.patrol_max_value == 2345
    assert row.patrol_staos == "2" and row.patrol_status == "2"
    assert row.card_price == "3 000 ₽" and row.sprice == "3 100 ₽" and row.original_price == "3 500 ₽"
    snapshot = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == product.id))
    assert snapshot.status == "success" and snapshot.competitor_count == 2
    assert snapshot.min_price == 1234 and snapshot.max_price == 2345 and snapshot.hijacked is True
    assert [s["name"] for s in snapshot.sellers] == ["Shop A", "Shop B"]
    assert [s["price"] for s in snapshot.sellers] == ["1 234 ₽", "2 345 ₽"]
    assert snapshot.sellers[0]["priceCny"] == 98.72
    assert snapshot.sellers[1]["priceCny"] == 187.6
    assert snapshot.sellers[0]["logoImageUrl"] == "https://cdn1.ozonusercontent.com/a.png"
    assert snapshot.sellers[0]["productLink"] == "https://www.ozon.ru/product/30202/"
    assert snapshot.sellers[0]["reviewsCount"] == 12 and snapshot.sellers[0]["totalScore"] == 4.8


def test_run_web_seller_list_empty_means_zero_competitors(api_env, db_session, monkeypatch):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    store = _store(db_session)
    product = _product(db_session, store, product_id="9001", sku="30101", name="No Competitors")
    db_session.commit()
    _inline(monkeypatch)
    bridge = FakeBridge(data={
        "widgetStates": {"webSellerList-3121879-default-1": json.dumps({"sellers": []})},
        "own": {},
    })
    _use_bridge(monkeypatch, bridge)

    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product.id]})
    assert created.status_code == 202, created.text
    body = client.get(f"/api/patrol/runs/{created.json()['runId']}").json()
    assert body["status"] == "completed"
    assert body["succeeded"] == 1 and body["failedCount"] == 0 and body["hijackedCount"] == 0
    db_session.expire_all()
    row = db_session.get(PatrolProduct, product.id)
    assert row.patrol_number == 0 and row.patrol_min is None and row.patrol_max is None
    assert row.patrol_staos == "1" and row.patrol_status == "2"
    snapshot = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == product.id))
    assert snapshot.status == "success" and snapshot.competitor_count == 0
    assert snapshot.hijacked is False and snapshot.sellers == []


def test_parse_supports_dict_widget_and_price_unwrapping():
    parsed = browser_worker.parse({
        "widgetStates": {"webSellerList-1-default-1": {
            "sellers": [{"name": "Dict Shop", "sku": "30202", "price": {"cardPrice": {"price": "1 234 ₽"}}}],
        }},
    }, "30101", 12.5)
    assert parsed["status"] == "success"
    assert parsed["sellers"][0]["name"] == "Dict Shop"
    assert parsed["sellers"][0]["price"] == "1 234 ₽"
    assert parsed["sellers"][0]["priceCny"] == 98.72

    nested_text = browser_worker.parse({
        "widgetStates": {"webSellerList-1-default-1": json.dumps({"sellers": [
            {"name": "Text Shop", "sku": "30203", "price": {"price": {"text": "2 000 ₽"}}},
        ]})},
    }, "30101", 12.5)
    assert nested_text["sellers"][0]["price"] == "2 000 ₽"
    assert nested_text["sellers"][0]["priceCny"] == 160.0

    with pytest.raises(ValueError, match="报价字段不完整"):
        browser_worker.parse({
            "widgetStates": {"webSellerList-1-default-1": json.dumps({"sellers": [
                {"name": "Deep Shop", "sku": "30204", "price": {"cardPrice": {"deep": {"x": "1 ₽"}}}},
            ]})},
        }, "30101", 12.5)


def test_parse_missing_seller_list_still_fails_honestly():
    with pytest.raises(ValueError, match="缺少其他卖家报价组件"):
        browser_worker.parse({"widgetStates": {"webPrice-1-default-1": json.dumps({"cardPrice": "1 000 ₽"})}}, "30101", 12.5)
    with pytest.raises(ValueError, match="缺少其他卖家报价组件"):
        browser_worker.parse({"widgetStates": {"webSellerList-1-default-1": "not-json"}}, "30101", 12.5)
    legacy = browser_worker.parse({"widgetStates": {"otherOffersFromSellers-1": json.dumps({"sellers": [
        {"name": "Legacy", "sku": "30202", "price": "500 ₽"}]})}}, "30101", 10)
    assert legacy["status"] == "success" and legacy["sellers"][0]["priceCny"] == 50.0


def _online(db, store, **kw):
    data = {
        "store_id": store.id, "store": store.alias, "ozon_product_id": "9001", "product_id": "9001",
        "ozon_offer_id": "OFF-1", "sku": "OLD-SKU", "sku_id": "30101", "title": "Product",
        "status": "onsale", "price": 99.0, "original_price": 120.0,
        "price_detail": {"currency": "CNY", "salePrice": 99.0, "oldPrice": 120.0, "minPrice": 80.0},
    }
    data.update(kw)
    row = OnlineProduct(**data)
    db.add(row)
    db.flush()
    return row


def test_load_from_local_online_products_and_monitor(api_env, db_session, monkeypatch):
    client = api_env["client"]
    store = _store(db_session)
    op1 = _online(db_session, store, ozon_product_id="9001", product_id="9001", ozon_offer_id="OFF-1",
                  sku_id="30101", title="  Product   One  ", image="https://img/1.jpg", merge_no="M-1")
    op2 = _online(db_session, store, ozon_product_id="9002", product_id="9002", ozon_offer_id="OFF-2",
                  sku_id="30102", title="Product Two", status="ready",
                  price_detail={"currency": "CNY", "salePrice": 50.0})
    op3 = _online(db_session, store, ozon_product_id="9003", product_id="9003", ozon_offer_id="OFF-3",
                  sku_id="30103", title="Auto Archive", status="archived",
                  status_snapshot={"isAutoArchived": True}, price_detail=None)
    op4 = _online(db_session, store, ozon_product_id="9004", product_id="9004", ozon_offer_id="OFF-4",
                  sku_id="30104", title="Ozon Status Sale", status="reviewing", ozon_status="IN_SALE",
                  price_detail=None)
    op5 = _online(db_session, store, ozon_product_id="9005", product_id="9005", ozon_offer_id="OFF-5",
                  sku_id="30105", title="Rejected", status="rejected", price_detail=None)
    op6 = _online(db_session, store, ozon_product_id="9006", product_id="9006", ozon_offer_id="OFF-6",
                  sku_id="30106", title="Offline", status="offline", price_detail=None)
    db_session.commit()
    _inline(monkeypatch)

    started = client.post("/api/patrol/products/load", json={"shopIds": [store.id], "filter": "ALL"})
    assert started.status_code == 202, started.text
    job_id = started.json()["jobId"]
    progress = client.get(f"/api/patrol/load/{job_id}")
    assert progress.status_code == 200
    assert progress.json() == {
        "id": job_id, "status": "completed", "total": 6, "processed": 6,
        "error": None, "message": "加载完成",
    }

    listing = client.get("/api/patrol/products", params={"shopId": store.id, "pageSize": 50}).json()
    assert listing["total"] == 6
    by_product = {row["productId"]: row for row in listing["items"]}
    first = by_product["9001"]
    assert first["sku"] == "30101" and first["offerId"] == "OFF-1"
    assert first["name"] == "Product One" and first["filter"] == "IN_SALE"
    assert first["image"] == "https://img/1.jpg" and first["xh"] == "M-1"
    assert first["price"] == 99.0 and first["oldPrice"] == 120.0 and first["minPrice"] == 80.0
    assert first["currencyCode"] == "CNY" and first["shopName"] == "店铺一"
    assert first["patrolStatus"] == "0" and first["careStatus"] == "0" and first["patrolNumber"] is None
    assert by_product["9002"]["filter"] == "TO_SUPPLY"
    assert by_product["9003"]["filter"] == "MANUAL_ARCHIVED"
    assert by_product["9004"]["filter"] == "IN_SALE"
    assert by_product["9005"]["filter"] == "VALIDATION_STATE_FAIL"
    assert by_product["9006"]["filter"] == "REMOVED_FROM_SALE"

    tasks = client.get("/api/patrol/monitor/tasks", params={"taskTypes": "SYNC"}).json()
    assert tasks["total"] == 1
    task = tasks["rows"][0]
    assert task["taskType"] == "SYNC" and task["status"] == 1
    assert task["totalCount"] == 6 and task["completedCount"] == 6
    assert task["shopId"] == store.id and task["shopName"] == "店铺一"
    assert client.get("/api/patrol/monitor/running/count", params={"taskTypes": "SYNC"}).json() == {"count": 0}

    db_session.expire_all()
    patrol = db_session.scalar(select(PatrolProduct).where(PatrolProduct.product_id == "9001"))
    patrol.care_status = "1"
    patrol.patrol_status = "2"
    db_session.commit()
    second = client.post("/api/patrol/products/load", json={"shopIds": [store.id], "filter": "ALL"})
    assert second.status_code == 202
    assert client.get(f"/api/patrol/load/{second.json()['jobId']}").json()["status"] == "completed"
    db_session.expire_all()
    rows = list(db_session.scalars(select(PatrolProduct).where(PatrolProduct.store_pk == store.id)))
    assert len(rows) == 6
    kept = next(row for row in rows if row.product_id == "9001")
    assert kept.id == patrol.id and kept.care_status == "1" and kept.patrol_status == "2"

    sale = client.post("/api/patrol/products/load", json={"shopIds": [store.id], "filter": "IN_SALE"})
    assert sale.status_code == 202
    sale_progress = client.get(f"/api/patrol/load/{sale.json()['jobId']}").json()
    assert sale_progress["status"] == "completed" and sale_progress["total"] == 2

    _noop(monkeypatch)
    active = client.post("/api/patrol/products/load", json={"shopIds": [store.id], "filter": "TO_SUPPLY"})
    assert active.status_code == 202
    active_again = client.post("/api/patrol/products/load", json={"shopIds": [store.id], "filter": "TO_SUPPLY"})
    assert active_again.json()["jobId"] == active.json()["jobId"]
    other = client.post("/api/patrol/products/load", json={"shopIds": [store.id], "filter": "ARCHIVED"})
    assert other.json()["jobId"] != active.json()["jobId"]
    assert client.post("/api/patrol/products/load", json={"shopIds": [99999]}).status_code == 404
    assert client.get("/api/patrol/load/not-a-job").status_code == 404

    _inline(monkeypatch)
    monkeypatch.setattr(sync, "_merge", lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("boom")))
    failed = client.post("/api/patrol/products/load", json={"shopIds": [store.id], "filter": "MANUAL_ARCHIVED"})
    assert failed.status_code == 202
    failed_progress = client.get(f"/api/patrol/load/{failed.json()['jobId']}").json()
    assert failed_progress["status"] == "failed"
    assert "加载本地在线商品失败" in failed_progress["error"]
    failed_tasks = client.get("/api/patrol/monitor/tasks", params={"taskTypes": "SYNC", "status": "3"}).json()
    assert failed_tasks["total"] == 1
    assert failed_tasks["rows"][0]["errorMsg"] == failed_progress["error"]
    assert failed_tasks["counts"]["failed"] == 1


def test_mark_interrupted_reconciles_stale_state(api_env, db_session, monkeypatch):
    factory = api_env["factory"]
    store = _store(db_session)
    p1 = _product(db_session, store, product_id="9001", sku="30101", name="One", patrol_status="0")
    p2 = _product(db_session, store, product_id="9002", sku="30102", name="Two", patrol_status="1",
                  created_patrol=datetime(2026, 1, 1, 0, 0, 0))
    p3 = _product(db_session, store, product_id="9003", sku="30103", name="Three", patrol_status="1")
    run = PatrolRun(scope="selected", driver="browser_tab", total=3, status="running", stage="fetching",
                    processed=0, idempotency_key="active-key", verification={"needHuman": True})
    db_session.add(run)
    db_session.flush()
    db_session.add_all([
        PatrolRunItem(run_id=run.id, product_id=p1.id, sku="30101", status="pending"),
        PatrolRunItem(run_id=run.id, product_id=p2.id, sku="30102", status="fetching"),
        PatrolRunItem(run_id=run.id, product_id=p3.id, sku="30103", status="waiting_verification"),
    ])
    kick_run = PatrolKickRun(status="running", total=1, done=0)
    db_session.add(kick_run)
    task = PatrolMonitorTask(task_type="SYNC", status=0, total_count=2, completed_count=1,
                             active_key="sync-active")
    db_session.add(task)
    db_session.add(PatrolOperationLog(action="price", status="running", message="in flight"))
    db_session.commit()

    count = jobs.mark_interrupted(factory)
    assert count == 3
    db_session.expire_all()
    row = db_session.get(PatrolRun, run.id)
    assert row.status == "interrupted" and row.stage == "interrupted"
    assert row.message == "服务重启，任务已中断，请核对结果"
    assert row.error == row.message and row.finished_at is not None
    assert row.verification is None and row.idempotency_key is None
    assert row.processed == row.total == 3
    items = {item.product_id: item for item in db_session.scalars(
        select(PatrolRunItem).where(PatrolRunItem.run_id == run.id))}
    assert all(item.status == "skipped" and item.error == row.message for item in items.values())
    assert db_session.get(PatrolProduct, p1.id).patrol_status == "0"
    assert db_session.get(PatrolProduct, p2.id).patrol_status == "2"
    assert db_session.get(PatrolProduct, p3.id).patrol_status == "0"
    assert db_session.get(PatrolKickRun, kick_run.id).status == "interrupted"
    assert db_session.get(PatrolKickRun, kick_run.id).finished_at is not None
    task = db_session.get(PatrolMonitorTask, task.id)
    assert task.status == 3 and task.active_key is None and task.error_msg == row.message
    log = db_session.scalar(select(PatrolOperationLog).where(PatrolOperationLog.action == "price"))
    assert log.status == "interrupted" and log.message == row.message
    assert jobs.mark_interrupted(factory) == 0

    from erp import main as erp_main
    from erp.core import database as core_database

    calls = []
    monkeypatch.setattr(jobs, "mark_interrupted", lambda f: calls.append(f) or 2)
    monkeypatch.setattr(core_database, "session_factory", lambda url=None: factory)
    erp_main._reconcile_patrol_jobs()
    assert calls == [factory]
    monkeypatch.setattr(jobs, "mark_interrupted", lambda f: (_ for _ in ()).throw(RuntimeError("no table")))
    erp_main._reconcile_patrol_jobs()
