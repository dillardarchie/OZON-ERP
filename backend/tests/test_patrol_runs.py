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


def _empty_modal_widgets():
    """真实 Ozon 在售无其他卖家 offers modal 空态结构（6523174470 实测）。"""
    return {
        "separator-1-default-1": json.dumps({"height": 16}),
        "textBlock-1-default-1": json.dumps({
            "body": [{"type": "textAtom", "textAtom": {
                "text": "Другие предложения от продавцов на Ozon",
                "textStyle": "tsHeadXL", "textColor": "textPrimary",
            }}],
            "atomSpacing": 24,
        }, ensure_ascii=False),
        "webSellersSortSwitcher-1-default-1": json.dumps({
            "tabs": [
                {"title": "Быстрее доставка",
                 "deeplink": "/modal/otherOffersFromSellers?product_id=6523174470&sort=date",
                 "isActive": False},
                {"title": "Ниже цена",
                 "deeplink": "/modal/otherOffersFromSellers?product_id=6523174470&sort=price",
                 "isActive": True},
            ],
            "params": {"btnNegativeText": "Ниже цена", "btnPositiveText": "Быстрее доставка"},
        }, ensure_ascii=False),
        "separator-2-default-1": json.dumps({"height": 24}),
    }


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


def test_parse_explicit_empty_modal_requires_confirmed_own():
    own = {"cardPrice": "1 613 ₽", "sprice": "1 698 ₽", "isAvailable": True}
    parsed = browser_worker.parse({
        "widgetStates": _empty_modal_widgets(), "own": own,
    }, "6523174470", 12.5)
    assert parsed == {
        "status": "success", "sellers": [],
        "own": {"cardPrice": "1 613 ₽", "sprice": "1 698 ₽"},
    }
    for bad_own in (
        {},
        {"cardPrice": "1 613 ₽"},
        {"sprice": "1 698 ₽"},
        {"cardPrice": "1 613 ₽", "sprice": "1 698 ₽", "isAvailable": False},
    ):
        with pytest.raises(ValueError, match="缺少其他卖家报价组件"):
            browser_worker.parse({
                "widgetStates": _empty_modal_widgets(), "own": bad_own,
            }, "6523174470", 12.5)

    no_sort = _empty_modal_widgets()
    no_sort.pop("webSellersSortSwitcher-1-default-1")
    with pytest.raises(ValueError, match="缺少其他卖家报价组件"):
        browser_worker.parse({"widgetStates": no_sort, "own": own}, "6523174470", 12.5)

    other_title = _empty_modal_widgets()
    other_title["textBlock-1-default-1"] = json.dumps({
        "body": [{"textAtom": {"text": "Другое"}}],
    }, ensure_ascii=False)
    with pytest.raises(ValueError, match="缺少其他卖家报价组件"):
        browser_worker.parse({"widgetStates": other_title, "own": own}, "6523174470", 12.5)

    corrupt_list = _empty_modal_widgets()
    corrupt_list["webSellerList-1-default-1"] = "not-json"
    with pytest.raises(ValueError, match="缺少其他卖家报价组件"):
        browser_worker.parse({"widgetStates": corrupt_list, "own": own}, "6523174470", 12.5)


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
    """按脚本类型分派的 Camoufox page 替身：探测、state 节点计数、逐页/批量报价。"""

    def __init__(self, *, goto_react=None, probe_react=None, quote_react=None,
                 batch_react=None, widget_count=12, goto_error=None):
        self.url = "about:blank"
        self._title = ""
        self.goto_calls = []
        self.probe_calls = []
        self.quote_scripts = []
        self.batch_calls = []
        self.widget_count = widget_count
        self.goto_error = goto_error
        self._goto_react = goto_react
        self._probe_react = probe_react
        self._quote_react = quote_react
        self._batch_react = batch_react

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

    def evaluate(self, script, arg=None):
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
        if "const skus = (arg && arg.skus)" in script:
            self.batch_calls.append(dict(arg or {}))
            if self._batch_react is None:
                raise AssertionError("batch_react 未配置")
            result = self._batch_react(self, arg)
            if isinstance(result, BaseException):
                raise result
            return result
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


def test_fetcher_explicit_empty_offers_modal_in_sale_is_success_zero(monkeypatch, caplog):
    quote_data = {
        "widgetStates": _empty_modal_widgets(),
        "own": {"cardPrice": "1 613 ₽", "sprice": "1 698 ₽", "isAvailable": True},
    }
    page = FakeCamoufoxPage(quote_react=lambda p, s: quote_data)
    managers = _install_fake_camoufox(monkeypatch, page)
    notifications = []
    with caplog.at_level(logging.INFO, logger="erp.patrol.browser_worker"):
        result = browser_worker.inspect_sku(
            "6523174470", 12.5, notifications.append, threading.Event()
        )
    assert result == {
        "status": "success", "sellers": [],
        "own": {"cardPrice": "1 613 ₽", "sprice": "1 698 ₽"},
    }
    assert notifications == []
    assert len(managers) == 1 and managers[0].exited == 1
    assert any("6523174470" in m and "0 条跟卖" in m for m in _patrol_logs(caplog, logging.INFO))


@pytest.mark.parametrize("kind", ["no_own", "unavailable", "broken_structure"])
def test_fetcher_empty_modal_without_confirmed_own_or_broken_still_fails(monkeypatch, kind):
    widgets = _empty_modal_widgets()
    own = {}
    if kind == "unavailable":
        own = {"cardPrice": "1 613 ₽", "sprice": "1 698 ₽", "isAvailable": False}
    elif kind == "broken_structure":
        own = {"cardPrice": "1 613 ₽", "sprice": "1 698 ₽", "isAvailable": True}
        widgets.pop("webSellersSortSwitcher-1-default-1")
    page = FakeCamoufoxPage(quote_react=lambda p, s: {"widgetStates": widgets, "own": own})
    _install_fake_camoufox(monkeypatch, page)
    result = browser_worker.inspect_sku("6523174470", 12.5, None, threading.Event())
    assert result == {"status": "failed", "error": browser_worker.ERR_NO_OFFERS}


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


# ---------------------------------------------------------------------------
# 页面协议批量查询（PDP 本店价 + offers 跟卖；停批/重试/回退/落库）
# ---------------------------------------------------------------------------
def _batch_pdp_row(card="3 000 ₽", price="3 100 ₽", original="3 500 ₽"):
    own = {"cardPrice": card, "sprice": price}
    if original is not None:
        own["originalPrice"] = original
    return {"own": own}


def _batch_offers_row(sellers=None, *, seller_list=True, extra_widget=None):
    widgets = {}
    if seller_list:
        widgets["webSellerList-3121879-default-1"] = json.dumps(
            {"sellers": list(sellers or [])}, ensure_ascii=False,
        )
    if extra_widget is not None:
        widgets["webPrice-1-default-1"] = json.dumps(extra_widget, ensure_ascii=False)
    return {"widgetStates": widgets, "sellers": None, "offers": None}


def _batch_empty_offers_row():
    """真实 Ozon「在售但无其他卖家」offers modal 空态（无 webSellerList）。"""
    return {"widgetStates": _empty_modal_widgets(), "sellers": None, "offers": None}


def _run_batch(skus, *, rate=12.5, notify=None, cancel=None, **options):
    fetcher = _fetcher(**options)
    try:
        return fetcher.inspect_batch(
            skus, rate, notify, cancel if cancel is not None else threading.Event(),
        )
    finally:
        fetcher.close()


def _no_sleep_backoff(monkeypatch):
    calls = []

    def record(attempt, retry_after, cancel):
        browser_worker._check_cancel(cancel)
        calls.append((attempt, retry_after))

    monkeypatch.setattr(browser_worker, "_backoff", record)
    return calls


def test_batch_outcome_maps_protocol_errors_and_prices():
    def outcome(data, phase="offers", own=None):
        return browser_worker._batch_outcome(data, "30101", 12.5, phase, own)

    assert outcome(None) == {
        "_kind": "retry", "status": "failed", "error": browser_worker.ERR_QUERY_FAILED,
        "code": "", "scope": "session", "retry_after": 0.0,
    }
    challenge = outcome({"challenge": True})
    assert challenge["_kind"] == "retry" and challenge["status"] == "blocked"
    assert challenge["error"] == browser_worker.ERR_ANTIBOT and challenge["scope"] == "session"
    timeout = outcome({"timeout": True})
    assert timeout["_kind"] == "retry" and timeout["error"] == browser_worker.ERR_PAGE_TIMEOUT
    assert timeout["scope"] == "item"
    network = outcome({"network": True})
    assert network["_kind"] == "retry" and network["error"] == browser_worker.ERR_QUERY_FAILED
    assert network["scope"] == "item"
    for flag in ({"html": True}, {"structural": True}):
        retry = outcome(flag)
        assert retry["_kind"] == "retry"
        assert retry["error"] == browser_worker.ERR_QUERY_FAILED and retry["scope"] == "session"
    for status in (401, 403, 429):
        blocked = outcome({"http": status})
        assert blocked["_kind"] == "retry" and blocked["status"] == "blocked"
        assert blocked["error"] == "Ozon 拦截了报价查询" and blocked["scope"] == "session"
    assert outcome({"http": 429, "retryAfter": "7"})["retry_after"] == 7.0
    server = outcome({"http": 500})
    assert server["_kind"] == "retry" and server["error"] == "Ozon 报价接口返回 HTTP 500"
    assert server["scope"] == "item"
    assert outcome({"redirect": True}) == {"_kind": "fallback"}
    assert outcome({"http": 404}) == {"_kind": "fallback"}
    assert outcome({"own": {"cardPrice": "100 ₽"}}, "pdp") == {"_kind": "fallback"}
    assert outcome({"own": {"sprice": "110 ₽"}}, "pdp") == {"_kind": "fallback"}
    own = outcome({"own": {"cardPrice": "100 ₽", "sprice": "110 ₽", "originalPrice": "150 ₽"}}, "pdp")
    assert own == {
        "_kind": "final", "status": "own",
        "own": {"cardPrice": "100 ₽", "sprice": "110 ₽", "originalPrice": "150 ₽"},
    }
    missing = outcome({"widgetStates": {"webPrice-1": json.dumps({"cardPrice": "100 ₽"})}})
    assert missing == {
        "_kind": "final", "status": "failed", "error": browser_worker.ERR_NO_OFFERS,
    }
    zero = outcome(_batch_offers_row([]), own={"cardPrice": "100 ₽", "sprice": "110 ₽"})
    assert zero == {
        "_kind": "final", "status": "success", "sellers": [],
        "own": {"cardPrice": "100 ₽", "sprice": "110 ₽"},
    }
    empty_modal = outcome(
        _batch_empty_offers_row(),
        own={"cardPrice": "1 613 ₽", "sprice": "1 698 ₽"},
    )
    assert empty_modal == {
        "_kind": "final", "status": "success", "sellers": [],
        "own": {"cardPrice": "1 613 ₽", "sprice": "1 698 ₽"},
    }
    # 没有 PDP 已确认本店价时，空态 modal 不能单独判 0 跟卖。
    assert outcome(_batch_empty_offers_row()) == {
        "_kind": "final", "status": "failed", "error": browser_worker.ERR_NO_OFFERS,
    }


def test_fetcher_batch_defaults(monkeypatch):
    for name in ("PATROL_BATCH_SIZE", "PATROL_FETCH_CONCURRENCY", "PATROL_PDP_CONCURRENCY",
                 "PATROL_OFFERS_CONCURRENCY", "PATROL_REQUEST_TIMEOUT_MS"):
        monkeypatch.delenv(name, raising=False)
    fetcher = browser_worker.PatrolQuoteFetcher()
    assert fetcher.batch_size == 10
    assert fetcher.fetch_concurrency == 5
    assert fetcher.pdp_concurrency == 5 and fetcher.offers_concurrency == 10
    assert fetcher.request_timeout_ms == 25000
    fetcher.close()


def test_fetcher_batch_options_env_and_clamp(monkeypatch):
    for name in ("PATROL_PDP_CONCURRENCY", "PATROL_OFFERS_CONCURRENCY", "PATROL_REQUEST_TIMEOUT_MS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATROL_BATCH_SIZE", "8")
    monkeypatch.setenv("PATROL_FETCH_CONCURRENCY", "3")
    fetcher = browser_worker.PatrolQuoteFetcher()
    assert fetcher.batch_size == 8 and fetcher.fetch_concurrency == 3
    assert fetcher.pdp_concurrency == 3 and fetcher.offers_concurrency == 3
    assert fetcher.request_timeout_ms == 25000
    fetcher.close()

    monkeypatch.setenv("PATROL_PDP_CONCURRENCY", "4")
    monkeypatch.setenv("PATROL_OFFERS_CONCURRENCY", "9")
    monkeypatch.setenv("PATROL_REQUEST_TIMEOUT_MS", "21000")
    fetcher = browser_worker.PatrolQuoteFetcher()
    assert fetcher.pdp_concurrency == 4 and fetcher.offers_concurrency == 9
    assert fetcher.request_timeout_ms == 21000
    fetcher.close()

    monkeypatch.setenv("PATROL_BATCH_SIZE", "99")
    monkeypatch.setenv("PATROL_FETCH_CONCURRENCY", "0")
    monkeypatch.setenv("PATROL_PDP_CONCURRENCY", "99")
    monkeypatch.setenv("PATROL_OFFERS_CONCURRENCY", "0")
    monkeypatch.setenv("PATROL_REQUEST_TIMEOUT_MS", "999999")
    fetcher = browser_worker.PatrolQuoteFetcher()
    assert fetcher.batch_size == 10 and fetcher.fetch_concurrency == 1
    assert fetcher.pdp_concurrency == 10 and fetcher.offers_concurrency == 1
    assert fetcher.request_timeout_ms == 60000
    fetcher.close()

    fetcher = browser_worker.PatrolQuoteFetcher(
        batch_size=3, fetch_concurrency=2, pdp_concurrency=4,
        offers_concurrency=7, request_timeout_ms=1,
    )
    assert fetcher.batch_size == 3 and fetcher.fetch_concurrency == 2
    assert fetcher.pdp_concurrency == 4 and fetcher.offers_concurrency == 7
    assert fetcher.request_timeout_ms == 5000
    fetcher.close()


def test_inspect_batch_pdp_and_offers_in_one_healthy_page(monkeypatch, caplog):
    skus = ["6773622090", "6102795640"]
    offers = {
        "6773622090": [
            {"name": "Shop A", "sku": "30202", "price": "1 100 ₽"},
            {"name": "Shop B", "sku": "30303", "price": "1 400 ₽"},
        ],
        "6102795640": [],
    }

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row(offers[sku]) for sku in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.INFO, logger="erp.patrol.browser_worker"):
        results = _run_batch(skus)

    assert results[0]["status"] == "success" and len(results[0]["sellers"]) == 2
    assert results[0]["sellers"][0]["name"] == "Shop A"
    assert results[0]["sellers"][0]["price"] == "1 100 ₽"
    assert results[0]["sellers"][0]["priceCny"] == 88.0
    assert results[0]["own"] == {
        "cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽",
    }
    assert results[1] == {
        "status": "success", "sellers": [],
        "own": {"cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽"},
    }
    # 整批只打开一次商品页、一次浏览器会话，不再逐 SKU 导航 PDP。
    assert page.goto_calls == [{
        "url": "https://www.ozon.ru/product/6773622090/",
        "wait_until": "domcontentloaded",
        "timeout": 5000,
    }]
    assert len(page.quote_scripts) == 0
    assert [c["mode"] for c in page.batch_calls] == ["pdp", "offers"]
    assert page.batch_calls[0]["skus"] == skus and page.batch_calls[1]["skus"] == skus
    for call in page.batch_calls:
        assert set(call) == {"skus", "mode", "concurrency", "timeoutMs", "headers"}
        assert call["concurrency"] == (5 if call["mode"] == "pdp" else 10)
        assert call["timeoutMs"] == 25000
        assert call["headers"] == {
            "Accept": "application/json", "x-o3-language": "ru", "x-o3-app-name": "dweb_client",
        }
    assert len(managers) == 1 and managers[0].entered == 1 and managers[0].exited == 1
    logs = _patrol_logs(caplog, logging.INFO)
    assert any("6773622090" in m and "2 条跟卖" in m for m in logs)
    assert any("6102795640" in m and "0 条跟卖" in m for m in logs)
    assert any("批量查询 2 个 SKU" in m for m in logs)
    assert ozon_enricher._LOCK.acquire(timeout=0.1)
    ozon_enricher._LOCK.release()


def test_inspect_batch_splits_by_batch_size(monkeypatch):
    skus = ["30101", "30102", "30103"]

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    _install_fake_camoufox(monkeypatch, page)
    results = _run_batch(skus, batch_size=2, fetch_concurrency=2)
    assert [r["status"] for r in results] == ["success", "success", "success"]
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["30101", "30102"]),
        ("offers", ["30101", "30102"]),
        ("pdp", ["30103"]),
        ("offers", ["30103"]),
    ]
    assert all(c["concurrency"] == 2 for c in page.batch_calls)
    assert len(page.goto_calls) == 1


def test_inspect_batch_invalid_skus_dedupe_and_no_browser(monkeypatch, caplog):
    page = FakeCamoufoxPage()
    managers = _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        results = _run_batch(["BAD", None, "30101x", "", "BAD"])
    assert [r["status"] for r in results] == ["failed"] * 5
    assert all(r["error"] == browser_worker.ERR_INVALID_SKU for r in results)
    assert managers == [] and page.goto_calls == [] and page.batch_calls == []
    invalid_logs = [m for m in _patrol_logs(caplog) if "code=invalid_sku" in m]
    assert len(invalid_logs) == 3  # BAD / 30101x / 空串（None 归一为空串）各一次，重复不重复记

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([]) for _ in arg["skus"]]

    page2 = FakeCamoufoxPage(batch_react=batch_react)
    _install_fake_camoufox(monkeypatch, page2)
    results = _run_batch(["BAD", "30101", "30101", "BAD"])
    assert results[0]["error"] == browser_worker.ERR_INVALID_SKU
    assert results[3]["error"] == browser_worker.ERR_INVALID_SKU
    assert results[1]["status"] == "success" and results[2] == results[1]
    assert [(c["mode"], c["skus"]) for c in page2.batch_calls] == [
        ("pdp", ["30101"]), ("offers", ["30101"]),
    ]


def test_inspect_batch_explicit_empty_modal_is_zero_and_broken_modal_fails(monkeypatch, caplog):
    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            return [_batch_pdp_row() for _ in arg["skus"]]
        rows = []
        for sku in arg["skus"]:
            if sku == "6523174470":
                rows.append(_batch_empty_offers_row())
            elif sku == "30101":
                rows.append(_batch_empty_offers_row() | {"widgetStates": {"webPrice-1-default-1": json.dumps({"cardPrice": "1 000 ₽"})}})
            else:
                rows.append(_batch_offers_row([], seller_list=False))
        return rows

    page = FakeCamoufoxPage(batch_react=batch_react)
    _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.INFO, logger="erp.patrol.browser_worker"):
        results = _run_batch(["6523174470", "30101", "6102799999"])
    # 在售无其他卖家：PDP 已确认本店价 + fixed empty modal → 0 跟卖。
    assert results[0] == {
        "status": "success", "sellers": [],
        "own": {"cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽"},
    }
    # 非空态结构（缺标题/排序组件）仍如实失败。
    assert results[1] == {"status": "failed", "error": browser_worker.ERR_NO_OFFERS}
    assert results[2] == {"status": "failed", "error": browser_worker.ERR_NO_OFFERS}
    assert page.quote_scripts == []  # 不回退逐页，也不误判异常结构为 0 跟卖
    assert any("6523174470" in m and "0 条跟卖" in m for m in _patrol_logs(caplog, logging.INFO))
    assert any("6102799999" in m and "code=parse_error" in m for m in _patrol_logs(caplog))


def test_inspect_batch_sold_out_and_not_found_fall_back_to_page_flow(monkeypatch, caplog):
    def goto_react(page, url):
        if "6523353157" in url:
            page.url = "https://www.ozon.ru/search/?from_global=true&text=Гамак&product_id=6523353157"
            page._title = "Гамак для животных - купить на OZON"
        elif "3999999999" in url:
            page.url = "https://www.ozon.ru/search/?text=abc&secret=xyz"
            page._title = "Поиск - OZON"

    def probe_react(page):
        if "6523353157" in page.url:
            return _probe_state(
                page.url, title=page._title, state_nodes=12, body_len=800,
                product_markers=False, sold_out=True, product_id="6523353157",
            )
        if "/search" in page.url:
            return _probe_state(
                page.url, title=page._title, state_nodes=6, body_len=500,
                product_markers=False, product_id="",
            )
        return _probe_state(page.url, title=page._title)

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            return [
                {"redirect": True} if sku == "6523353157" else
                {"fallback": True} if sku == "3999999999" else
                _batch_pdp_row()
                for sku in arg["skus"]
            ]
        return [_batch_offers_row([{"name": "Shop", "sku": "30202", "price": "500 ₽"}]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react, batch_react=batch_react)
    _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        results = _run_batch(["30101", "6523353157", "3999999999"])

    assert results[0]["status"] == "success" and len(results[0]["sellers"]) == 1
    assert results[1] == {"status": "failed", "error": browser_worker.ERR_SOLD_OUT}
    assert results[2] == {"status": "failed", "error": browser_worker.ERR_NOT_FOUND}
    # 首件正常商品打开一次页面；两个回退项各打开一次商品页做原判定。
    assert [c["url"] for c in page.goto_calls] == [
        "https://www.ozon.ru/product/30101/",
        "https://www.ozon.ru/product/6523353157/",
        "https://www.ozon.ru/product/3999999999/",
    ]
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["30101", "6523353157", "3999999999"]),
        ("offers", ["30101"]),
    ]
    assert page.quote_scripts == []
    logs = _patrol_logs(caplog)
    sold = [m for m in logs if "6523353157" in m and "code=sold_out" in m]
    assert sold and "url=https://www.ozon.ru/search/" in sold[0]
    assert "text=" not in sold[0] and "SECRET" not in sold[0]
    missing = [m for m in logs if "3999999999" in m and "code=not_found" in m]
    assert missing and "secret" not in missing[0] and "text=abc" not in missing[0]


def test_inspect_batch_pdp_fallback_uses_legacy_quote_for_own_and_offers(monkeypatch):
    quote_data = {
        "widgetStates": {"webSellerList-1-default-1": json.dumps({
            "sellers": [{"name": "Legacy Shop", "sku": "30202", "price": "1 234 ₽"}],
        })},
        "own": {"cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽"},
    }

    def batch_react(page, arg):
        return [{"fallback": True} for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react, quote_react=lambda p, s: quote_data)
    _install_fake_camoufox(monkeypatch, page)
    results = _run_batch(["30101"])
    assert results[0]["status"] == "success"
    assert results[0]["sellers"][0]["name"] == "Legacy Shop"
    assert results[0]["own"] == {
        "cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽",
    }
    assert [c["mode"] for c in page.batch_calls] == ["pdp"]
    assert len(page.quote_scripts) == 1
    assert "product_id=30101" in page.quote_scripts[0]
    assert len(page.goto_calls) == 2  # 初始页面 + 回退逐页重新打开商品页


def test_inspect_batch_stops_on_403_reopens_page_and_retries(monkeypatch, caplog):
    calls = _no_sleep_backoff(monkeypatch)
    attempts = {"n": 0}

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            attempts["n"] += 1
            if attempts["n"] == 1:
                # 第一个 SKU 403 后页面脚本停批，第二个未发起。
                return [{"http": 403, "retryAfter": None}, None]
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([{"name": "Shop", "sku": "30202", "price": "500 ₽"}]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        results = _run_batch(["30101", "30102"])

    assert [r["status"] for r in results] == ["success", "success"]
    assert calls == [(0, 0.0)]
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["30101", "30102"]),
        ("pdp", ["30101", "30102"]),
        ("offers", ["30101", "30102"]),
    ]
    assert [c["url"] for c in page.goto_calls] == [
        "https://www.ozon.ru/product/30101/",
        "https://www.ozon.ru/product/30101/",
    ]
    assert len(managers) == 1 and managers[0].exited == 1
    assert any("停止发起后续请求" in m and "pdp" in m for m in _patrol_logs(caplog))


@pytest.mark.parametrize("status", [401, 403, 429])
def test_inspect_batch_blocked_http_retries_bounded_then_blocked(monkeypatch, caplog, status):
    calls = _no_sleep_backoff(monkeypatch)

    def batch_react(page, arg):
        return [{"http": status, "retryAfter": None} for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        results = _run_batch(["30101"])

    assert results == [{"status": "blocked", "error": "Ozon 拦截了报价查询"}]
    assert calls == [(0, 0.0), (1, 0.0)]
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [("pdp", ["30101"])] * 3
    assert len(page.goto_calls) == 3
    assert len(managers) == 1 and managers[0].exited == 1
    assert any("30101" in m and "code=blocked" in m and "Ozon 拦截了报价查询" in m
               for m in _patrol_logs(caplog))


def test_inspect_batch_429_retry_after_and_blocked_short_circuits_remaining(monkeypatch):
    calls = _no_sleep_backoff(monkeypatch)
    attempts = {"n": 0}

    def batch_react(page, arg):
        # batch_size=1：30101 首次 429 Retry-After=7，重试成功后 30102 正常查询。
        attempts["n"] += 1
        if arg["skus"] == ["30101"] and arg["mode"] == "pdp" and attempts["n"] == 1:
            return [{"http": 429, "retryAfter": "7"}]
        if arg["mode"] == "pdp":
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([{"name": "Shop", "sku": "30202", "price": "500 ₽"}]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    _install_fake_camoufox(monkeypatch, page)
    results = _run_batch(["30101", "30102"], batch_size=1)
    assert [r["status"] for r in results] == ["success", "success"]
    assert calls == [(0, 7.0)]

    # 403 三次仍失败 → 会话标记 blocked，后续 SKU 不再发起任何请求/goto。
    calls2 = _no_sleep_backoff(monkeypatch)

    def always_forbidden(page, arg):
        return [{"http": 403, "retryAfter": None} for _ in arg["skus"]]

    page2 = FakeCamoufoxPage(batch_react=always_forbidden)
    _install_fake_camoufox(monkeypatch, page2)
    results = _run_batch(["30101", "30102"], batch_size=1)
    assert results == [
        {"status": "blocked", "error": "Ozon 拦截了报价查询"},
        {"status": "blocked", "error": "Ozon 拦截了报价查询"},
    ]
    assert calls2 == [(0, 0.0), (1, 0.0)]
    assert [(c["mode"], c["skus"]) for c in page2.batch_calls] == [("pdp", ["30101"])] * 3
    assert [c["url"] for c in page2.goto_calls] == ["https://www.ozon.ru/product/30101/"] * 3


def test_inspect_batch_challenge_waits_human_and_recovers(monkeypatch):
    _no_sleep_backoff(monkeypatch)
    state = {"challenge": False, "probe_calls": 0}

    def goto_react(page, url):
        if state["challenge"]:
            page.url = url + "?__rr=1&token=secret"
            page._title = "Antibot Challenge Page"

    def probe_react(page):
        if state["challenge"]:
            state["probe_calls"] += 1
            if state["probe_calls"] == 1:
                return _probe_state(
                    page.url, title="Antibot Challenge Page", state_nodes=0, body_len=0,
                    product_markers=False, challenge=True,
                )
            return _probe_state("https://www.ozon.ru/product/30101/", title="Товар купить на OZON")
        return _probe_state(page.url, title=page._title)

    def batch_react(page, arg):
        if arg["mode"] == "pdp" and not state["challenge"] and not state["probe_calls"]:
            state["challenge"] = True
            return [{"challenge": True}]
        if arg["mode"] == "pdp":
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([{"name": "Shop", "sku": "30202", "price": "500 ₽"}]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react, batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    notifications = []
    results = _run_batch(["30101"], notify=notifications.append, human_timeout=1.0, ready_timeout=0.5)

    assert results[0]["status"] == "success" and len(results[0]["sellers"]) == 1
    assert notifications[0] == {
        "needHuman": True, "reason": "antibot_challenge", "sku": "30101",
        "message": browser_worker.HUMAN_VERIFY_MESSAGE,
        "tabUrl": "https://www.ozon.ru/product/30101/",
    }
    assert notifications[-1] is None
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["30101"]), ("pdp", ["30101"]), ("offers", ["30101"]),
    ]
    assert [c["url"] for c in page.goto_calls] == [
        "https://www.ozon.ru/product/30101/", "https://www.ozon.ru/product/30101/",
    ]
    assert len(managers) == 1 and managers[0].exited == 1


def test_inspect_batch_human_verification_timeout_blocks_and_stops(monkeypatch):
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
    results = _run_batch(
        ["30101", "30102"], notify=notifications.append, batch_size=1,
        human_timeout=0.02, ready_timeout=0.02,
    )
    assert results == [
        {"status": "blocked", "error": browser_worker.ERR_HUMAN_TIMEOUT},
        {"status": "blocked", "error": browser_worker.ERR_HUMAN_TIMEOUT},
    ]
    assert page.batch_calls == []
    assert [c["url"] for c in page.goto_calls] == ["https://www.ozon.ru/product/30101/"]
    assert notifications[0]["needHuman"] is True and notifications[-1] is None
    assert len(managers) == 1 and managers[0].exited == 1


def test_inspect_batch_timeout_exhausted_does_not_block_next_group(monkeypatch, caplog):
    calls = _no_sleep_backoff(monkeypatch)

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            if arg["skus"] == ["30101"]:
                return [{"timeout": True}]
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([{"name": "Shop", "sku": "30202", "price": "500 ₽"}]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        results = _run_batch(["30101", "30102"], batch_size=1)

    assert results[0] == {"status": "failed", "error": browser_worker.ERR_PAGE_TIMEOUT}
    assert results[1]["status"] == "success"
    assert calls == [(0, 0.0), (1, 0.0)]
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["30101"]), ("pdp", ["30101"]), ("pdp", ["30101"]),
        ("pdp", ["30102"]), ("offers", ["30102"]),
    ]
    # 单请求超时不会让页面失效：重试与下一组都复用同一健康页面，不再重新 goto。
    assert [c["url"] for c in page.goto_calls] == ["https://www.ozon.ru/product/30101/"]
    assert len(managers) == 1 and managers[0].exited == 1
    logs = _patrol_logs(caplog)
    assert any("30101" in m and "code=timeout" in m for m in logs)
    assert any("仅重试这些 SKU" in m for m in logs)
    assert not any("停止发起后续请求" in m for m in logs)


def test_inspect_batch_single_timeout_retries_only_item_without_reopen(monkeypatch, caplog):
    calls = _no_sleep_backoff(monkeypatch)
    state = {"timed_out": False}

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            if not state["timed_out"] and "30101" in arg["skus"]:
                state["timed_out"] = True
                # 与页面脚本一致：单项超时不停止队列，其余 SKU 照常返回结果。
                return [
                    {"timeout": True} if sku == "30101" else _batch_pdp_row()
                    for sku in arg["skus"]
                ]
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([{"name": "Shop", "sku": "30202", "price": "500 ₽"}]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        results = _run_batch(["30101", "30102", "30103"])

    assert [r["status"] for r in results] == ["success", "success", "success"]
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["30101", "30102", "30103"]),
        ("pdp", ["30101"]),
        ("offers", ["30101", "30102", "30103"]),
    ]
    assert [c["url"] for c in page.goto_calls] == ["https://www.ozon.ru/product/30101/"]
    assert calls == [(0, 0.0)]
    assert len(managers) == 1 and managers[0].exited == 1
    logs = _patrol_logs(caplog)
    assert any("1 个 SKU 超时/网络异常" in m and "仅重试这些 SKU" in m for m in logs)
    assert not any("停止发起后续请求" in m for m in logs)


@pytest.mark.parametrize("error", [{"html": True}, {"structural": True}])
def test_inspect_batch_session_error_stops_batch_and_reopens(monkeypatch, caplog, error):
    calls = _no_sleep_backoff(monkeypatch)
    state = {"failed": False}

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            if not state["failed"]:
                state["failed"] = True
                # 第一项会话级异常后脚本停批，第二项未发出（null）。
                return [error, None]
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        results = _run_batch(["30101", "30102"])

    assert [r["status"] for r in results] == ["success", "success"]
    assert calls == [(0, 0.0)]
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["30101", "30102"]),
        ("pdp", ["30101", "30102"]),
        ("offers", ["30101", "30102"]),
    ]
    assert [c["url"] for c in page.goto_calls] == [
        "https://www.ozon.ru/product/30101/",
        "https://www.ozon.ru/product/30101/",
    ]
    assert len(managers) == 1 and managers[0].exited == 1
    logs = _patrol_logs(caplog)
    assert any("会话异常" in m and "停止发起后续请求" in m for m in logs)


def test_inspect_batch_reuses_page_after_sold_out_fallback(monkeypatch, caplog):
    seen_urls = []

    def goto_react(page, url):
        if "6523353157" in url:
            page.url = "https://www.ozon.ru/search/?from_global=true&text=Гамак"
            page._title = "Гамак для животных - купить на OZON"

    def probe_react(page):
        if "/search" in page.url:
            return _probe_state(
                page.url, title=page._title, state_nodes=12, body_len=800,
                product_markers=False, sold_out=True, product_id="6523353157",
            )
        return _probe_state(page.url, title=page._title)

    def batch_react(page, arg):
        if arg["mode"] == "pdp" and arg["skus"] == ["30102"]:
            seen_urls.append(page.url)
        if arg["mode"] == "pdp":
            return [
                {"redirect": True} if sku == "6523353157" else _batch_pdp_row()
                for sku in arg["skus"]
            ]
        return [_batch_offers_row([{"name": "Shop", "sku": "30202", "price": "500 ₽"}]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react, batch_react=batch_react)
    _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        results = _run_batch(["30101", "6523353157", "30102"], batch_size=2)

    assert results[0]["status"] == "success"
    assert results[1] == {"status": "failed", "error": browser_worker.ERR_SOLD_OUT}
    assert results[2]["status"] == "success"
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["30101", "6523353157"]),
        ("offers", ["30101"]),
        ("pdp", ["30102"]),
        ("offers", ["30102"]),
    ]
    # 售罄回退后的 /search 页仍是同源健康页面，下一批直接复用，不再 goto。
    assert [c["url"] for c in page.goto_calls] == [
        "https://www.ozon.ru/product/30101/",
        "https://www.ozon.ru/product/6523353157/",
    ]
    assert seen_urls == ["https://www.ozon.ru/search/?from_global=true&text=Гамак"]
    assert any("6523353157" in m and "code=sold_out" in m for m in _patrol_logs(caplog))


def test_inspect_batch_fallback_on_non_www_origin_reopens_page(monkeypatch):
    def goto_react(page, url):
        if "6523353157" in url:
            page.url = "https://ozon.ru/search/?from_global=true&text=Гамак"
            page._title = "Гамак для животных - купить на OZON"

    def probe_react(page):
        if "/search" in page.url:
            return _probe_state(
                page.url, title=page._title, state_nodes=12, body_len=800,
                product_markers=False, sold_out=True, product_id="6523353157",
            )
        return _probe_state(page.url, title=page._title)

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            return [
                {"redirect": True} if sku == "6523353157" else _batch_pdp_row()
                for sku in arg["skus"]
            ]
        return [_batch_offers_row([]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react, batch_react=batch_react)
    _install_fake_camoufox(monkeypatch, page)
    results = _run_batch(["30101", "6523353157", "30102"], batch_size=2)
    assert results[1] == {"status": "failed", "error": browser_worker.ERR_SOLD_OUT}
    assert results[2]["status"] == "success"
    assert [c["url"] for c in page.goto_calls] == [
        "https://www.ozon.ru/product/30101/",
        "https://www.ozon.ru/product/6523353157/",
        "https://www.ozon.ru/product/30102/",
    ]


def test_inspect_batch_options_drive_per_phase_calls(monkeypatch):
    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    _install_fake_camoufox(monkeypatch, page)
    results = _run_batch(
        ["30101"], pdp_concurrency=3, offers_concurrency=8, request_timeout_ms=20000,
    )
    assert results[0]["status"] == "success"
    assert [(c["mode"], c["concurrency"], c["timeoutMs"]) for c in page.batch_calls] == [
        ("pdp", 3, 20000), ("offers", 8, 20000),
    ]


def test_inspect_batch_navigation_error_closes_and_restarts_browser(monkeypatch):
    calls = _no_sleep_backoff(monkeypatch)
    state = {"pdp_calls": 0}

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            state["pdp_calls"] += 1
            if state["pdp_calls"] == 1:
                raise RuntimeError("Target page, context or browser has been closed")
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([{"name": "Shop", "sku": "30202", "price": "500 ₽"}]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    results = _run_batch(["30101"])
    assert results[0]["status"] == "success" and len(results[0]["sellers"]) == 1
    assert calls == [(0, 0.0)]
    assert len(managers) == 2
    assert [m.entered for m in managers] == [1, 1]
    assert [m.exited for m in managers] == [1, 1]
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["30101"]), ("pdp", ["30101"]), ("offers", ["30101"]),
    ]
    assert [c["url"] for c in page.goto_calls] == [
        "https://www.ozon.ru/product/30101/", "https://www.ozon.ru/product/30101/",
    ]


def test_inspect_batch_unexpected_exception_fails_without_restart(monkeypatch, caplog):
    calls = _no_sleep_backoff(monkeypatch)

    def batch_react(page, arg):
        raise ValueError("structure boom")

    page = FakeCamoufoxPage(batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    with caplog.at_level(logging.WARNING, logger="erp.patrol.browser_worker"):
        results = _run_batch(["30101"])
    assert results == [{"status": "failed", "error": browser_worker.ERR_QUERY_FAILED}]
    assert calls == [(0, 0.0), (1, 0.0)]
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [("pdp", ["30101"])] * 3
    assert len(managers) == 1 and managers[0].exited == 1
    assert any("30101" in m and "code=error" in m for m in _patrol_logs(caplog))


def test_inspect_batch_cancel_before_start_and_mid_batch(monkeypatch):
    page = FakeCamoufoxPage()
    managers = _install_fake_camoufox(monkeypatch, page)
    cancel = threading.Event()
    cancel.set()
    results = _run_batch(["30101", "30102"], cancel=cancel)
    assert results == [{"status": "skipped"}, {"status": "skipped"}]
    assert managers == [] and page.goto_calls == [] and page.batch_calls == []

    cancel = threading.Event()

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            if arg["skus"] == ["30103", "30104"]:
                cancel.set()  # 第二组请求在途时取消：结果丢弃，不再发后续请求
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([]) for _ in arg["skus"]]

    page2 = FakeCamoufoxPage(batch_react=batch_react)
    _install_fake_camoufox(monkeypatch, page2)
    results = _run_batch(["30101", "30102", "30103", "30104"], cancel=cancel, batch_size=2)
    assert [r["status"] for r in results] == ["success", "success", "skipped", "skipped"]
    assert [(c["mode"], c["skus"]) for c in page2.batch_calls] == [
        ("pdp", ["30101", "30102"]),
        ("offers", ["30101", "30102"]),
        ("pdp", ["30103", "30104"]),
    ]


def test_backoff_respects_cancel_without_sleeping():
    cancel = threading.Event()
    cancel.set()
    started = time.monotonic()
    with pytest.raises(browser_worker._Cancelled):
        browser_worker._backoff(0, 5.0, cancel)
    assert time.monotonic() - started < 0.5


def test_inspect_batch_empty_batch_never_launches_browser(monkeypatch):
    page = FakeCamoufoxPage()
    managers = _install_fake_camoufox(monkeypatch, page)
    assert _run_batch([]) == []
    assert managers == [] and page.goto_calls == [] and page.batch_calls == []


def test_run_with_batch_fetcher_records_progress_items_and_own(api_env, db_session, monkeypatch):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    store = _store(db_session)
    p1 = _product(db_session, store, product_id="9001", sku="6773622090", name="Owned Offers")
    p2 = _product(db_session, store, product_id="9002", sku="6102795640", name="Zero Offers")
    p3 = _product(db_session, store, product_id="9003", sku="6523353157", name="Sold Out")
    p4 = _product(db_session, store, product_id="9004", sku="6102793210", name="Empty Modal Zero")
    p5 = _product(db_session, store, product_id="9005", sku="6102799999", name="Broken Modal")
    db_session.commit()
    _inline(monkeypatch)
    own_by_sku = {
        "6773622090": {"cardPrice": "3 000 ₽", "sprice": "3 100 ₽", "originalPrice": "3 500 ₽"},
        "6102795640": {"cardPrice": "2 000 ₽", "sprice": "2 100 ₽", "originalPrice": None},
        "6102793210": {"cardPrice": "1 400 ₽", "sprice": "1 500 ₽", "originalPrice": None},
        "6102799999": {"cardPrice": "1 000 ₽", "sprice": "1 100 ₽", "originalPrice": None},
    }
    offers_by_sku = {
        "6773622090": [
            {"name": "Shop A", "sku": "30202", "price": "1 100 ₽"},
            {"name": "Shop B", "sku": "30303", "price": "1 400 ₽"},
        ],
        "6102795640": [],
        "6102793210": None,  # 真实空态 modal（无 webSellerList）→ 0 跟卖
        "6102799999": None,  # 结构异常 modal（缺标题/排序组件）→ 仍失败
    }

    def goto_react(page, url):
        if "6523353157" in url:
            page.url = "https://www.ozon.ru/search/?from_global=true&product_id=6523353157"
            page._title = "Гамак для животных - купить на OZON"

    def probe_react(page):
        if "6523353157" in page.url:
            return _probe_state(
                page.url, title=page._title, state_nodes=12, body_len=800,
                product_markers=False, sold_out=True, product_id="6523353157",
            )
        return _probe_state(page.url, title=page._title)

    def batch_react(page, arg):
        if arg["mode"] == "pdp":
            return [
                {"redirect": True} if sku == "6523353157" else {"own": own_by_sku[sku]}
                for sku in arg["skus"]
            ]
        rows = []
        for sku in arg["skus"]:
            if sku == "6102793210":
                rows.append(_batch_empty_offers_row())
            elif sku == "6102799999":
                rows.append(_batch_offers_row([], seller_list=False, extra_widget={"cardPrice": "1 000 ₽"}))
            else:
                rows.append(_batch_offers_row(offers_by_sku[sku]))
        return rows

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react, batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    created_fetchers = []

    def make_fetcher():
        fetcher = _fetcher(batch_size=2, fetch_concurrency=2)
        created_fetchers.append(fetcher)
        return fetcher

    monkeypatch.setattr(browser_worker, "FETCHER_FACTORY", make_fetcher)
    created = client.post("/api/patrol/runs", json={
        "scope": "selected", "productIds": [p1.id, p2.id, p3.id, p4.id, p5.id],
    })
    assert created.status_code == 202, created.text
    run_id = created.json()["runId"]
    body = client.get(f"/api/patrol/runs/{run_id}").json()
    assert body["status"] == "partial"
    assert body["total"] == 5 and body["processed"] == 5 and body["percent"] == 100
    assert body["succeeded"] == 3 and body["failedCount"] == 2 and body["hijackedCount"] == 1
    assert body["message"] == "2 个商品巡查失败，详见明细"
    assert [item["productId"] for item in body["items"]] == [p1.id, p2.id, p3.id, p4.id, p5.id]
    assert [item["status"] for item in body["items"]] == [
        "success", "success", "failed", "success", "failed",
    ]
    assert all(item["error"] is None for item in body["items"] if item["status"] == "success")
    assert body["items"][2]["error"] == browser_worker.ERR_SOLD_OUT
    assert body["items"][4]["error"] == browser_worker.ERR_NO_OFFERS
    assert len(created_fetchers) == 1 and created_fetchers[0]._manager is None
    assert len(managers) == 1 and managers[0].exited == 1
    assert [(c["mode"], c["skus"]) for c in page.batch_calls] == [
        ("pdp", ["6773622090", "6102795640"]),
        ("offers", ["6773622090", "6102795640"]),
        ("pdp", ["6523353157", "6102793210"]),
        ("offers", ["6102793210"]),
        ("pdp", ["6102799999"]),
        ("offers", ["6102799999"]),
    ]
    assert [c["url"] for c in page.goto_calls] == [
        "https://www.ozon.ru/product/6773622090/",
        "https://www.ozon.ru/product/6523353157/",
    ]

    db_session.expire_all()
    row1 = db_session.get(PatrolProduct, p1.id)
    assert row1.patrol_number == 2 and row1.patrol_staos == "2" and row1.patrol_status == "2"
    assert row1.patrol_min == "1 100 ₽" and row1.patrol_max == "1 400 ₽"
    assert row1.patrol_min_value == 1100 and row1.patrol_max_value == 1400
    assert row1.card_price == "3 000 ₽" and row1.sprice == "3 100 ₽" and row1.original_price == "3 500 ₽"
    assert row1.card_price_value == 3000
    snap1 = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == p1.id))
    assert snap1.status == "success" and snap1.competitor_count == 2 and snap1.hijacked is True
    assert [s["name"] for s in snap1.sellers] == ["Shop A", "Shop B"]
    assert snap1.sellers[0]["priceCny"] == 88.0

    row2 = db_session.get(PatrolProduct, p2.id)
    assert row2.patrol_number == 0 and row2.patrol_staos == "1" and row2.patrol_status == "2"
    assert row2.card_price == "2 000 ₽" and row2.sprice == "2 100 ₽"
    assert row2.original_price is None and row2.card_price_value == 2000
    snap2 = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == p2.id))
    assert snap2.status == "success" and snap2.competitor_count == 0 and snap2.hijacked is False
    assert snap2.sellers == []

    row3 = db_session.get(PatrolProduct, p3.id)
    assert row3.patrol_number is None and row3.patrol_status == "0" and row3.card_price is None
    snap3 = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == p3.id))
    assert snap3.status == "failed" and snap3.error == browser_worker.ERR_SOLD_OUT
    assert snap3.sellers is None and snap3.hijacked is None

    # 在售无其他卖家：真实空态 modal + 有效本店价 → success 0 跟卖落库。
    row4 = db_session.get(PatrolProduct, p4.id)
    assert row4.patrol_number == 0 and row4.patrol_staos == "1" and row4.patrol_status == "2"
    assert row4.patrol_min is None and row4.patrol_max is None
    assert row4.card_price == "1 400 ₽" and row4.sprice == "1 500 ₽"
    assert row4.original_price is None and row4.card_price_value == 1400
    snap4 = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == p4.id))
    assert snap4.status == "success" and snap4.error is None
    assert snap4.competitor_count == 0 and snap4.hijacked is False and snap4.sellers == []
    assert snap4.currency == "RUB" and snap4.min_price is None and snap4.max_price is None

    row5 = db_session.get(PatrolProduct, p5.id)
    assert row5.patrol_number is None and row5.patrol_status == "0" and row5.card_price is None
    snap5 = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == p5.id))
    assert snap5.status == "failed" and snap5.error == browser_worker.ERR_NO_OFFERS


def test_run_batch_fallback_legacy_empty_modal_records_zero_competitors(api_env, db_session, monkeypatch):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    store = _store(db_session)
    product = _product(db_session, store, product_id="9001", sku="6523174470", name="Legacy Empty Modal")
    db_session.commit()
    _inline(monkeypatch)
    quote_data = {
        "widgetStates": _empty_modal_widgets(),
        "own": {"cardPrice": "1 613 ₽", "sprice": "1 698 ₽", "isAvailable": True},
    }

    def batch_react(page, arg):
        return [{"fallback": True} for _ in arg["skus"]]

    page = FakeCamoufoxPage(batch_react=batch_react, quote_react=lambda p, s: quote_data)
    managers = _install_fake_camoufox(monkeypatch, page)
    monkeypatch.setattr(
        browser_worker, "FETCHER_FACTORY", lambda: _fetcher(batch_size=2, fetch_concurrency=2),
    )
    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product.id]})
    assert created.status_code == 202, created.text
    body = client.get(f"/api/patrol/runs/{created.json()['runId']}").json()
    assert body["status"] == "completed"
    assert body["succeeded"] == 1 and body["failedCount"] == 0 and body["hijackedCount"] == 0
    assert body["items"] == [{"productId": product.id, "sku": "6523174470", "status": "success", "error": None}]
    assert [c["mode"] for c in page.batch_calls] == ["pdp"]
    assert len(page.quote_scripts) == 1
    assert "product_id=6523174470" in page.quote_scripts[0]
    assert len(page.goto_calls) == 2  # 初始 PDP 页 + 回退逐页

    db_session.expire_all()
    row = db_session.get(PatrolProduct, product.id)
    assert row.patrol_number == 0 and row.patrol_staos == "1" and row.patrol_status == "2"
    assert row.card_price == "1 613 ₽" and row.sprice == "1 698 ₽"
    snap = db_session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == product.id))
    assert snap.status == "success" and snap.competitor_count == 0
    assert snap.hijacked is False and snap.sellers == [] and snap.currency == "RUB"
    assert snap.min_price is None and snap.max_price is None
    assert len(managers) == 1 and managers[0].exited == 1


def test_run_batch_fetcher_waiting_verification_then_resume(api_env, db_session, monkeypatch):
    client = api_env["client"]
    factory = api_env["factory"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    store = _store(db_session)
    product = _product(db_session, store, product_id="9001", sku="30101", name="Verify")
    db_session.commit()
    _inline(monkeypatch)
    _no_sleep_backoff(monkeypatch)
    state = {"challenge": False, "probe_calls": 0, "seen": None}

    def goto_react(page, url):
        if state["challenge"]:
            page.url = url + "?__rr=1"
            page._title = "Antibot Challenge Page"

    def probe_react(page):
        if state["challenge"]:
            state["probe_calls"] += 1
            if state["probe_calls"] == 1:
                return _probe_state(
                    page.url, title="Antibot Challenge Page", state_nodes=0, body_len=0,
                    product_markers=False, challenge=True,
                )
            if state["probe_calls"] == 2:
                with factory() as session:
                    run = session.scalar(select(PatrolRun).where(PatrolRun.status.in_(jobs.ACTIVE)))
                    item = session.get(PatrolRunItem, (run.id, product.id))
                    state["seen"] = {
                        "status": run.status, "stage": run.stage,
                        "verification": run.verification,
                        "itemStatus": item.status, "message": run.message,
                    }
            return _probe_state("https://www.ozon.ru/product/30101/", title="Товар купить на OZON")
        return _probe_state(page.url, title=page._title)

    def batch_react(page, arg):
        if arg["mode"] == "pdp" and not state["challenge"] and not state["probe_calls"]:
            state["challenge"] = True
            return [{"challenge": True}]
        if arg["mode"] == "pdp":
            return [_batch_pdp_row() for _ in arg["skus"]]
        return [_batch_offers_row([{"name": "Shop", "sku": "30202", "price": "500 ₽"}]) for _ in arg["skus"]]

    page = FakeCamoufoxPage(goto_react=goto_react, probe_react=probe_react, batch_react=batch_react)
    managers = _install_fake_camoufox(monkeypatch, page)
    monkeypatch.setattr(
        browser_worker, "FETCHER_FACTORY",
        lambda: _fetcher(batch_size=2, fetch_concurrency=2, human_timeout=1.0, ready_timeout=0.5),
    )
    created = client.post("/api/patrol/runs", json={"scope": "selected", "productIds": [product.id]})
    assert created.status_code == 202, created.text
    body = client.get(f"/api/patrol/runs/{created.json()['runId']}").json()
    assert body["status"] == "completed" and body["succeeded"] == 1
    assert body["verification"] is None and body["items"][0]["status"] == "success"
    assert state["seen"] == {
        "status": "waiting_verification", "stage": "waiting_verification",
        "verification": {
            "needHuman": True, "reason": "antibot_challenge", "sku": "30101",
            "message": browser_worker.HUMAN_VERIFY_MESSAGE,
            "tabUrl": "https://www.ozon.ru/product/30101/",
        },
        "itemStatus": "waiting_verification", "message": browser_worker.HUMAN_VERIFY_MESSAGE,
    }
    assert len(managers) == 1 and managers[0].exited == 1
    db_session.expire_all()
    row = db_session.get(PatrolProduct, product.id)
    assert row.patrol_status == "2" and row.patrol_number == 1
    assert row.card_price == "3 000 ₽" and row.sprice == "3 100 ₽"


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
