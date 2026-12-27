"""巡查任务（fake Camoufox 页面/fetcher）、本地加载同步与启动中断核对。"""
from __future__ import annotations

from datetime import datetime
import json
import logging
import sys
import threading
import time
import types
from types import SimpleNamespace
from urllib.parse import urlsplit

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
from erp.shared import ozon_enricher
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


class FakeFetcher:
    """测试用报价抓取会话：记录调用并返回预设结果，可注入等待/取消回调。"""

    def __init__(self, results=None, default=None, wait=None):
        self.results = dict(results or {})
        self.default = default if default is not None else {
            "status": "success", "sellers": [], "own": {},
        }
        self.wait = wait
        self.calls = []
        self.closed = 0

    def inspect_sku(self, sku, rate, notify, cancel):
        self.calls.append((sku, rate))
        if self.wait is not None:
            self.wait(self, sku, notify, cancel)
        if cancel is not None and cancel.is_set():
            return {"status": "skipped"}
        value = self.results.get(sku, self.default)
        if callable(value):
            return value(sku, rate, notify, cancel)
        return value

    def close(self):
        self.closed += 1


class FetcherScript:
    def __init__(self, *fetchers):
        self.fetchers = list(fetchers)
        self.opened = 0

    def __call__(self):
        self.opened += 1
        if self.fetchers:
            return self.fetchers.pop(0)
        return FakeFetcher()


def _inline(monkeypatch):
    def run(session, target, job_id):
        factory = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
        session.commit()
        target(factory, job_id)

    monkeypatch.setattr(jobs, "start_worker", run)


def _noop(monkeypatch):
    monkeypatch.setattr(jobs, "start_worker", lambda *args, **kwargs: None)


def _use_fetcher(monkeypatch, *fetchers):
    script = FetcherScript(*fetchers)
    monkeypatch.setattr(browser_worker, "FETCHER_FACTORY", script)
    return script


def _offers(sellers=None, own=None):
    return {"sellers": sellers or [], "own": own or {}}


def _parse_offers(sku, sellers=None, own=None, rate=12.5):
    return browser_worker.parse(_offers(sellers, own), sku, rate)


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
    result = _parse_offers("30101", [
        {"sku": "30202", "name": "Other One", "price": "1 100 ₽",
         "logoImageUrl": "https://cdn1.ozonusercontent.com/logo.png?x=1",
         "productLink": "/product/30202/?from=modal"},
        {"sku": "30303", "name": "Other Two", "price": {"cardPrice": "1 400 ₽"}},
        {"sku": "30101", "name": "Self By Sku", "price": "900 ₽"},
        {"sku": "30404", "isSelf": True, "name": "Self Flag", "price": "800 ₽"},
    ], own={"cardPrice": "1 200 ₽", "sprice": "1 250 ₽", "originalPrice": "1 500 ₽"})
    fetcher = FakeFetcher(results={"30101": result})
    script = _use_fetcher(monkeypatch, fetcher)

    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product.id]})
    assert created.status_code == 202, created.text
    run_id = created.json()["runId"]
    assert created.json()["jobId"] == run_id
    assert script.opened == 1
    assert fetcher.calls == [("30101", 12.5)]
    assert fetcher.closed == 1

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

    fetcher = FakeFetcher(results={"30101": {"status": "blocked", "error": "Ozon 拦截了报价查询"}})
    _use_fetcher(monkeypatch, fetcher)
    blocked = run_one(p_block.id)
    assert blocked["status"] == "failed" and blocked["succeeded"] == 0
    assert blocked["failedCount"] == 1 and blocked["hijackedCount"] == 0 and blocked["percent"] == 100
    assert blocked["items"][0]["status"] == "failed"
    assert blocked["items"][0]["error"] == "Ozon 拦截了报价查询"
    assert blocked["error"] == blocked["message"]
    assert "1 个商品巡查失败" in blocked["message"]
    assert fetcher.closed == 1
    db_session.expire_all()
    row = db_session.get(PatrolProduct, p_block.id)
    assert row.patrol_number is None and row.patrol_staos == "0" and row.patrol_status == "0"
    assert row.created_patrol is None
    snapshot = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == p_block.id))
    assert snapshot.status == "blocked" and snapshot.error == "Ozon 拦截了报价查询"
    assert snapshot.sellers is None and snapshot.hijacked is None

    fetcher = FakeFetcher(results={
        "30102": {"status": "failed", "error": "未取得有效的卖家报价数据，请核对页面结构"},
    })
    _use_fetcher(monkeypatch, fetcher)
    parsed = run_one(p_parse.id)
    assert parsed["status"] == "failed"
    assert parsed["items"][0]["error"] == "未取得有效的卖家报价数据，请核对页面结构"
    assert fetcher.closed == 1

    fetcher = FakeFetcher(results={"30103": {"status": "blocked", "error": "等待人工验证超时"}})
    _use_fetcher(monkeypatch, fetcher)
    captcha = run_one(p_captcha.id)
    assert captcha["status"] == "failed"
    assert captcha["items"][0]["error"] == "等待人工验证超时"
    assert fetcher.closed == 1

    # 使用真实 PatrolQuoteFetcher 入口验证 SKU 校验在读页面/启动浏览器之前失败。
    monkeypatch.setattr(browser_worker, "FETCHER_FACTORY", browser_worker.PatrolQuoteFetcher)
    monkeypatch.setattr(browser_worker, "_resolve_camoufox_executable", lambda: None)
    invalid = run_one(p_bad.id)
    assert invalid["status"] == "failed"
    assert invalid["items"][0]["error"] == "缺少有效的 Ozon SKU"


def test_run_partial_and_waiting_verification(api_env, db_session, monkeypatch):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    store = _store(db_session)
    p1 = _product(db_session, store, product_id="9001", sku="30101", name="One")
    p2 = _product(db_session, store, product_id="9002", sku="30102", name="Two")
    db_session.commit()
    _inline(monkeypatch)

    fetcher = FakeFetcher(results={
        "30101": _parse_offers("30101", [{"sku": "30202", "name": "Other", "price": "500 ₽"}]),
        "30102": browser_worker.parse({"http": 500}, "30102", 12.5),
    })
    script = _use_fetcher(monkeypatch, fetcher)
    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [p1.id, p2.id]})
    assert created.status_code == 202, created.text
    partial = client.get(f"/api/patrol/runs/{created.json()['runId']}").json()
    assert partial["status"] == "partial"
    assert partial["total"] == 2 and partial["processed"] == 2
    assert partial["succeeded"] == 1 and partial["failedCount"] == 1 and partial["hijackedCount"] == 1
    assert partial["percent"] == 100
    assert [item["status"] for item in partial["items"]] == ["success", "failed"]
    assert partial["items"][1]["error"] == "Ozon 报价接口返回 HTTP 500"
    # 一次巡查 run 只打开一次 fetcher/Camoufox 会话，逐 SKU 复用并在结束后关闭。
    assert script.opened == 1
    assert fetcher.calls == [("30101", 12.5), ("30102", 12.5)]
    assert fetcher.closed == 1

    p3 = _product(db_session, store, product_id="9003", sku="30103", name="Three")
    db_session.commit()
    seen = {}
    factory = api_env["factory"]

    def wait(session_fetcher, sku, notify, cancel):
        notify({
            "needHuman": True, "reason": "antibot_challenge", "sku": sku,
            "message": browser_worker.HUMAN_VERIFY_MESSAGE,
            "tabUrl": f"https://www.ozon.ru/product/{sku}/",
        })
        with factory() as session:
            run = session.scalar(select(PatrolRun).where(PatrolRun.status.in_(jobs.ACTIVE)))
            seen["runId"] = run.id
            seen["progress"] = jobs.progress(session, run.id)
            seen["productStatus"] = session.get(PatrolProduct, p3.id).patrol_status
        notify(None)

    fetcher = FakeFetcher(results={
        "30103": _parse_offers("30103", [{"sku": "30202", "name": "Other", "price": "500 ₽"}]),
    }, wait=wait)
    script = _use_fetcher(monkeypatch, fetcher)
    response = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [p3.id]})
    assert response.status_code == 202, response.text
    run_id = response.json()["runId"]
    assert seen["runId"] == run_id
    waiting = seen["progress"]
    assert waiting["status"] == "waiting_verification"
    assert waiting["stage"] == "waiting_verification"
    assert waiting["verification"] == {
        "needHuman": True, "reason": "antibot_challenge", "sku": "30103",
        "message": "请在 ERP 独立浏览器（Camoufox）中完成 Ozon 验证",
        "tabUrl": "https://www.ozon.ru/product/30103/",
    }
    assert waiting["items"][0]["status"] == "waiting_verification"
    assert seen["productStatus"] == "1"
    final = client.get(f"/api/patrol/runs/{run_id}").json()
    assert final["status"] == "completed"
    assert final["verification"] is None and final["succeeded"] == 1
    assert script.opened == 1 and fetcher.closed == 1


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

    def wait(session_fetcher, sku, notify, cancel):
        notify({
            "needHuman": True, "reason": "antibot_challenge", "sku": sku,
            "message": browser_worker.HUMAN_VERIFY_MESSAGE,
            "tabUrl": f"https://www.ozon.ru/product/{sku}/",
        })
        with factory() as session:
            run = session.scalar(select(PatrolRun).where(PatrolRun.status.in_(jobs.ACTIVE)))
            jobs.cancel(session, run.id)
            session.commit()

    fetcher = FakeFetcher(wait=wait)
    script = _use_fetcher(monkeypatch, fetcher)
    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product.id]})
    assert created.status_code == 202, created.text
    result = client.get(f"/api/patrol/runs/{created.json()['runId']}").json()
    assert result["status"] == "cancelled"
    assert result["processed"] == 1 and result["percent"] == 100
    assert result["verification"] is None
    assert result["items"][0]["status"] == "skipped"
    assert script.opened == 1 and fetcher.closed == 1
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
    result = browser_worker.parse({
        "widgetStates": {"webSellerList-3121879-default-1": json.dumps({"sellers": sellers})},
        "own": {"cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽"},
    }, "6773622090", 12.5)
    fetcher = FakeFetcher(results={"6773622090": result})
    _use_fetcher(monkeypatch, fetcher)

    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product.id]})
    assert created.status_code == 202, created.text
    body = client.get(f"/api/patrol/runs/{created.json()['runId']}").json()
    assert body["status"] == "completed"
    assert body["succeeded"] == 1 and body["failedCount"] == 0 and body["hijackedCount"] == 1
    assert fetcher.closed == 1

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
    result = browser_worker.parse({
        "widgetStates": {"webSellerList-3121879-default-1": json.dumps({"sellers": []})},
        "own": {},
    }, "30101", 12.5)
    fetcher = FakeFetcher(results={"30101": result})
    _use_fetcher(monkeypatch, fetcher)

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


# ---------------------------------------------------------------------------
# Camoufox 独立浏览器报价抓取（fake Camoufox page / session）
# ---------------------------------------------------------------------------
def _probe_state(
    href,
    *,
    title="Товар купить на OZON",
    ready="complete",
    state_nodes=40,
    body_len=600,
    product_markers=True,
    challenge=False,
    sold_out=False,
    product_id="",
):
    return {
        "href": href,
        "title": title,
        "path": urlsplit(href).path,
        "readyState": ready,
        "stateNodeCount": state_nodes,
        "bodyTextLength": body_len,
        "bodyHead": "",
        "productMarkers": product_markers,
        "challengeMarkers": challenge,
        "soldOut": sold_out,
        "productIdQuery": product_id,
    }


class FakeCamoufoxPage:
    """按脚本类型分派的 Camoufox page 替身：探测、state 节点计数与报价 fetch。"""

    def __init__(self, *, goto_react=None, probe_react=None, quote_react=None,
                 widget_count=12, goto_error=None):
        self.url = "about:blank"
        self._title = ""
        self.goto_calls = []
        self.probe_calls = []
        self.quote_scripts = []
        self.widget_count = widget_count
        self.goto_error = goto_error
        self._goto_react = goto_react
        self._probe_react = probe_react
        self._quote_react = quote_react

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_calls.append({"url": url, "wait_until": wait_until, "timeout": timeout})
        if self.goto_error is not None:
            raise self.goto_error
        self.url = url
        self._title = "Товар купить на OZON"
        if self._goto_react is not None:
            self._goto_react(self, url)
        return None

    def wait_for_timeout(self, ms):
        return None

    def title(self):
        return self._title

    def evaluate(self, script):
        if "stateNodeCount" in script and "soldOut" in script:
            if self._probe_react is not None:
                state = self._probe_react(self)
            else:
                state = _probe_state(self.url, title=self._title)
            state = dict(state)
            state.setdefault("href", self.url)
            state.setdefault("title", self._title)
            self.probe_calls.append(state)
            self.url = state.get("href") or self.url
            self._title = state.get("title") or self._title
            return json.dumps(state, ensure_ascii=False)
        if "querySelectorAll" in script:
            return self.widget_count
        if "otherOffersFromSellers" in script:
            self.quote_scripts.append(script)
            result = self._quote_react(self, script) if callable(self._quote_react) else self._quote_react
            if isinstance(result, BaseException):
                raise result
            return result
        raise AssertionError(f"unexpected page.evaluate script: {script[:120]}")


def _install_fake_camoufox(monkeypatch, page):
    managers = []

    class FakeBrowser:
        def __init__(self, kwargs):
            self.kwargs = kwargs
            self.pages = []

        def new_page(self):
            self.pages.append(page)
            return page

    class FakeCamoufox:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.browser = FakeBrowser(kwargs)
            self.entered = 0
            self.exited = 0
            managers.append(self)

        def __enter__(self):
            self.entered += 1
            return self.browser

        def __exit__(self, *exc):
            self.exited += 1
            return False

    fake_sync_api = types.ModuleType("camoufox.sync_api")
    fake_sync_api.Camoufox = FakeCamoufox
    fake_pkg = types.ModuleType("camoufox")
    fake_pkg.__path__ = []
    fake_pkg.DefaultAddons = SimpleNamespace(UBO="ubo")
    fake_pkg.sync_api = fake_sync_api
    monkeypatch.setitem(sys.modules, "camoufox", fake_pkg)
    monkeypatch.setitem(sys.modules, "camoufox.sync_api", fake_sync_api)
    monkeypatch.setattr(browser_worker, "_resolve_camoufox_executable", lambda: "C:/fake/camoufox.exe")
    return managers


def _fetcher(**kwargs):
    options = {
        "ready_timeout": 0.05,
        "human_timeout": 0.05,
        "goto_timeout": 5.0,
        "poll_interval": 0.002,
    }
    options.update(kwargs)
    return browser_worker.PatrolQuoteFetcher(**options)


def _inspect_with_fetcher(sku, *, rate=12.5, notify=None, cancel=None, **options):
    fetcher = _fetcher(**options)
    try:
        return fetcher.inspect_sku(
            sku, rate, notify, cancel if cancel is not None else threading.Event()
        )
    finally:
        fetcher.close()


def _patrol_logs(caplog, min_level=logging.WARNING):
    return [
        rec.getMessage() for rec in caplog.records
        if rec.name == "erp.patrol.browser_worker" and rec.levelno >= min_level
    ]


def test_camoufox_session_success_with_290_offers(monkeypatch, caplog):
    sellers = [
        {"name": f"Shop {i}", "sku": str(40000 + i),
         "price": {"cardPrice": {"price": f"{1000 + i:,}".replace(",", " ") + " ₽"}}}
        for i in range(290)
    ]
    quote_data = {
        "widgetStates": {
            "webSellerList-3121879-default-1": json.dumps({"sellers": sellers}, ensure_ascii=False),
        },
        "own": {"cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽"},
    }
    page = FakeCamoufoxPage(quote_react=lambda p, s: quote_data)
    managers = _install_fake_camoufox(monkeypatch, page)
    notifications = []
    with caplog.at_level(logging.INFO, logger="erp.patrol.browser_worker"):
        result = browser_worker.inspect_sku(
            "6773622090", 12.5, notifications.append, threading.Event()
        )

    assert result["status"] == "success"
    assert len(result["sellers"]) == 290
    assert result["sellers"][0]["name"] == "Shop 0"
    assert result["sellers"][0]["price"] == "1 000 ₽"
    assert result["sellers"][289]["price"] == "1 289 ₽"
    assert result["own"] == {
        "cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽",
    }
    assert page.goto_calls == [{
        "url": "https://www.ozon.ru/product/6773622090/",
        "wait_until": "domcontentloaded",
        "timeout": 35000,
    }]
    assert len(page.quote_scripts) == 1
    assert "/modal/otherOffersFromSellers?product_id=6773622090&sort=price&page_changed=true" in page.quote_scripts[0]
    assert "__SKU__" not in page.quote_scripts[0]
    assert len(managers) == 1 and managers[0].entered == 1 and managers[0].exited == 1
    assert managers[0].kwargs["executable_path"] == "C:/fake/camoufox.exe"
    assert managers[0].kwargs["headless"] is False
    assert managers[0].kwargs["humanize"] is True
    assert managers[0].kwargs["ff_version"] == 135
    assert managers[0].kwargs["locale"] == "ru-RU"
    assert managers[0].kwargs["os"] == "windows"
    assert managers[0].kwargs["window"] == (1280, 900)
    assert managers[0].kwargs["exclude_addons"] == ["ubo"]
    assert notifications == []
    assert any("6773622090" in m and "290 条跟卖" in m for m in _patrol_logs(caplog, logging.INFO))
    # 会话结束后应释放与智选采集共用的 Camoufox 全局锁。
    assert ozon_enricher._LOCK.acquire(timeout=0.1)
    ozon_enricher._LOCK.release()


def test_fetcher_empty_sellers_is_success_zero_competitors(monkeypatch):
    quote_data = {
        "widgetStates": {"webSellerList-1-default-1": json.dumps({"sellers": []})},
        "own": {},
    }
    page = FakeCamoufoxPage(quote_react=lambda p, s: quote_data)
    managers = _install_fake_camoufox(monkeypatch, page)
    result = browser_worker.inspect_sku("30101", 12.5, None, threading.Event())
    assert result == {"status": "success", "sellers": [], "own": {}}
    assert len(managers) == 1 and managers[0].exited == 1


def test_fetcher_success_when_pdp_url_keeps_rr_query(monkeypatch):
    """Camoufox 过盾后 PDP URL 可能保留 ?__rr=1&abt_att=1，正常商品页仍应抓取成功。"""
    sellers = [{"name": "Shop A", "sku": "30202", "price": "1 234 ₽"}]
    quote_data = {
        "widgetStates": {"webSellerList-1-default-1": json.dumps({"sellers": sellers})},
        "own": {"cardPrice": "3 000 ₽"},
    }

    def goto_react(page, url):
        page.url = url + "?__rr=1&abt_att=1&sh=T87-MKz9dQ"

    def probe_react(page):
        return _probe_state(page.url, title="Антистресс игрушка - купить на OZON")

    page = FakeCamoufoxPage(
        goto_react=goto_react, probe_react=probe_react, quote_react=lambda p, s: quote_data,
    )
    managers = _install_fake_camoufox(monkeypatch, page)
    notifications = []
    result = browser_worker.inspect_sku(
        "6773622090", 12.5, notifications.append, threading.Event()
    )
    assert result["status"] == "success" and len(result["sellers"]) == 1
    assert result["sellers"][0]["price"] == "1 234 ₽"
    assert notifications == []
    assert len(page.quote_scripts) == 1
    assert len(managers) == 1 and managers[0].exited == 1


def test_fetcher_reuses_single_camoufox_for_batch_and_sold_out(monkeypatch, caplog):
    sellers = [{"name": "Shop A", "sku": "30202", "price": "1 234 ₽"}]
    quote_data = {
        "widgetStates": {"webSellerList-1-default-1": json.dumps({"sellers": sellers})},
        "own": {"cardPrice": "3 000 ₽"},
    }

    def goto_react(page, url):
        if "6523353157" in url:
            page.url = ("https://www.ozon.ru/search/?deny_category_prediction=true"
                        "&from_global=true&text=Гамак&product_id=6523353157")
            page._title = "Гамак для животных - купить на OZON"

    def probe_react(page):
        if "6523353157" in page.url:
            return _probe_state(
                page.url, title=page._title, state_nodes=12, body_len=800,
                product_markers=False, sold_out=True, product_id="6523353157",
            )
        return _probe_state(page.url, title=page._title)

    page = FakeCamoufoxPage(
        goto_react=goto_react, probe_react=probe_react, quote_react=lambda p, s: quote_data,
    )
    managers = _install_fake_camoufox(monkeypatch, page)
    fetcher = _fetcher()
    try:
        first = fetcher.inspect_sku("6773622090", 12.5, None, threading.Event())
        second = fetcher.inspect_sku("6523353157", 12.5, None, threading.Event())
    finally:
        fetcher.close()

    assert first["status"] == "success" and len(first["sellers"]) == 1
    assert second == {"status": "failed", "error": "商品已售罄/下架"}
    assert len(managers) == 1 and managers[0].entered == 1 and managers[0].exited == 1
    assert [c["url"] for c in page.goto_calls] == [
        "https://www.ozon.ru/product/6773622090/",
        "https://www.ozon.ru/product/6523353157/",
    ]
    # 售罄项只做页面判定，不执行报价 fetch；整批只启动一次浏览器/页面。
    assert len(page.quote_scripts) == 1
    sold_logs = [m for m in _patrol_logs(caplog) if "sku=6523353157" in m or "SKU 6523353157" in m]
    assert any("code=sold_out" in m and "error=商品已售罄/下架" in m for m in sold_logs)
    warning = next(m for m in sold_logs if "code=sold_out" in m)
    assert "url=https://www.ozon.ru/search/" in warning
    assert "product_id=" not in warning and "text=" not in warning
    assert "title=Гамак для животных" in warning


def test_fetcher_sold_out_by_redirect_product_id(monkeypatch):
    def goto_react(page, url):
        page.url = "https://www.ozon.ru/category/igrushki/?product_id=6523365244"
        page._title = "Категория - OZON"

    def probe_react(page):
        return _probe_state(
            page.url, title=page._title, state_nodes=3, body_len=400,
            product_markers=False, sold_out=False, product_id="6523365244",
        )

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react)
    _install_fake_camoufox(monkeypatch, page)
    result = browser_worker.inspect_sku("6523365244", 12.5, None, threading.Event())
    assert result == {"status": "failed", "error": "商品已售罄/下架"}


def test_fetcher_not_found_and_logs_safe_url(monkeypatch, caplog):
    def goto_react(page, url):
        page.url = "https://www.ozon.ru/search/?text=abc&secret=xyz"
        page._title = "Поиск - OZON"

    def probe_react(page):
        return _probe_state(
            page.url, title=page._title, state_nodes=6, body_len=500,
            product_markers=False, sold_out=False, product_id="",
        )

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react)
    _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = browser_worker.inspect_sku("3999999999", 12.5, None, threading.Event())
    assert result == {"status": "failed", "error": "未找到 Ozon 商品"}
    logs = _patrol_logs(caplog)
    assert any(
        "SKU 3999999999" in m and "code=not_found" in m
        and "url=https://www.ozon.ru/search/" in m and "title=Поиск" in m
        and "secret" not in m and "text=abc" not in m
        for m in logs
    )
    assert page.quote_scripts == []


def test_fetcher_redirect_to_other_product_is_not_found(monkeypatch):
    def goto_react(page, url):
        page.url = "https://www.ozon.ru/product/other-999999/"
        page._title = "Другой товар"

    def probe_react(page):
        return _probe_state(page.url, title="Другой товар")

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react)
    _install_fake_camoufox(monkeypatch, page)
    result = browser_worker.inspect_sku("30101", 12.5, None, threading.Event())
    assert result == {"status": "failed", "error": "未找到 Ozon 商品"}


def test_fetcher_missing_offer_widget_fails_honestly(monkeypatch, caplog):
    quote_data = {
        "widgetStates": {"webPrice-1-default-1": json.dumps({"cardPrice": "1 000 ₽"})},
    }
    page = FakeCamoufoxPage(quote_react=lambda p, s: quote_data)
    _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = browser_worker.inspect_sku("30101", 12.5, None, threading.Event())
    assert result == {"status": "failed", "error": "未取得有效的卖家报价数据，请核对页面结构"}
    assert any("code=parse_error" in m for m in _patrol_logs(caplog))


def test_fetcher_quote_http_403_is_blocked(monkeypatch, caplog):
    page = FakeCamoufoxPage(quote_react=lambda p, s: {"http": 403})
    _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = browser_worker.inspect_sku("30101", 12.5, None, threading.Event())
    assert result == {"status": "blocked", "error": "Ozon 拦截了报价查询"}
    assert any("code=blocked" in m and "Ozon 拦截了报价查询" in m for m in _patrol_logs(caplog))


def test_fetcher_challenge_waits_for_human_and_recovers(monkeypatch):
    quote_data = {
        "widgetStates": {"webSellerList-1-default-1": json.dumps({
            "sellers": [{"name": "Shop", "sku": "30202", "price": "500 ₽"}],
        })},
        "own": {},
    }
    probe_counter = {"n": 0}

    def goto_react(page, url):
        page.url = url + "?__rr=1&token=secret"
        page._title = "Antibot Challenge Page"

    def probe_react(page):
        probe_counter["n"] += 1
        if probe_counter["n"] == 1:
            return _probe_state(
                "https://www.ozon.ru/product/30101/?__rr=1&token=secret",
                title="Antibot Challenge Page", state_nodes=0, body_len=0,
                product_markers=False, challenge=True,
            )
        return _probe_state(
            "https://www.ozon.ru/product/30101/", title="Товар купить на OZON",
        )

    page = FakeCamoufoxPage(
        goto_react=goto_react, probe_react=probe_react, quote_react=lambda p, s: quote_data,
    )
    managers = _install_fake_camoufox(monkeypatch, page)
    notifications = []
    fetcher = _fetcher(human_timeout=1.0, ready_timeout=0.5)
    try:
        result = fetcher.inspect_sku("30101", 12.5, notifications.append, threading.Event())
    finally:
        fetcher.close()

    assert result["status"] == "success" and len(result["sellers"]) == 1
    assert notifications[0] == {
        "needHuman": True, "reason": "antibot_challenge", "sku": "30101",
        "message": "请在 ERP 独立浏览器（Camoufox）中完成 Ozon 验证",
        "tabUrl": "https://www.ozon.ru/product/30101/",
    }
    assert None in notifications
    assert len(managers) == 1 and managers[0].exited == 1
    assert len(page.quote_scripts) == 1


def test_fetcher_challenge_timeout_is_blocked_and_bounded(monkeypatch, caplog):
    def goto_react(page, url):
        page.url = url + "?__rr=1"
        page._title = "Antibot Challenge Page"

    def probe_react(page):
        return _probe_state(
            page.url, title="Antibot Challenge Page", state_nodes=0, body_len=0,
            product_markers=False, challenge=True,
        )

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    notifications = []
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = _inspect_with_fetcher(
            "30101", notify=notifications.append, human_timeout=0.05,
        )
    elapsed = time.monotonic() - started
    assert result == {"status": "blocked", "error": "等待人工验证超时"}
    assert elapsed < 2.0
    assert notifications and notifications[0]["needHuman"] is True
    assert len(managers) == 1 and managers[0].exited == 1
    logs = _patrol_logs(caplog)
    assert any(
        "code=captcha" in m and "url=https://www.ozon.ru/product/30101/" in m
        and "title=Antibot Challenge Page" in m and "__rr" not in m
        for m in logs
    )


def test_fetcher_antibot_blank_page_is_blocked(monkeypatch, caplog):
    def probe_react(page):
        return _probe_state(
            page.url, title="OZON", ready="loading", state_nodes=0, body_len=0,
            product_markers=False,
        )

    page = FakeCamoufoxPage(probe_react=probe_react, widget_count=0)
    _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = _inspect_with_fetcher("30101", ready_timeout=0.05)
    assert result == {"status": "blocked", "error": "Ozon 反爬拦截/验证未通过"}
    logs = _patrol_logs(caplog)
    assert any("code=antibot" in m and "Ozon 反爬拦截/验证未通过" in m for m in logs)
    assert any("页面无商品数据节点且内容为空" in m for m in logs)


def test_fetcher_page_load_timeout(monkeypatch, caplog):
    def probe_react(page):
        return _probe_state(
            page.url, title="OZON", ready="loading", state_nodes=2, body_len=40,
            product_markers=False,
        )

    page = FakeCamoufoxPage(probe_react=probe_react, widget_count=2)
    _install_fake_camoufox(monkeypatch, page)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = _inspect_with_fetcher("30101", ready_timeout=0.05)
    assert time.monotonic() - started < 2.0
    assert result == {"status": "failed", "error": "等待 Ozon 商品页超时"}
    assert any("code=timeout" in m and "等待 Ozon 商品页超时" in m for m in _patrol_logs(caplog))


def test_fetcher_goto_timeout(monkeypatch, caplog):
    page = FakeCamoufoxPage(goto_error=RuntimeError("Page.goto: Timeout 35000ms exceeded."))
    _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = browser_worker.inspect_sku("30101", 12.5, None, threading.Event())
    assert result == {"status": "failed", "error": "等待 Ozon 商品页超时"}
    assert any("code=timeout" in m for m in _patrol_logs(caplog))


def test_fetcher_cancel_before_start_skips_without_browser(monkeypatch):
    page = FakeCamoufoxPage()
    managers = _install_fake_camoufox(monkeypatch, page)
    cancel = threading.Event()
    cancel.set()
    result = browser_worker.inspect_sku("30101", 12.5, None, cancel)
    assert result == {"status": "skipped"}
    assert managers == [] and page.goto_calls == []


def test_fetcher_cancel_during_human_wait(monkeypatch):
    def goto_react(page, url):
        page.url = url + "?__rr=1"
        page._title = "Antibot Challenge Page"

    def probe_react(page):
        return _probe_state(
            page.url, title="Antibot Challenge Page", state_nodes=0, body_len=0,
            product_markers=False, challenge=True,
        )

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    cancel = threading.Event()
    notifications = []

    def notify(value):
        notifications.append(value)
        if value and value.get("needHuman"):
            cancel.set()

    fetcher = _fetcher(human_timeout=10.0)
    try:
        result = fetcher.inspect_sku("30101", 12.5, notify, cancel)
    finally:
        fetcher.close()
    assert result == {"status": "skipped"}
    assert notifications and notifications[0]["needHuman"] is True
    assert page.quote_scripts == []
    assert len(managers) == 1 and managers[0].exited == 1


def test_fetcher_invalid_sku_does_not_launch_browser(monkeypatch, caplog):
    page = FakeCamoufoxPage()
    managers = _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = browser_worker.inspect_sku("BAD-SKU", 12.5, None, threading.Event())
    assert result == {"status": "failed", "error": "缺少有效的 Ozon SKU"}
    assert managers == [] and page.goto_calls == []
    assert any("code=invalid_sku" in m for m in _patrol_logs(caplog))


def test_fetcher_no_camoufox_executable_reports_error(monkeypatch, caplog):
    monkeypatch.setattr(browser_worker, "_resolve_camoufox_executable", lambda: None)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = browser_worker.inspect_sku("30101", 12.5, None, threading.Event())
    assert result["status"] == "failed"
    assert "ERP 独立浏览器（Camoufox）不可用" in result["error"]
    assert any("code=no_browser" in m for m in _patrol_logs(caplog))


def test_fetcher_browser_launch_failure_reports_error(monkeypatch, caplog):
    page = FakeCamoufoxPage()
    _install_fake_camoufox(monkeypatch, page)
    monkeypatch.setattr(
        ozon_enricher, "_camoufox_launch",
        lambda exe: (_ for _ in ()).throw(RuntimeError("launch boom")),
    )
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        result = browser_worker.inspect_sku("30101", 12.5, None, threading.Event())
    assert result["status"] == "failed"
    assert "ERP 独立浏览器（Camoufox）不可用" in result["error"]
    assert any("code=browser_error" in m for m in _patrol_logs(caplog))
    assert page.goto_calls == []
    assert ozon_enricher._LOCK.acquire(timeout=0.1)
    ozon_enricher._LOCK.release()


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
