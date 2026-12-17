"""在线商品促销活动详情与退出测试（Ozon HTTP 全部 mock，不执行任何真实写操作）。"""
from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from erp.modules.online_products import promotions, service
from erp.modules.online_products.models import OnlinePromotionExit
from erp.shared import ozon_client
from erp.shared.ozon_client import OzonAPIError


@pytest.fixture(autouse=True)
def _clear_promo_cache():
    promotions.clear_store_cache()
    yield
    promotions.clear_store_cache()


def _create_store(api_client, **overrides):
    payload = {
        "storeId": "store-1",
        "alias": "测试店铺",
        "currency": "CNY",
        "clientId": "cid-1",
        "apiKey": "key-1",
        "authStatus": "active",
    }
    payload.update(overrides)
    return api_client.post("/api/stores", json=payload).json()


def _ozon_info(product_id="1001", offer_id="offer-1"):
    return {
        "id": product_id,
        "offer_id": offer_id,
        "name": "测试商品",
        "primary_image": ["https://img.example/1.jpg"],
        "price": "1200",
        "old_price": "1500",
        "stocks": {"stocks": [{"present": 7}]},
        "sources": [{"source": "ozon", "count": 9}],
        "description_category_id": 17028741,
        "sku": 5678,
        "status": "active",
    }


def _create_item(db_session, store_id=1, product_id="1001", offer_id="offer-1"):
    item = service.upsert(
        db_session,
        service.from_ozon_info(
            _ozon_info(product_id=product_id, offer_id=offer_id),
            store_name="测试店铺",
            store_id=store_id,
        ),
    )
    db_session.commit()
    return item


def _price_item(
    *,
    actions=None,
    currency="CNY",
    color="SUPER",
    sale="1200",
    old="1500",
    promo="1180",
    min_price="1100",
    auto_action=True,
    auto_add=True,
):
    return {
        "offer_id": "offer-1",
        "product_id": 1001,
        "price": {
            "price": sale,
            "old_price": old,
            "marketing_seller_price": promo,
            "min_price": min_price,
            "currency_code": currency,
            "auto_action_enabled": auto_action,
            "auto_add_to_ozon_actions_list_enabled": auto_add,
        },
        "commissions": {},
        "price_indexes": {
            "color_index": color,
            "external_index_data": {"min_price": 900},
        },
        "marketing_actions": {
            "actions": actions or [],
            "current_period_from": "2020-01-01 00:00",
            "current_period_to": "2035-01-02 12:59",
            "ozon_actions_exist": True,
        },
    }


def _marketing_action(title="冬季大促", value=10):
    return {
        "title": title,
        "value": value,
        "date_from": "2020-01-01T00:00:00Z",
        "date_to": "2035-01-01T00:00:00Z",
    }


def _action(
    aid=71342,
    title="冬季大促",
    action_type="DISCOUNT",
    *,
    is_voucher=False,
    is_participating=True,
    start="2020-01-01T00:00:00Z",
    end="2035-01-01T00:00:00Z",
    freeze="",
    discount_type="PERCENT",
    discount_value=10,
):
    return {
        "id": aid,
        "title": title,
        "action_type": action_type,
        "is_voucher_action": is_voucher,
        "is_participating": is_participating,
        "date_start": start,
        "date_end": end,
        "freeze_date": freeze,
        "discount_type": discount_type,
        "discount_value": discount_value,
        "with_targeting": False,
    }


def _product_row(
    pid="1001",
    *,
    action_price="1080",
    max_action_price="1200",
    currency="CNY",
    alert_max_action_price_failed=False,
):
    return {
        "id": int(pid),
        "price": "1200",
        "action_price": {"amount": action_price, "currency": currency},
        "max_action_price": {"amount": max_action_price, "currency": currency},
        "alert_max_action_price": {"amount": "1250", "currency": currency},
        "alert_max_action_price_failed": alert_max_action_price_failed,
        "min_seller_price": {"amount": "1000", "currency": currency},
        "add_mode": "SELLER",
        "stock": 5,
    }


def _exit_body(action_id="71342", title="冬季大促", product_id="1001", request_id=None, confirmed=True):
    return {
        "requestId": request_id or str(uuid4()),
        "actionId": action_id,
        "expectProductId": product_id,
        "expectActionTitle": title,
        "confirmed": confirmed,
    }


def _audit_row(db_session, request_id):
    db_session.expire_all()
    return db_session.get(OnlinePromotionExit, str(request_id))


# ===== price_detail_payload =====


def test_price_detail_payload_promotion_fields_and_index_compat():
    payload = service.price_detail_payload(
        _price_item(actions=[_marketing_action()], color="SUPER", currency="CNY")
    )
    assert payload["promoPrice"] == 1180
    assert payload["currency"] == "CNY"
    assert payload["marketingActions"] == [
        {
            "title": "冬季大促",
            "value": 10,
            "dateFrom": "2020-01-01T00:00:00Z",
            "dateTo": "2035-01-01T00:00:00Z",
        }
    ]
    assert payload["marketingPeriodFrom"] == "2020-01-01 00:00"
    assert payload["marketingPeriodTo"] == "2035-01-02 12:59"
    assert payload["ozonActionsExist"] is True
    assert payload["autoAddToOzonActionsListEnabled"] is True
    assert payload["priceIndexColor"] == "SUPER"
    assert payload["priceIndexKey"] == "SUPER"
    assert payload["priceIndexLabel"] == "超有利"
    assert payload["minPriceValidUntil"] == "2035-01-02 12:59"
    assert payload["autoActionEnabled"] is True

    legacy = service.price_detail_payload(_price_item(actions=[], color="COLOR_INDEX_RED"))
    assert legacy["priceIndexColor"] == "COLOR_INDEX_RED"
    assert legacy["priceIndexKey"] == "RED"
    assert legacy["priceIndexLabel"] == "不利"
    summary = service.promotion_summary_from_price_detail(payload)
    assert summary["hasPromotion"] is True
    assert summary["promotionCount"] == 1
    assert summary["promotionTitles"] == ["冬季大促"]
    # 仅 auto_action_enabled 不能冒充已参与促销活动
    auto_only = service.price_detail_payload(_price_item(actions=[], auto_action=True, promo="0"))
    assert service.promotion_summary_from_price_detail(auto_only)["hasPromotion"] is False


# ===== 详情 =====


def test_promotions_detail_with_active_promo_and_pagination(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    price_calls = []
    list_calls = []
    page_calls = []

    def fake_prices(**kwargs):
        price_calls.append(kwargs)
        return [_price_item(actions=[_marketing_action()])]

    def fake_list(**kwargs):
        list_calls.append(kwargs)
        return [_action()]

    def fake_products(action_id, **kwargs):
        page_calls.append({"action_id": action_id, **kwargs})
        if kwargs.get("last_id"):
            return {"products": [_product_row()], "total": 2, "last_id": ""}
        return {"products": [{"id": 9999}], "total": 2, "last_id": "cursor-2"}

    monkeypatch.setattr(ozon_client, "get_product_prices", fake_prices)
    monkeypatch.setattr(ozon_client, "list_promos", fake_list)
    monkeypatch.setattr(ozon_client, "get_promo_products", fake_products)

    resp = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["source"] == "live"
    assert data["stale"] is False
    assert data["participating"] is True
    assert data["participatingCount"] == 1
    assert data["currency"] == "CNY"
    promo = data["promotions"][0]
    assert promo["actionId"] == "71342"
    assert promo["title"] == "冬季大促"
    assert promo["actionPrice"] == 1080
    assert promo["maxActionPrice"] == 1200
    assert promo["currency"] == "CNY"
    assert promo["exitMode"] == "deactivate"
    assert promo["exitable"] is True
    assert promo["exitDisabledReason"] == ""
    assert data["priceBreakdown"]["sale"] == 1200
    assert data["priceBreakdown"]["old"] == 1500
    assert data["priceBreakdown"]["promo"] == 1180
    assert data["priceBreakdown"]["min"] == 1100
    assert data["priceBreakdown"]["priceIndexColor"] == "SUPER"
    assert data["priceBreakdown"]["priceIndexLabel"] == "超有利"
    assert len(page_calls) == 2
    assert page_calls[0]["last_id"] == ""
    assert page_calls[1]["last_id"] == "cursor-2"
    assert price_calls and list_calls

    # 回写本地 price_detail 缓存（列表可读，不再触发 Ozon）
    listed = api_client.get("/api/online-products").json()["list"][0]
    assert listed["priceDetail"]["marketingActions"][0]["title"] == "冬季大促"

    count_before = len(price_calls) + len(list_calls) + len(page_calls)
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: pytest.fail("列表不应调用 Ozon"))
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: pytest.fail("列表不应调用 Ozon"))
    listed2 = api_client.get("/api/online-products")
    assert listed2.status_code == 200
    assert listed2.json()["list"][0]["priceDetail"]["marketingActions"]
    assert len(price_calls) + len(list_calls) + len(page_calls) == count_before


def test_promotions_detail_no_activity(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [_price_item(actions=[])])
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [])
    monkeypatch.setattr(
        ozon_client,
        "get_promo_products",
        lambda *a, **kw: pytest.fail("无参与活动不应扫描活动商品"),
    )
    resp = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["promotions"] == []
    assert data["participating"] is False
    assert data["participatingCount"] == 0
    assert data["priceBreakdown"]["sale"] == 1200


def test_promotions_detail_unmatched_action_marks_platform_unsupported(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[_marketing_action(title="平台联合促销", value=15)])],
    )
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [_action()])
    monkeypatch.setattr(
        ozon_client,
        "get_promo_products",
        lambda *a, **kw: {"products": [{"id": 9999}], "last_id": "", "total": 1},
    )
    resp = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert resp.status_code == 200
    promo = resp.json()["promotions"][0]
    assert promo["actionId"] is None
    assert promo["title"] == "平台联合促销"
    assert promo["exitable"] is False
    assert promo["exitMode"] == "unsupported"
    assert "暂未解析" not in promo["exitDisabledReason"]
    assert "不支持在 ERP 退出" in promo["exitDisabledReason"]
    assert "Ozon 卖家后台" in promo["exitDisabledReason"]

    # 已解析过（0 匹配）走缓存时同样保持准确说明，不退回“暂未解析”
    cached = api_client.get(f"/api/online-products/{item['id']}/promotions")
    assert cached.status_code == 200
    cached_promo = cached.json()["promotions"][0]
    assert cached.json()["source"] == "cache"
    assert "不支持在 ERP 退出" in cached_promo["exitDisabledReason"]


def test_promotions_detail_resolution_failure_keeps_unresolved_reason(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[_marketing_action(title="未解析活动", value=15)])],
    )
    monkeypatch.setattr(
        ozon_client,
        "list_promos",
        lambda **kw: (_ for _ in ()).throw(OzonAPIError("upstream 500", 500)),
    )
    resp = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["degraded"] is True
    assert "活动归属解析失败" in data["message"]
    promo = data["promotions"][0]
    assert promo["actionId"] is None
    assert promo["exitable"] is False
    assert "暂未解析" in promo["exitDisabledReason"]


def test_promotions_detail_real_installment_shape_not_in_v1_actions(api_client, db_session, monkeypatch):
    """复现真实探测：商品 1793（7180990929）3 条 РК. Рассрочка 不在 /v1/actions + /v2/actions/products 中。"""
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"], product_id="7180990929", offer_id="AI-S-6443336156")
    installment_titles = [
        "РК. Рассрочка 0-0-4",
        "РК. Рассрочка 0-0-12 до 31.12.2026",
        "РК. Рассрочка 0-0-6 до 20.01.2027",
    ]
    marketing = [_marketing_action(title=title, value=value) for title, value in zip(installment_titles, (4, 12, 6))]
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [_price_item(actions=marketing)])
    real_actions = [
        {
            "id": 1977747,
            "title": "Эластичный бустинг. Без ограничения срока действия",
            "action_type": "ELASTIC_BOOSTING",
            "date_start": "2025-03-19T21:00:44Z",
            "date_end": "2027-12-31T20:59:59Z",
            "is_participating": True,
            "participating_products_count": 1,
            "potential_products_count": 353,
            "freeze_date": "",
            "is_voucher_action": False,
            "discount_type": "CURRENCY",
            "discount_value": 0,
        },
        {
            "id": 4572523,
            "title": "Новогодний супербустинг",
            "action_type": "STOCK_DISCOUNT",
            "date_start": "2026-12-09T21:00:00Z",
            "date_end": "2027-01-12T20:59:59Z",
            "is_participating": True,
            "participating_products_count": 1,
            "potential_products_count": 2,
            "freeze_date": "",
            "is_voucher_action": False,
            "discount_type": "CURRENCY",
            "discount_value": 0,
        },
    ]
    other_product = _product_row(pid="6732665803", action_price="38", max_action_price="56.21")
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: real_actions)
    monkeypatch.setattr(
        ozon_client,
        "get_promo_products",
        lambda action_id, **kw: {"products": [other_product], "last_id": "", "total": 1},
    )
    monkeypatch.setattr(
        ozon_client,
        "deactivate_promo_products",
        lambda *a, **kw: pytest.fail("详情只读探测不应调用写接口"),
    )
    monkeypatch.setattr(
        ozon_client,
        "update_promo_products",
        lambda *a, **kw: pytest.fail("详情只读探测不应调用写接口"),
    )

    resp = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["degraded"] is False
    assert data["participatingCount"] == 3
    for index, title in enumerate(installment_titles):
        promo = data["promotions"][index]
        assert promo["title"] == title
        assert promo["actionId"] is None
        assert promo["exitMode"] == "unsupported"
        assert promo["exitable"] is False
        assert "分期" in promo["exitDisabledReason"]
        assert "Ozon 卖家后台" in promo["exitDisabledReason"]
        assert "暂未解析" not in promo["exitDisabledReason"]


def test_promotions_detail_real_boost_shape_resolves_action_id(api_client, db_session, monkeypatch):
    """真实 Boost 形态：ELASTIC_BOOSTING / STOCK_DISCOUNT 标题含 бустинг，匹配后可得 actionId 且可调价退出。"""
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"], product_id="1001", offer_id="offer-1")
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[_marketing_action(title="Новогодний супербустинг", value=0)])],
    )
    actions = [
        {
            "id": 1977747,
            "title": "Эластичный бустинг. Без ограничения срока действия",
            "action_type": "ELASTIC_BOOSTING",
            "date_start": "2025-03-19T21:00:44Z",
            "date_end": "2027-12-31T20:59:59Z",
            "is_participating": True,
            "freeze_date": "",
            "is_voucher_action": False,
            "discount_type": "CURRENCY",
            "discount_value": 0,
        },
        {
            "id": 4572523,
            "title": "Новогодний супербустинг",
            "action_type": "STOCK_DISCOUNT",
            "date_start": "2026-12-09T21:00:00Z",
            "date_end": "2027-01-12T20:59:59Z",
            "is_participating": True,
            "freeze_date": "",
            "is_voucher_action": False,
            "discount_type": "CURRENCY",
            "discount_value": 0,
        },
    ]
    product = _product_row(pid="1001", action_price="38", max_action_price="39", currency="CNY")
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: actions)
    monkeypatch.setattr(
        ozon_client,
        "get_promo_products",
        lambda action_id, **kw: {
            "products": [product] if action_id == 4572523 else [{"id": 9999}],
            "last_id": "",
            "total": 1,
        },
    )
    resp = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert resp.status_code == 200, resp.text
    promos = resp.json()["promotions"]
    matched = next(p for p in promos if p["title"] == "Новогодний супербустинг")
    assert matched["actionId"] == "4572523"
    assert matched["actionType"] == "STOCK_DISCOUNT"
    assert matched["exitMode"] == "price_raise"
    assert matched["exitable"] is True
    assert matched["maxActionPrice"] == 39.0
    assert matched["actionPrice"] == 38.0
    assert matched["exitDisabledReason"] == ""


def test_promotions_detail_stale_and_no_cache_502(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [_price_item(actions=[_marketing_action()])])
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [_action()])
    monkeypatch.setattr(ozon_client, "get_promo_products", lambda *a, **kw: {"products": [_product_row()], "last_id": "", "total": 1})
    first = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert first.status_code == 200
    assert first.json()["stale"] is False

    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: (_ for _ in ()).throw(OzonAPIError("upstream 500", 500)),
    )
    stale = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert stale.status_code == 200
    stale_data = stale.json()
    assert stale_data["stale"] is True
    assert stale_data["source"] == "cache"
    assert "缓存" in stale_data["message"]
    assert stale_data["priceBreakdown"]["sale"] == 1200

    # 无缓存商品：502
    item2 = _create_item(db_session, store_id=store["id"], product_id="1002", offer_id="offer-2")
    fail = api_client.get(f"/api/online-products/{item2['id']}/promotions", params={"refresh": "true"})
    assert fail.status_code == 502
    body = fail.json()
    assert body["code"] == "OZON_UPSTREAM_ERROR"
    assert "获取促销信息失败" in body["detail"]


def test_promotions_detail_errors_missing_credentials_403_429(api_client, db_session, monkeypatch):
    no_cred_store = _create_store(api_client, storeId="store-nocred", alias="无凭证店铺", clientId="", apiKey="")
    item_no_cred = _create_item(db_session, store_id=no_cred_store["id"], product_id="2001", offer_id="offer-2001")
    resp = api_client.get(f"/api/online-products/{item_no_cred['id']}/promotions", params={"refresh": "true"})
    assert resp.status_code == 401
    assert resp.json()["code"] == "CREDENTIALS_MISSING"

    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: (_ for _ in ()).throw(OzonAPIError("forbidden", 403)),
    )
    forbidden = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert forbidden.status_code == 403
    assert forbidden.json()["code"] == "OZON_FORBIDDEN"
    assert "权限" in forbidden.json()["detail"]

    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: (_ for _ in ()).throw(OzonAPIError("rate limited", 429)),
    )
    limited = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert limited.status_code == 429
    assert limited.json()["code"] == "OZON_RATE_LIMITED"
    assert "稍后重试" in limited.json()["detail"]


def test_promotions_detail_not_found(api_client):
    resp = api_client.get("/api/online-products/9999/promotions", params={"refresh": "true"})
    assert resp.status_code == 404
    assert resp.json()["code"] == "ITEM_NOT_FOUND"


# ===== 退出 =====


def _wire_voucher(monkeypatch, *, action=None, product=None):
    state = {"exited": False, "deactivate_calls": []}
    action = action or _action(title="优惠码活动", action_type="VOUCHER", is_voucher=True, is_participating=True)
    product = product or _product_row()

    def fake_prices(**kwargs):
        return [_price_item(actions=[] if state["exited"] else [_marketing_action(title=action["title"])])]

    def fake_list(**kwargs):
        return [action]

    def fake_products(aid, **kwargs):
        if state["exited"]:
            return {"products": [], "last_id": "", "total": 0}
        return {"products": [product], "last_id": "", "total": 1}

    def fake_deactivate(action_id, product_ids, **kwargs):
        state["deactivate_calls"].append({"action_id": action_id, "product_ids": product_ids, **kwargs})
        state["exited"] = True
        return {"product_ids": list(product_ids)}

    monkeypatch.setattr(ozon_client, "get_product_prices", fake_prices)
    monkeypatch.setattr(ozon_client, "list_promos", fake_list)
    monkeypatch.setattr(ozon_client, "get_promo_products", fake_products)
    monkeypatch.setattr(ozon_client, "deactivate_promo_products", fake_deactivate)
    return state


def test_exit_voucher_success_and_audit(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    state = _wire_voucher(monkeypatch)
    body = _exit_body(title="优惠码活动")
    resp = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "succeeded"
    assert data["exitMode"] == "deactivate"
    assert data["actionTitle"] == "优惠码活动"
    assert data["promotions"]["promotions"] == []
    assert data["promotions"]["participating"] is False
    assert data["priceDetail"]["marketingActions"] == []
    assert len(state["deactivate_calls"]) == 1
    call = state["deactivate_calls"][0]
    assert call["action_id"] == 71342 and isinstance(call["action_id"], int)
    assert call["product_ids"] == ["1001"]

    row = _audit_row(db_session, body["requestId"])
    assert row is not None
    assert row.status == "succeeded"
    assert row.exit_mode == "deactivate"
    assert row.action_id == "71342"
    assert row.action_title == "优惠码活动"
    assert row.action_type == "VOUCHER"
    assert row.request_hash and len(row.request_hash) == 64
    assert row.request_payload["requestId"] == body["requestId"]
    assert row.finished_at is not None

    refreshed = api_client.get(f"/api/online-products/{item['id']}").json()
    assert refreshed["priceDetail"]["marketingActions"] == []

    status = api_client.get(f"/api/online-products/{item['id']}/promotions/exits/{body['requestId']}")
    assert status.status_code == 200
    assert status.json()["status"] == "succeeded"


def test_exit_boosting_price_raise_success(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    action = _action(title="弹性加速", action_type="ELASTIC_BOOSTING", is_voucher=False)
    product = _product_row(max_action_price="1200")
    state = {"exited": False, "update_calls": [], "deactivate_calls": []}

    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[] if state["exited"] else [_marketing_action(title="弹性加速")])],
    )
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [action])
    monkeypatch.setattr(
        ozon_client,
        "get_promo_products",
        lambda *a, **kw: {"products": [] if state["exited"] else [product], "last_id": "", "total": 0 if state["exited"] else 1},
    )

    def fake_update(action_id, products, **kwargs):
        state["update_calls"].append({"action_id": action_id, "products": products, **kwargs})
        state["exited"] = True
        return {
            "active_product_ids": [],
            "deactivated_product_ids": ["1001"],
            "rejected": [],
            "warnings": [],
        }

    monkeypatch.setattr(ozon_client, "update_promo_products", fake_update)
    monkeypatch.setattr(
        ozon_client,
        "deactivate_promo_products",
        lambda *a, **kw: state["deactivate_calls"].append((a, kw)) or pytest.fail("boost 不应调用 deactivate"),
    )
    body = _exit_body(title="弹性加速")
    resp = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "succeeded"
    assert data["exitMode"] == "price_raise"
    assert len(state["update_calls"]) == 1
    call = state["update_calls"][0]
    assert call["action_id"] == 71342
    sent = call["products"][0]
    assert sent["product_id"] == 1001
    assert isinstance(sent["action_price"]["amount"], str)
    assert float(sent["action_price"]["amount"]) >= 1200
    assert sent["action_price"]["currency"] == "CNY"
    row = _audit_row(db_session, body["requestId"])
    assert row.status == "succeeded"
    assert row.exit_mode == "price_raise"


def test_exit_boosting_reject_and_deactivate_not_removed_fail_without_cache_change(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    service.update_local(
        db_session,
        item["id"],
        {"priceDetail": service.price_detail_payload(_price_item(actions=[_marketing_action(title="优惠码活动")]))},
    )
    db_session.commit()
    action = _action(title="优惠码活动", action_type="VOUCHER", is_voucher=True)
    product = _product_row()
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[_marketing_action(title="优惠码活动")])],
    )
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [action])
    monkeypatch.setattr(ozon_client, "get_promo_products", lambda *a, **kw: {"products": [product], "last_id": "", "total": 1})
    monkeypatch.setattr(ozon_client, "deactivate_promo_products", lambda action_id, product_ids, **kw: {"product_ids": []})

    body = _exit_body(title="优惠码活动")
    resp = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert resp.status_code == 502
    assert resp.json()["code"] == "OZON_REJECTED"
    assert "未移除" in resp.json()["detail"]
    row = _audit_row(db_session, body["requestId"])
    assert row.status == "failed" and row.error_code == "OZON_REJECTED"
    cached = api_client.get(f"/api/online-products/{item['id']}").json()["priceDetail"]
    assert cached["marketingActions"][0]["title"] == "优惠码活动"

    # boosting: rejected 指向该商品
    item2 = _create_item(db_session, store_id=store["id"], product_id="1002", offer_id="offer-2")
    service.update_local(
        db_session,
        item2["id"],
        {"priceDetail": service.price_detail_payload(_price_item(actions=[_marketing_action(title="最大加速")]))},
    )
    db_session.commit()
    boost_action = _action(title="最大加速", action_type="MAX_BOOSTING", is_voucher=False)
    boost_product = _product_row("1002", max_action_price="1300")
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[_marketing_action(title="最大加速")])],
    )
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [boost_action])
    monkeypatch.setattr(
        ozon_client,
        "get_promo_products",
        lambda *a, **kw: {"products": [boost_product], "last_id": "", "total": 1},
    )
    monkeypatch.setattr(
        ozon_client,
        "update_promo_products",
        lambda action_id, products, **kw: {
            "active_product_ids": [],
            "deactivated_product_ids": ["1002"],
            "rejected": [{"product_id": 1002, "reason": "price is too low"}],
            "warnings": [],
        },
    )
    body2 = _exit_body(title="最大加速", product_id="1002")
    resp2 = api_client.post(f"/api/online-products/{item2['id']}/promotions/exit", json=body2)
    assert resp2.status_code == 502
    assert resp2.json()["code"] == "OZON_REJECTED"
    assert "拒绝" in resp2.json()["detail"]
    row2 = _audit_row(db_session, body2["requestId"])
    assert row2.status == "failed" and row2.exit_mode == "price_raise"
    cached2 = api_client.get(f"/api/online-products/{item2['id']}").json()["priceDetail"]
    assert cached2["marketingActions"][0]["title"] == "最大加速"


def test_exit_ordinary_discount_deactivate_requires_readback_removal(api_client, db_session, monkeypatch):
    """普通折扣：deactivate 响应虽含 product_id，但回读仍在活动 → 明确失败，前端不假成功。"""
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    service.update_local(
        db_session,
        item["id"],
        {"priceDetail": service.price_detail_payload(_price_item(actions=[_marketing_action(title="普通折扣")]))},
    )
    db_session.commit()
    action = _action(title="普通折扣", action_type="DISCOUNT", is_voucher=False)
    product = _product_row()
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[_marketing_action(title="普通折扣")])],
    )
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [action])
    monkeypatch.setattr(ozon_client, "get_promo_products", lambda *a, **kw: {"products": [product], "last_id": "", "total": 1})
    monkeypatch.setattr(ozon_client, "deactivate_promo_products", lambda action_id, product_ids, **kw: {"product_ids": list(product_ids)})
    body = _exit_body(title="普通折扣")
    resp = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert resp.status_code == 409
    assert resp.json()["code"] == "OZON_REJECTED"
    assert "普通折扣" in resp.json()["detail"]
    row = _audit_row(db_session, body["requestId"])
    assert row.status == "failed"
    cached = api_client.get(f"/api/online-products/{item['id']}").json()["priceDetail"]
    assert cached["marketingActions"][0]["title"] == "普通折扣"


def test_exit_boost_without_limit_rejected_and_detail_frozen_reason(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    action = _action(title="弹性加速", action_type="ELASTIC_BOOSTING", is_voucher=False)
    product = {
        "id": 1001,
        "price": "1200",
        "action_price": {"amount": "1080", "currency": "CNY"},
        "max_action_price": None,
        "alert_max_action_price": None,
        "min_seller_price": {"amount": "1000", "currency": "CNY"},
    }
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[_marketing_action(title="弹性加速")])],
    )
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [action])
    monkeypatch.setattr(ozon_client, "get_promo_products", lambda *a, **kw: {"products": [product], "last_id": "", "total": 1})
    monkeypatch.setattr(ozon_client, "update_promo_products", lambda *a, **kw: pytest.fail("无明确限价不应调价"))
    body = _exit_body(title="弹性加速")
    resp = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert resp.status_code == 409
    assert resp.json()["code"] == "PROMO_NOT_EXITABLE"
    assert "限价" in resp.json()["detail"]
    assert _audit_row(db_session, body["requestId"]).status == "failed"

    # 详情：冻结活动 exitable=false 且给出中文原因（清掉上一步核验写入的店铺短缓存）
    promotions.clear_store_cache()
    frozen = _action(title="冻结活动", freeze="2030-01-01T00:00:00Z")
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [frozen])
    monkeypatch.setattr(ozon_client, "get_promo_products", lambda *a, **kw: {"products": [_product_row()], "last_id": "", "total": 1})
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[_marketing_action(title="冻结活动")])],
    )
    detail = api_client.get(f"/api/online-products/{item['id']}/promotions", params={"refresh": "true"})
    assert detail.status_code == 200
    promo = detail.json()["promotions"][0]
    assert promo["status"] == "frozen"
    assert promo["exitable"] is False
    assert promo["exitMode"] == "unsupported"
    assert "冻结" in promo["exitDisabledReason"]


def test_exit_ozon_error_409_and_rate_limit(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    action = _action(title="优惠码活动", action_type="VOUCHER", is_voucher=True)
    product = _product_row()
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [_price_item(actions=[_marketing_action(title="优惠码活动")])])
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [action])
    monkeypatch.setattr(ozon_client, "get_promo_products", lambda *a, **kw: {"products": [product], "last_id": "", "total": 1})

    calls = {"n": 0}

    def fake_deactivate(action_id, product_ids, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OzonAPIError("Ozon API 错误: conflict", 409)
        raise OzonAPIError("Ozon API 错误: too many requests", 429)

    monkeypatch.setattr(ozon_client, "deactivate_promo_products", fake_deactivate)
    body = _exit_body(title="优惠码活动")
    resp = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert resp.status_code == 409
    assert resp.json()["code"] == "OZON_REJECTED"
    assert "Ozon 拒绝退出促销" in resp.json()["detail"]
    assert _audit_row(db_session, body["requestId"]).status == "failed"

    body2 = _exit_body(title="优惠码活动")
    resp2 = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body2)
    assert resp2.status_code == 429
    assert resp2.json()["code"] == "OZON_RATE_LIMITED"
    assert resp2.headers.get("retry-after") == "30"
    assert calls["n"] == 2  # 每次请求只调用一次写接口，不自动重试
    row2 = _audit_row(db_session, body2["requestId"])
    assert row2.status == "failed" and row2.error_code == "OZON_RATE_LIMITED"


def test_exit_timeout_unknown_504_blocks_retry(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    action = _action(title="优惠码活动", action_type="VOUCHER", is_voucher=True)
    product = _product_row()
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [_price_item(actions=[_marketing_action(title="优惠码活动")])])
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [action])
    monkeypatch.setattr(ozon_client, "get_promo_products", lambda *a, **kw: {"products": [product], "last_id": "", "total": 1})
    write_calls = []

    def fake_deactivate(action_id, product_ids, **kw):
        write_calls.append((action_id, product_ids))
        raise OzonAPIError("Ozon API 请求超时（未自动重试）", None)

    monkeypatch.setattr(ozon_client, "deactivate_promo_products", fake_deactivate)
    body = _exit_body(title="优惠码活动")
    resp = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert resp.status_code == 504
    data = resp.json()
    assert data["code"] == "OZON_TIMEOUT_UNKNOWN"
    assert data["status"] == "unknown"
    assert data["requestId"] == body["requestId"]
    row = _audit_row(db_session, body["requestId"])
    assert row.status == "unknown"
    assert row.error_code == "OZON_TIMEOUT_UNKNOWN"
    assert len(write_calls) == 1

    # 同 requestId 再次提交：进行中/待确认，不重发写请求
    again = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert again.status_code == 409
    assert again.json()["code"] == "EXIT_IN_PROGRESS"
    # 不同 requestId 同商品同活动：同样被阻止
    other = api_client.post(
        f"/api/online-products/{item['id']}/promotions/exit",
        json=_exit_body(title="优惠码活动"),
    )
    assert other.status_code == 409
    assert other.json()["code"] == "EXIT_IN_PROGRESS"
    assert len(write_calls) == 1

    status = api_client.get(f"/api/online-products/{item['id']}/promotions/exits/{body['requestId']}")
    assert status.status_code == 200
    assert status.json()["status"] == "unknown"


def test_exit_idempotent_same_request_only_one_write(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    state = _wire_voucher(monkeypatch)
    body = _exit_body(title="优惠码活动")
    first = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert first.status_code == 200, first.text
    second = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert second.status_code == 200, second.text
    assert len(state["deactivate_calls"]) == 1
    assert second.json()["status"] == "succeeded"
    assert second.json()["requestId"] == body["requestId"]

    # 同 requestId 不同请求指纹：409
    changed = _exit_body(title="另一个活动")
    changed["requestId"] = body["requestId"]
    conflict = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=changed)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "ALREADY_CHANGED"
    assert len(state["deactivate_calls"]) == 1


def test_exit_already_out_is_idempotent_success_without_write(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    action = _action(title="优惠码活动", action_type="VOUCHER", is_voucher=True)
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [_price_item(actions=[])])
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [action])
    monkeypatch.setattr(ozon_client, "get_promo_products", lambda *a, **kw: {"products": [], "last_id": "", "total": 0})
    monkeypatch.setattr(
        ozon_client,
        "deactivate_promo_products",
        lambda *a, **kw: pytest.fail("已在活动外不应调用写接口"),
    )
    body = _exit_body(title="优惠码活动")
    resp = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "succeeded"
    assert data["alreadyExited"] is True
    assert "无需退出" in data["message"]
    row = _audit_row(db_session, body["requestId"])
    assert row.status == "succeeded"


def test_exit_frozen_ended_unsupported_not_exitable_without_write(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    product = _product_row()
    monkeypatch.setattr(
        ozon_client,
        "get_product_prices",
        lambda **kw: [_price_item(actions=[_marketing_action(title="活动")])],
    )
    monkeypatch.setattr(
        ozon_client,
        "get_promo_products",
        lambda *a, **kw: {"products": [product], "last_id": "", "total": 1},
    )
    monkeypatch.setattr(
        ozon_client,
        "deactivate_promo_products",
        lambda *a, **kw: pytest.fail("不可退出时不应调用写接口"),
    )
    monkeypatch.setattr(
        ozon_client,
        "update_promo_products",
        lambda *a, **kw: pytest.fail("不可退出时不应调用写接口"),
    )

    cases = [
        (_action(title="冻结活动", freeze="2030-01-01T00:00:00Z"), "冻结"),
        (_action(title="已结束活动", start="2019-01-01T00:00:00Z", end="2020-01-01T00:00:00Z"), "已结束"),
        (_action(title="未知类型", action_type="MYSTERY_PROMO"), "不支持"),
    ]
    for action, expected in cases:
        monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [action])
        body = _exit_body(title=action["title"])
        resp = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
        assert resp.status_code == 409, (action["title"], resp.text)
        assert resp.json()["code"] == "PROMO_NOT_EXITABLE"
        assert expected in resp.json()["detail"]
        row = _audit_row(db_session, body["requestId"])
        assert row.status == "failed" and row.error_code == "PROMO_NOT_EXITABLE"


def test_exit_confirmation_and_expectation_guards(api_client, db_session, monkeypatch):
    store = _create_store(api_client)
    item = _create_item(db_session, store_id=store["id"])
    monkeypatch.setattr(
        ozon_client,
        "list_promos",
        lambda **kw: pytest.fail("确认保护失败时不应调用 Ozon"),
    )
    monkeypatch.setattr(
        ozon_client,
        "deactivate_promo_products",
        lambda *a, **kw: pytest.fail("确认保护失败时不应调用 Ozon 写"),
    )
    # confirmed=false → 422
    resp = api_client.post(
        f"/api/online-products/{item['id']}/promotions/exit",
        json=_exit_body(confirmed=False),
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "VALIDATION_ERROR"
    # 缺 expectProductId → 422（Pydantic）
    missing = _exit_body()
    missing.pop("expectProductId")
    assert api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=missing).status_code == 422
    # expectProductId 不符 → 409
    mismatch = api_client.post(
        f"/api/online-products/{item['id']}/promotions/exit",
        json=_exit_body(product_id="9999"),
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "PRODUCT_MISMATCH"

    # expectActionTitle 不符：实时核验到活动标题变化 → 409 ALREADY_CHANGED，不写
    action = _action(title="当前活动名")
    product = _product_row()
    monkeypatch.setattr(ozon_client, "get_product_prices", lambda **kw: [_price_item(actions=[_marketing_action(title="当前活动名")])])
    monkeypatch.setattr(ozon_client, "list_promos", lambda **kw: [action])
    monkeypatch.setattr(ozon_client, "get_promo_products", lambda *a, **kw: {"products": [product], "last_id": "", "total": 1})
    body = _exit_body(title="旧活动名")
    changed = api_client.post(f"/api/online-products/{item['id']}/promotions/exit", json=body)
    assert changed.status_code == 409
    assert changed.json()["code"] == "ALREADY_CHANGED"
    assert _audit_row(db_session, body["requestId"]).status == "failed"


# ===== 迁移与 Ozon 客户端封装 =====


def test_online_promotion_exits_table_created_in_metadata(db_session):
    inspector = inspect(db_session.get_bind())
    assert "online_promotion_exits" in inspector.get_table_names()
    columns = {c["name"] for c in inspector.get_columns("online_promotion_exits")}
    assert {
        "id", "store_id", "online_product_id", "ozon_product_id", "offer_id",
        "action_id", "action_title", "action_type", "exit_mode", "status",
        "request_hash", "request_payload", "response_payload", "error_code",
        "error_message", "operator", "created_at", "finished_at",
    }.issubset(columns)


def test_migration_0038_upgrade_downgrade():
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0038_online_promotion_exits.py"
    spec = spec_from_file_location("0038_online_promotion_exits", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "0038_online_promotion_exits"
    assert module.down_revision == "0037_content_optimize_score_sync"

    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.upgrade()
        inspector = inspect(conn)
        assert "online_promotion_exits" in inspector.get_table_names()
        columns = {c["name"] for c in inspector.get_columns("online_promotion_exits")}
        assert {"id", "request_payload", "response_payload", "status", "created_at", "finished_at"}.issubset(columns)
        indexes = {i["name"]: i for i in inspector.get_indexes("online_promotion_exits")}
        assert indexes["ux_online_promotion_exits_request_id"]["unique"]
        assert indexes["ix_online_promotion_exits_store_product_created"]["column_names"] == [
            "store_id", "ozon_product_id", "created_at",
        ]
        assert "ix_online_promotion_exits_status" in indexes
        conn.exec_driver_sql(
            "INSERT INTO online_promotion_exits(id, online_product_id, status, request_payload) "
            "VALUES ('rid-1', 1, 'succeeded', '{\"actionId\":\"1\"}')"
        )
        assert conn.exec_driver_sql(
            "SELECT status FROM online_promotion_exits WHERE id='rid-1'"
        ).scalar_one() == "succeeded"

        module.downgrade()
        assert "online_promotion_exits" not in inspect(conn).get_table_names()
        module.upgrade()
        assert "online_promotion_exits" in inspect(conn).get_table_names()


def test_ozon_client_promo_wrappers(monkeypatch):
    class FakeResp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code
            self.text = str(payload)

        def json(self):
            return self._payload

    http_calls = []

    def fake_get(url, **kwargs):
        http_calls.append(("GET", url, kwargs))
        return FakeResp({"result": [{"id": 1, "title": "x"}]})

    def fake_post(url, **kwargs):
        http_calls.append(("POST", url, kwargs))
        return FakeResp({"products": [{"id": 1001}], "total": 1, "last_id": ""})

    monkeypatch.setattr(ozon_client.requests, "get", fake_get)
    monkeypatch.setattr(ozon_client.requests, "post", fake_post)

    actions = ozon_client.list_promos(client_id="cid", api_key="key")
    assert actions == [{"id": 1, "title": "x"}]
    assert http_calls[-1][0] == "GET" and http_calls[-1][1].endswith("/v1/actions")
    assert "json" not in http_calls[-1][2]
    assert http_calls[-1][2]["headers"]["Client-Id"] == "cid"

    products = ozon_client.get_promo_products(71342, limit=200, last_id="c1", client_id="cid", api_key="key")
    assert products["products"] == [{"id": 1001}]
    post_call = http_calls[-1]
    assert post_call[0] == "POST" and post_call[1].endswith("/v2/actions/products")
    assert post_call[2]["json"] == {"action_id": 71342, "limit": 100, "last_id": "c1"}

    captured = {}
    real_call = ozon_client._call_ozon_api

    def capture(endpoint, body=None, client_id=None, api_key=None, **kwargs):
        captured[endpoint] = {"body": body, "client_id": client_id, "api_key": api_key, **kwargs}
        if endpoint == "/v2/actions/products/deactivate":
            return {"product_ids": ["1001"]}
        if endpoint == "/v1/actions/products/update":
            return {"deactivated_product_ids": ["1001"], "rejected": [], "warnings": []}
        return {}

    monkeypatch.setattr(ozon_client, "_call_ozon_api", capture)
    assert ozon_client.deactivate_promo_products(71342, ["1001"], client_id="cid", api_key="key") == {
        "product_ids": ["1001"]
    }
    deactivate_call = captured["/v2/actions/products/deactivate"]
    assert deactivate_call["max_attempts"] == 1
    assert deactivate_call["body"] == {"action_id": 71342, "product_ids": ["1001"]}

    ozon_client.update_promo_products(
        71342,
        [{"product_id": 1001, "action_price": {"amount": 1200, "currency": "CNY"}}],
        client_id="cid",
        api_key="key",
    )
    update_call = captured["/v1/actions/products/update"]
    assert update_call["max_attempts"] == 1
    assert update_call["body"]["action_id"] == 71342
    assert update_call["body"]["products"][0]["action_price"] == {"amount": "1200", "currency": "CNY"}

    # 429 不吞错
    monkeypatch.setattr(
        ozon_client.requests,
        "get",
        lambda url, **kwargs: FakeResp({"message": "too many requests"}, status_code=429),
    )
    with pytest.raises(OzonAPIError) as exc_info:
        real_call("/v1/actions", None, "cid", "key", method="GET", max_attempts=1)
    assert exc_info.value.status_code == 429
    assert "too many" in exc_info.value.message
