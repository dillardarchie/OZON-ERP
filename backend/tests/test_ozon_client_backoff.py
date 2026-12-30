"""Ozon client read/write classification, backoff, gates and cache safety."""
from __future__ import annotations

import json
import threading
import time

import pytest
import requests

from erp.shared import concurrency, ozon_client


def test_price_import_preserves_per_offer_min_price(monkeypatch):
    calls = []
    monkeypatch.setattr(ozon_client, "_call_ozon_api", lambda *args, **kwargs: calls.append((args, kwargs)) or {})

    ozon_client.update_prices([{
        "offer_id": "OZ1001",
        "price": "20.00",
        "old_price": "25.00",
        "min_price": "12.50",
        "currency_code": "CNY",
    }], client_id="client", api_key="key")

    assert calls[0][0][0] == "/v1/product/import/prices"
    assert calls[0][0][1] == {"prices": [{
        "offer_id": "OZ1001",
        "price": "20.00",
        "currency_code": "CNY",
        "old_price": "25.00",
        "min_price": "12.50",
    }]}


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"result": {"items": [{"id": 1}]}}
        self.headers = headers or {}
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_read_429_retries_with_retry_after_jitter_then_succeeds(monkeypatch):
    responses = [
        _FakeResponse(429, {"message": "rate limit"}, {"Retry-After": "0.05"}),
        _FakeResponse(429, {"message": "rate limit"}, {"Retry-After": "0.05"}),
        _FakeResponse(200, {"items": [{"id": 9}]}),
    ]
    calls = []

    def fake_post(url, **kwargs):
        calls.append(url)
        return responses.pop(0)

    sleeps: list[float] = []
    monkeypatch.setattr(ozon_client.requests, "post", fake_post)
    monkeypatch.setattr(ozon_client.time, "sleep", lambda delay: sleeps.append(delay))
    rows = ozon_client.get_product_info_list([9], client_id="store-a", api_key="key")
    assert rows == [{"id": 9}]
    assert len(calls) == 3
    assert len(sleeps) == 2 and all(delay >= 0.05 for delay in sleeps)
    assert all(delay <= 61 for delay in sleeps)


def test_read_5xx_backoff_uses_jitter_and_respects_attempt_limit(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append(url)
        if len(calls) < 3:
            return _FakeResponse(502, {"message": "bad gateway"})
        return _FakeResponse(200, {"items": [{"id": 5}]})

    sleeps: list[float] = []
    monkeypatch.setattr(ozon_client.requests, "post", fake_post)
    monkeypatch.setattr(ozon_client.time, "sleep", lambda delay: sleeps.append(delay))
    rows = ozon_client.get_product_info_list([5], client_id="store-a", api_key="key")
    assert rows == [{"id": 5}]
    assert len(calls) == 3 and len(sleeps) == 2
    assert all(0 <= delay <= 8.0 for delay in sleeps)

    calls.clear()
    sleeps.clear()

    def always_429(url, **kwargs):
        calls.append(url)
        return _FakeResponse(429, {"message": "rate limit"})

    monkeypatch.setattr(ozon_client.requests, "post", always_429)
    with pytest.raises(ozon_client.OzonAPIError) as excinfo:
        ozon_client.get_product_info_list([5], client_id="store-a", api_key="key")
    assert excinfo.value.status_code == 429
    assert len(calls) == 3


def test_write_endpoints_never_auto_retry_on_429_or_timeout(monkeypatch):
    calls = []
    sleeps: list[float] = []

    def fake_429(url, **kwargs):
        calls.append(url)
        return _FakeResponse(429, {"message": "rate limit"}, {"Retry-After": "1"})

    monkeypatch.setattr(ozon_client.requests, "post", fake_429)
    monkeypatch.setattr(ozon_client.time, "sleep", lambda delay: sleeps.append(delay))
    with pytest.raises(ozon_client.OzonAPIError) as excinfo:
        ozon_client.import_products([{"offer_id": "X"}], client_id="store-a", api_key="key")
    assert excinfo.value.status_code == 429
    assert len(calls) == 1 and sleeps == []

    calls.clear()
    monkeypatch.setattr(
        ozon_client.requests, "post",
        lambda url, **kwargs: calls.append(url) or (_ for _ in ()).throw(requests.exceptions.Timeout()),
    )
    with pytest.raises(ozon_client.OzonAPIError, match="未自动重试"):
        ozon_client.update_product_attributes([{"offer_id": "X"}], client_id="store-a", api_key="key")
    assert len(calls) == 1 and sleeps == []


def test_read_and_write_gates_bound_per_store_peak(monkeypatch):
    monkeypatch.setenv("OZON_STORE_READ_CONCURRENCY", "2")
    monkeypatch.setenv("OZON_STORE_WRITE_CONCURRENCY", "1")
    monkeypatch.setenv("OZON_GLOBAL_CONCURRENCY", "12")
    concurrency.reset_concurrency_state()
    active = {"read": 0, "read_peak": 0, "write": 0, "write_peak": 0}
    lock = threading.Lock()

    def fake_post(url, **kwargs):
        kind = "write" if "product/import" in url else "read"
        with lock:
            active[kind] += 1
            active[f"{kind}_peak"] = max(active[f"{kind}_peak"], active[kind])
        time.sleep(0.06)
        with lock:
            active[kind] -= 1
        return _FakeResponse(200, {"items": [{"id": 1}]})

    monkeypatch.setattr(ozon_client.requests, "post", fake_post)
    threads = []
    for index in range(5):
        thread = threading.Thread(
            target=ozon_client.get_product_info_list,
            args=([index],), kwargs={"client_id": "store-a", "api_key": "key"},
        )
        threads.append(thread)
        thread.start()
    for index in range(3):
        thread = threading.Thread(
            target=ozon_client.import_products,
            args=([{"offer_id": f"X{index}"}],), kwargs={"client_id": "store-a", "api_key": "key"},
        )
        threads.append(thread)
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert active["read_peak"] <= 2 and active["read_peak"] >= 2
    assert active["write_peak"] == 1
    stats = concurrency.gate_stats()
    assert stats["keyed"]["ozon_read"]["store-a"]["peak"] <= 2
    assert stats["keyed"]["ozon_write"]["store-a"]["peak"] == 1
    assert stats["named"]["ozon_global"]["in_use"] == 0
    concurrency.reset_concurrency_state()


def test_cache_file_write_is_atomic_and_thread_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(ozon_client, "CACHE_DIR", tmp_path)
    ozon_client.clear_memory_cache()
    errors: list[str] = []

    def worker(index: int):
        try:
            for round_index in range(10):
                key = f"k{index}-{round_index % 2}"
                ozon_client._cache_set(key, {"index": index, "round": round_index}, ttl=60)
                value = ozon_client._cache_get(key, ttl=60)
                assert value is not None
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert not errors
    for path in tmp_path.glob("*.json"):
        json.loads(path.read_text(encoding="utf-8"))
    assert not list(tmp_path.glob("*.tmp"))
    ozon_client.clear_memory_cache()


def test_rating_by_sku_filters_invalid_and_chunks_without_truncation(monkeypatch):
    captured = []

    def fake_call(endpoint, body, client_id=None, api_key=None, **kwargs):
        captured.append(body["skus"])
        return {"products": [{"sku": sku, "rating": 70.0} for sku in body["skus"]]}

    monkeypatch.setattr(ozon_client, "_call_ozon_api", fake_call)
    raw = [0, -3, "", "abc", 0.0, True, " 101 ", 101, [102, 0, "103"], {"x": 1}]
    raw.extend(range(1000, 1220))
    rows = ozon_client.get_product_content_ratings(raw, client_id="cid", api_key="key")

    assert all(len(chunk) <= 100 for chunk in captured)
    assert len(captured) >= 3
    flattened = [sku for chunk in captured for sku in chunk]
    assert len(flattened) == len(set(flattened))
    assert 0 not in flattened and all(sku > 0 for sku in flattened)
    assert {101, 102, 103}.issubset(set(flattened))
    assert set(range(1000, 1220)).issubset(set(flattened))
    # 返回行拼接完整，不因 >100 被静默截断
    assert {row["sku"] for row in rows} == set(flattened)

    captured.clear()
    assert ozon_client.get_product_content_ratings([0, -1, "x"], client_id="cid", api_key="key") == []
    assert captured == []
