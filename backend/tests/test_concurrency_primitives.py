"""Shared concurrency primitives: gates, timeouts, limit clamping and backoff."""
from __future__ import annotations

import threading
import time

import pytest

from erp.shared import concurrency


def test_limits_are_clamped_and_invalid_values_fallback(monkeypatch):
    monkeypatch.setenv("CONTENT_OPTIMIZER_BATCH_GLOBAL_CONCURRENCY", "999")
    monkeypatch.setenv("CONTENT_OPTIMIZER_BATCH_STORE_CONCURRENCY", "0")
    monkeypatch.setenv("OZON_STORE_READ_CONCURRENCY", "not-a-number")
    monkeypatch.setenv("AI_TEXT_CONCURRENCY", "-3")
    monkeypatch.setenv("OZON_STORE_WRITE_CONCURRENCY", "5")
    limits = concurrency.limits()
    assert limits["batchGlobal"] == 8
    assert limits["batchPerStore"] == 1
    assert limits["ozonStoreRead"] == 6
    assert limits["aiText"] == 1
    assert limits["ozonStoreWrite"] == 1
    monkeypatch.setenv("OZON_STORE_READ_CONCURRENCY", "99")
    assert concurrency.limits()["ozonStoreRead"] == 6


def test_bounded_gate_timeout_releases_and_tracks_peak():
    gate = concurrency.BoundedGate(1, "unit")
    assert gate.try_acquire() is True
    with pytest.raises(concurrency.GateTimeoutError):
        gate.acquire(timeout=0.05)
    gate.release()
    assert gate.acquire(timeout=0.5) is True
    assert gate.in_use == 1
    gate.release()
    assert gate.in_use == 0
    assert gate.peak == 1


def test_keyed_gate_isolates_stores_and_releases_on_error():
    family = concurrency.KeyedGate(name="store")
    assert family.try_acquire("store-1", 1) is True
    assert family.try_acquire("store-1", 1) is False
    assert family.try_acquire("store-2", 1) is True
    with pytest.raises(RuntimeError):
        with concurrency.keyed_slot("unit_keyed", "store-3", 1, timeout=0.5):
            raise RuntimeError("boom")
    assert family.for_key("store-3").in_use == 0
    family.release("store-1")
    family.release("store-2")
    assert family.try_acquire("store-1", 1) is True
    family.release("store-1")


def test_gate_concurrency_blocking_and_peak():
    concurrency.reset_concurrency_state()
    active = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def worker():
        with concurrency.named_slot("unit_peak", 3, timeout=2):
            with lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
            time.sleep(0.05)
            with lock:
                active["now"] -= 1

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert active["peak"] == 3
    stats = concurrency.gate_stats()
    assert stats["named"]["unit_peak"]["in_use"] == 0
    assert stats["named"]["unit_peak"]["peak"] == 3
    concurrency.reset_concurrency_state()


def test_adaptive_backoff_respects_retry_after_and_caps_jitter():
    assert concurrency.retry_after_seconds("2") == 2.0
    assert concurrency.retry_after_seconds("0.05") == 0.05
    assert concurrency.retry_after_seconds("not-a-date") is None
    assert concurrency.retry_after_seconds("9999") == 60.0
    delay = concurrency.adaptive_backoff(0, "0.2", base=1.0, cap=8.0)
    assert 0.2 <= delay <= 0.22
    for attempt in range(5):
        jittered = concurrency.adaptive_backoff(attempt, None, base=1.0, cap=8.0)
        assert 0.0 <= jittered <= 8.0
    assert concurrency.adaptive_backoff(3, None, base=1.0, cap=8.0, jitter=False) == 8.0
