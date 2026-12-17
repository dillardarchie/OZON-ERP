"""店铺余额币种解析、人民币折算、刷新降级与迁移测试。"""
from __future__ import annotations

from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from erp.modules.pricing import service as pricing_service
from erp.modules.store import service as store_service
from erp.modules.store.models import Store
from erp.shared import ozon_client


def _rub_body(amount=577.72, currency="RUB", *, details_style="list", payments=None):
    detail = {"end_balance_amount": amount}
    if payments is not None:
        detail["payments"] = payments
    result = {
        "cash_flows": [{"currency_code": currency}] if currency is not None else [],
        "details": [detail] if details_style == "list" else detail,
    }
    return {"result": result}


def _mock_ozon(monkeypatch, cash_flow_fn):
    monkeypatch.setattr(ozon_client, "get_key_expiry", lambda **_: {"expires_at": "2027-01-01T00:00:00Z"})
    monkeypatch.setattr(
        ozon_client,
        "get_product_limit",
        lambda **_: {"data": {"daily_create": {"limit": 10, "usage": 1}, "total": {"limit": 100, "usage": 1}}},
    )
    monkeypatch.setattr(ozon_client, "list_warehouses", lambda **_: {"warehouses": [], "has_next": False})
    monkeypatch.setattr(ozon_client, "list_cash_flow", cash_flow_fn)


def _create_api_store(api_client, store_id: str, alias: str, *, currency="CNY", client_id=None, api_key="key"):
    response = api_client.post(
        "/api/stores",
        json={
            "storeId": store_id,
            "alias": alias,
            "currency": currency,
            "clientId": client_id or store_id,
            "apiKey": api_key,
            "authStatus": "active",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


# ===== 解析器 =====


def test_parse_finance_balance_list_and_dict_details():
    for style in ("list", "dict"):
        parsed = store_service.parse_finance_balance_response(
            _rub_body(577.72, "RUB", details_style=style, payments=[{"currency_code": "RUB"}])
        )
        assert parsed["ok"] is True
        assert parsed["amount"] == Decimal("577.72")
        assert parsed["currency"] == "RUB"
        assert parsed["error"] is None
        assert parsed["warning"] is None


def test_parse_finance_balance_amount_types_and_excludes_bool():
    for raw, expected in ((5, Decimal("5")), (12.67, Decimal("12.67")), ("-63.11", Decimal("-63.11"))):
        parsed = store_service.parse_finance_balance_response(_rub_body(raw, "RUB"))
        assert parsed["ok"] is True and parsed["amount"] == expected
    for raw in (True, False, "abc", None, "", float("nan")):
        parsed = store_service.parse_finance_balance_response(_rub_body(raw, "RUB"))
        assert parsed["ok"] is False
        assert parsed["amount"] is None
        assert parsed["error"]


def test_parse_finance_balance_currency_priority_and_payment_fallback():
    # cash_flows[0] wins over payments
    parsed = store_service.parse_finance_balance_response(
        _rub_body(1, "CNY", payments=[{"currency_code": "RUB"}])
    )
    assert parsed["currency"] == "CNY"
    # fallback to single payment currency, trimmed/uppercased
    parsed = store_service.parse_finance_balance_response(
        _rub_body(1, None, payments=[{"currency_code": " rub "}, {"currency_code": "RUB"}])
    )
    assert parsed["currency"] == "RUB"
    assert parsed["warning"] is None
    # multiple payment currencies -> unknown, with warning
    parsed = store_service.parse_finance_balance_response(
        _rub_body(1, None, payments=[{"currency_code": "RUB"}, {"currency_code": "USD"}])
    )
    assert parsed["ok"] is True and parsed["currency"] is None
    assert "balance_currency_missing" in parsed["warning"]
    # no currency anywhere -> unknown, never guessed as RUB/CNY
    parsed = store_service.parse_finance_balance_response(_rub_body(1, None))
    assert parsed["ok"] is True and parsed["currency"] is None
    assert parsed["warning"] == "balance_currency_missing"


def test_parse_finance_balance_empty_details_and_errors():
    for body in (
        {"result": {"cash_flows": [], "details": []}},
        {"result": {"cash_flows": [], "details": None}},
        {"result": {"cash_flows": [], "details": [{}]}},
        {"result": {"cash_flows": [], "details": {}}},
        {"result": {}},
        {},
    ):
        parsed = store_service.parse_finance_balance_response(body)
        assert parsed["ok"] is False
        assert parsed["amount"] is None
        assert parsed["currency"] is None
        assert parsed["error"]


# ===== 折算与舍入 =====


def test_convert_balance_to_cny_rub_rounding_and_negative_zero():
    cases = [
        ("0", "RUB", "12.5", "0.00"),
        ("-0.00", "RUB", "12.5", "0.00"),
        (-63.11, "RUB", 12.5, "-5.05"),
        (12.67, "RUB", 12.5, "1.01"),
        (577.72, "RUB", 12.5, "46.22"),
        (-185.25, "RUB", 12.5, "-14.82"),
        # ROUND_HALF_UP: 0.125 -> 0.13 (banker's rounding would give 0.12)
        ("1", "RUB", "8", "0.13"),
    ]
    for amount, currency, rate, expected in cases:
        result = store_service.convert_balance_to_cny(amount, currency, rate)
        assert result == Decimal(expected), (amount, currency, rate, result)
        assert str(result) != "-0.00"


def test_convert_balance_to_cny_same_currency_and_unsupported():
    assert store_service.convert_balance_to_cny(12.67, "CNY", 12.5) == Decimal("12.67")
    assert store_service.convert_balance_to_cny(12.67, "CNY", None) == Decimal("12.67")
    assert store_service.convert_balance_to_cny(-0.0, "CNY", None) == Decimal("0.00")
    # unsupported currencies never reuse CNY<->RUB rate
    for currency in ("USD", "EUR", "KZT", None, ""):
        assert store_service.convert_balance_to_cny(100, currency, 12.5) is None
    # invalid rates never convert
    for rate in (None, 0, -1, "abc", True, False, float("nan"), float("inf")):
        assert store_service.convert_balance_to_cny(100, "RUB", rate) is None


# ===== store_dict / 存量兼容 / 合同币种隔离 =====


def test_store_dict_balance_currency_null_is_compatible(db_session):
    store = Store(store_id="legacy-1", alias="存量店", currency="CNY", balance_amount=577.72)
    fields = store_service.store_dict(store, balance_ctx={"rate": 12.5, "updatedAt": "2026-12-17 09:00:00"})
    assert fields["balanceAmount"] == 577.72
    assert fields["balanceCurrency"] is None
    assert fields["balanceCnyAmount"] is None
    assert fields["balanceExchangeRate"] is None
    assert fields["balanceRateSource"] == "unavailable"
    assert fields["balanceConvertible"] is False
    # contract currency untouched
    assert fields["currency"] == "CNY"


def test_store_dict_balance_branches():
    rub = Store(store_id="r1", alias="RUB店", currency="CNY", balance_amount=577.72, balance_currency="RUB")
    ctx = {"rate": 12.5, "updatedAt": "2026-12-17 09:00:00", "source": "pricing_config"}
    data = store_service.store_dict(rub, balance_ctx=ctx)
    assert data["balanceCurrency"] == "RUB"
    assert data["balanceCnyAmount"] == 46.22
    assert data["balanceExchangeRate"] == 12.5
    assert data["balanceRateUpdatedAt"] == "2026-12-17 09:00:00"
    assert data["balanceRateSource"] == "pricing_config"
    assert data["balanceConvertible"] is True

    cny = Store(store_id="c1", alias="CNY店", currency="CNY", balance_amount=12.67, balance_currency="CNY")
    data = store_service.store_dict(cny, balance_ctx=ctx)
    assert data["balanceCnyAmount"] == 12.67
    assert data["balanceExchangeRate"] == 1.0
    assert data["balanceRateSource"] == "same_currency"
    assert data["balanceConvertible"] is True

    usd = Store(store_id="u1", alias="USD店", currency="CNY", balance_amount=10, balance_currency="USD")
    data = store_service.store_dict(usd, balance_ctx=ctx)
    assert data["balanceCnyAmount"] is None
    assert data["balanceExchangeRate"] is None
    assert data["balanceRateSource"] == "unavailable"
    assert data["balanceConvertible"] is False

    rub_no_rate = store_service.store_dict(rub, balance_ctx={"rate": None, "updatedAt": None})
    assert rub_no_rate["balanceCnyAmount"] is None
    assert rub_no_rate["balanceRateSource"] == "unavailable"
    assert rub_no_rate["balanceConvertible"] is False


# ===== fetch_store_metrics =====


def test_fetch_metrics_writes_balance_currency_and_period(api_client, db_session, monkeypatch):
    created = _create_api_store(api_client, "5800001", "解析店")
    db_session.commit()
    captured = {}

    def cash_flow(date_from, date_to, *, client_id=None, api_key=None):
        captured["args"] = (date_from, date_to, client_id)
        return _rub_body(577.72, "RUB")

    _mock_ozon(monkeypatch, cash_flow)
    response = api_client.post(f"/api/stores/{created['id']}/metrics")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["balanceAmount"] == 577.72
    assert data["balanceCurrency"] == "RUB"
    assert data["balanceCnyAmount"] == 46.22
    assert data["balanceExchangeRate"] == 12.5
    assert data["balanceRateSource"] == "pricing_config"
    assert data["metricsError"] is None
    assert data["balancePeriod"]

    db_session.expire_all()
    row = db_session.get(Store, created["id"])
    assert row.balance_currency == "RUB"
    assert row.balance_amount == 577.72


def test_refresh_failure_keeps_old_balance_and_currency(api_client, db_session, monkeypatch):
    created = _create_api_store(api_client, "5800002", "失败店")
    db_session.commit()
    _mock_ozon(monkeypatch, lambda *_a, **_k: _rub_body(-63.11, "RUB"))
    first = api_client.post(f"/api/stores/{created['id']}/metrics").json()
    assert first["balanceCurrency"] == "RUB"
    old_period = first["balancePeriod"]

    def boom(*_a, **_k):
        raise RuntimeError("ozon timeout")

    _mock_ozon(monkeypatch, boom)
    failed = api_client.post(f"/api/stores/{created['id']}/metrics")
    assert failed.status_code == 200, failed.text
    data = failed.json()
    assert data["balanceAmount"] == -63.11
    assert data["balanceCurrency"] == "RUB"
    assert data["balanceCnyAmount"] == -5.05
    assert data["balancePeriod"] == old_period
    assert "balance:" in data["metricsError"]
    assert "ozon timeout" in data["metricsError"]

    # 空 details 同样失败：保留旧余额/币种/账期
    _mock_ozon(monkeypatch, lambda *_a, **_k: {"result": {"cash_flows": [], "details": []}})
    empty = api_client.post(f"/api/stores/{created['id']}/metrics").json()
    assert empty["balanceAmount"] == -63.11
    assert empty["balanceCurrency"] == "RUB"
    assert empty["balancePeriod"] == old_period
    assert "balance:" in empty["metricsError"]


def test_missing_currency_keeps_amount_but_marks_warning(api_client, db_session, monkeypatch):
    created = _create_api_store(api_client, "5800003", "未知币种店")
    db_session.commit()
    _mock_ozon(monkeypatch, lambda *_a, **_k: _rub_body(10.5, None))
    data = api_client.post(f"/api/stores/{created['id']}/metrics").json()
    assert data["balanceAmount"] == 10.5
    assert data["balanceCurrency"] is None
    assert data["balanceCnyAmount"] is None
    assert data["balanceRateSource"] == "unavailable"
    assert "balance_currency_missing" in data["metricsError"]


def test_refresh_all_six_stores_partial_failure(api_client, db_session, monkeypatch):
    ids = []
    for index in range(1, 7):
        created = _create_api_store(api_client, f"590000{index}", f"AI-{index}", client_id=f"client-{index}")
        ids.append(created["id"])
    db_session.commit()

    amounts = {"client-1": 0, "client-2": -63.11, "client-3": 12.67,
               "client-4": 577.72, "client-5": -185.25}

    def cash_flow(_from, _to, *, client_id=None, api_key=None):
        if client_id == "client-6":
            raise RuntimeError("balance upstream 500")
        return _rub_body(amounts[client_id], "RUB")

    _mock_ozon(monkeypatch, cash_flow)
    response = api_client.post("/api/stores/refresh-all-metrics")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total"] == 6
    assert data["succeeded"] == 5
    assert data["failed"] == 1
    assert len(data["results"]) == 6
    failed = [item for item in data["results"] if not item["ok"]]
    assert len(failed) == 1
    assert failed[0]["alias"] == "AI-6"
    assert "balance:" in failed[0]["error"]
    assert "balance upstream 500" in failed[0]["balanceError"]
    assert failed[0]["balanceOk"] is False

    ok_items = [item for item in data["results"] if item["ok"]]
    assert {item["alias"] for item in ok_items} == {"AI-1", "AI-2", "AI-3", "AI-4", "AI-5"}
    assert all(item["balanceCurrency"] == "RUB" for item in ok_items)
    by_alias = {item["alias"]: item for item in ok_items}
    assert by_alias["AI-2"]["balanceCnyAmount"] == -5.05
    assert by_alias["AI-4"]["balanceCnyAmount"] == 46.22
    assert by_alias["AI-5"]["balanceCnyAmount"] == -14.82

    listed = api_client.get("/api/stores").json()["list"]
    assert len(listed) == 6
    failed_row = next(row for row in listed if row["alias"] == "AI-6")
    assert failed_row["balanceCurrency"] is None
    assert "balance:" in failed_row["metricsError"]


# ===== 合同币种隔离 / 汇率联动 / 接口字段 =====


def test_contract_currency_change_does_not_change_balance_currency(api_client, db_session, monkeypatch):
    created = _create_api_store(api_client, "5800004", "合同币种店", currency="CNY")
    db_session.commit()
    _mock_ozon(monkeypatch, lambda *_a, **_k: _rub_body(577.72, "RUB"))
    api_client.post(f"/api/stores/{created['id']}/metrics")

    updated = api_client.put(
        f"/api/stores/{created['id']}", json={"currency": "RUB"}
    ).json()
    assert updated["currency"] == "RUB"
    assert updated["balanceCurrency"] == "RUB"
    assert updated["balanceCnyAmount"] == 46.22

    batch = api_client.put("/api/stores/batch/currency", json={"ids": [created["id"]], "currency": "USD"})
    assert batch.status_code == 200
    detail = api_client.get(f"/api/stores/{created['id']}").json()
    assert detail["currency"] == "USD"
    assert detail["balanceCurrency"] == "RUB"
    assert detail["balanceCnyAmount"] == 46.22

    # 扩展精简列表字段集合不变
    item = api_client.get("/api/shops/lists").json()["list"][0]
    assert set(item) == {"id", "storeId", "alias", "currency", "storeGroup", "authStatus", "todayLimit"}


def test_exchange_rate_update_recalculates_and_refreshes_updated_at(api_client, db_session, monkeypatch):
    created = _create_api_store(api_client, "5800005", "汇率店")
    db_session.commit()
    _mock_ozon(monkeypatch, lambda *_a, **_k: _rub_body(577.72, "RUB"))
    api_client.post(f"/api/stores/{created['id']}/metrics")

    before = api_client.get("/api/stores").json()["list"][0]
    assert before["balanceCnyAmount"] == 46.22
    assert before["balanceExchangeRate"] == 12.5
    rate_before = api_client.get("/api/pricing/exchange-rate").json()
    assert rate_before["currencyFrom"] == "CNY"
    assert rate_before["currencyTo"] == "RUB"
    assert rate_before["rate"] == 12.5
    assert rate_before["updatedAt"]

    updated = api_client.post("/api/pricing/exchange-rate", json={"rate": 10})
    assert updated.status_code == 200, updated.text
    assert updated.json()["rate"] == 10
    assert updated.json()["updatedAt"] != rate_before["updatedAt"]

    after = api_client.get("/api/stores").json()["list"][0]
    assert after["balanceCnyAmount"] == 57.77
    assert after["balanceExchangeRate"] == 10
    assert after["balanceRateUpdatedAt"] == updated.json()["updatedAt"]

    usd_price = api_client.put("/api/pricing/config", json={"exchangeRateCnyToRub": 8})
    assert usd_price.status_code == 200
    recalced = api_client.get("/api/stores").json()["list"][0]
    assert recalced["balanceCnyAmount"] == 72.22


def test_store_api_includes_new_balance_fields(api_client, db_session, monkeypatch):
    created = _create_api_store(api_client, "5800006", "字段店")
    db_session.commit()
    _mock_ozon(monkeypatch, lambda *_a, **_k: _rub_body(12.67, "RUB"))
    api_client.post(f"/api/stores/{created['id']}/metrics")
    detail = api_client.get(f"/api/stores/{created['id']}").json()
    expected_keys = {
        "balanceAmount", "balanceCurrency", "balanceCnyAmount", "balanceExchangeRate",
        "balanceRateUpdatedAt", "balanceRateSource", "balanceConvertible", "balancePeriod",
    }
    assert expected_keys.issubset(detail)
    assert detail["balanceAmount"] == 12.67
    assert detail["balanceCurrency"] == "RUB"
    assert detail["balanceCnyAmount"] == 1.01
    assert detail["balanceConvertible"] is True


def test_get_balance_rate_context_degrades_on_pricing_error(db_session, monkeypatch):
    def boom(_session):
        raise RuntimeError("pricing unavailable")

    monkeypatch.setattr(pricing_service, "get_exchange_rate_context", boom)
    ctx = store_service.get_balance_rate_context(db_session)
    assert ctx == {"rate": None, "updatedAt": None, "source": "unavailable"}


# ===== 迁移升降级 =====


def _revision(name):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_store_balance_currency_migration_upgrade_and_downgrade():
    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql(
            "CREATE TABLE stores (id INTEGER PRIMARY KEY, store_id VARCHAR(64), "
            "currency VARCHAR(8), balance_amount FLOAT)"
        )
        conn.exec_driver_sql(
            "INSERT INTO stores (id, store_id, currency, balance_amount) VALUES (1, 's1', 'CNY', 577.72)"
        )
        revision = _revision("0036_store_balance_currency")
        assert revision.revision == "0036_store_balance_currency"
        assert revision.down_revision == "0035_content_optimize_drafts"

        revision.upgrade()
        columns = {col["name"]: col for col in inspect(conn).get_columns("stores")}
        assert "balance_currency" in columns
        assert columns["balance_currency"]["nullable"] is True
        assert conn.exec_driver_sql(
            "SELECT balance_currency, balance_amount FROM stores WHERE id=1"
        ).one() == (None, 577.72)
        conn.exec_driver_sql("UPDATE stores SET balance_currency='RUB' WHERE id=1")
        assert conn.exec_driver_sql(
            "SELECT balance_currency FROM stores WHERE id=1"
        ).scalar_one() == "RUB"

        revision.downgrade()
        assert "balance_currency" not in {col["name"] for col in inspect(conn).get_columns("stores")}
        assert conn.exec_driver_sql("SELECT balance_amount FROM stores WHERE id=1").scalar_one() == 577.72

        revision.upgrade()
        assert "balance_currency" in {col["name"] for col in inspect(conn).get_columns("stores")}


def test_finance_balance_client_uses_date_only_body(monkeypatch):
    captured = {}

    def fake_call(endpoint, body, client_id=None, api_key=None):
        captured["endpoint"] = endpoint
        captured["body"] = body
        return {"total": {"closing_balance": {"value": 0, "currency_code": "RUB"}}}

    monkeypatch.setattr(ozon_client, "_call_ozon_api", fake_call)
    result = ozon_client.get_finance_balance("2026-12-15", "2026-12-31", client_id="c", api_key="k")
    assert captured == {
        "endpoint": "/v1/finance/balance",
        "body": {"date_from": "2026-12-15", "date_to": "2026-12-31"},
    }
    assert result["total"]["closing_balance"]["currency_code"] == "RUB"
