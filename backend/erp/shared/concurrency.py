"""Process-level concurrency primitives and adaptive backoff helpers.

All external resource limits (Ozon read/write, AI text/vision/image, local
image/video processing, content-optimizer batch slots) are enforced through the
small, thread-safe gates in this module.  Limits are read from environment
variables via :mod:`erp.core.config` and clamped to safe ranges; every blocking
acquire takes a timeout so a saturated resource can never stall a worker
forever.  Callers must release in ``finally`` (the ``*_slot`` context managers
do this automatically).
"""
from __future__ import annotations

import email.utils
import random
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from ..core import config as core_config


class GateTimeoutError(RuntimeError):
    """Raised when a concurrency gate slot cannot be acquired in time."""


class BoundedGate:
    """Thread-safe count gate with a configurable limit and peak tracking."""

    def __init__(self, limit: int, name: str = ""):
        self.name = name
        self._condition = threading.Condition()
        self._limit = max(1, int(limit))
        self._in_use = 0
        self._waiting = 0
        self._peak = 0

    def set_limit(self, limit: int) -> None:
        new_limit = max(1, int(limit))
        with self._condition:
            if new_limit != self._limit:
                self._limit = new_limit
                self._condition.notify_all()

    @property
    def limit(self) -> int:
        with self._condition:
            return self._limit

    @property
    def in_use(self) -> int:
        with self._condition:
            return self._in_use

    @property
    def waiting(self) -> int:
        with self._condition:
            return self._waiting

    @property
    def peak(self) -> int:
        with self._condition:
            return self._peak

    def try_acquire(self) -> bool:
        with self._condition:
            if self._in_use >= self._limit:
                return False
            self._in_use += 1
            self._peak = max(self._peak, self._in_use)
            return True

    def acquire(self, timeout: float | None = None) -> bool:
        limit_timeout = core_config.gate_acquire_timeout() if timeout is None else float(timeout)
        deadline = time.monotonic() + max(0.0, limit_timeout)
        with self._condition:
            self._waiting += 1
            try:
                while self._in_use >= self._limit:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise GateTimeoutError(
                            f"资源并发闸门等待超时：{self.name or 'gate'}（limit={self._limit}）"
                        )
                    self._condition.wait(remaining)
                self._in_use += 1
                self._peak = max(self._peak, self._in_use)
                return True
            finally:
                self._waiting -= 1

    def release(self) -> None:
        with self._condition:
            if self._in_use > 0:
                self._in_use -= 1
            self._condition.notify()

    def reset_stats(self) -> None:
        with self._condition:
            self._peak = self._in_use


class KeyedGate:
    """A family of independent :class:`BoundedGate` instances keyed by store/provider."""

    def __init__(self, limit: int | None = None, name: str = ""):
        self.name = name
        self._default_limit = max(1, int(limit)) if limit is not None else None
        self._lock = threading.Lock()
        self._gates: dict[str, BoundedGate] = {}

    def for_key(self, key: Any, limit: int | None = None) -> BoundedGate:
        normalized = str(key if key not in (None, "") else "default")
        resolved = max(1, int(limit if limit is not None else (self._default_limit or 1)))
        with self._lock:
            gate = self._gates.get(normalized)
            if gate is None:
                gate = BoundedGate(resolved, f"{self.name}:{normalized}")
                self._gates[normalized] = gate
            else:
                gate.set_limit(resolved)
            return gate

    def try_acquire(self, key: Any, limit: int | None = None) -> bool:
        return self.for_key(key, limit).try_acquire()

    def acquire(self, key: Any, limit: int | None = None, timeout: float | None = None) -> bool:
        return self.for_key(key, limit).acquire(timeout)

    def release(self, key: Any) -> None:
        normalized = str(key if key not in (None, "") else "default")
        with self._lock:
            gate = self._gates.get(normalized)
        if gate is not None:
            gate.release()

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            gates = dict(self._gates)
        return {
            key: {"limit": gate.limit, "in_use": gate.in_use, "waiting": gate.waiting, "peak": gate.peak}
            for key, gate in gates.items()
        }

    def reset_stats(self) -> None:
        with self._lock:
            gates = list(self._gates.values())
        for gate in gates:
            gate.reset_stats()


# ---------------------------------------------------------------------------
# Named / keyed global registry (limits can change between calls in tests)
# ---------------------------------------------------------------------------

_REGISTRY_LOCK = threading.RLock()
_NAMED_GATES: dict[str, BoundedGate] = {}
_KEYED_GATES: dict[str, KeyedGate] = {}


def named_gate(name: str, limit: int) -> BoundedGate:
    resolved = max(1, int(limit))
    with _REGISTRY_LOCK:
        gate = _NAMED_GATES.get(name)
        if gate is None:
            gate = BoundedGate(resolved, name)
            _NAMED_GATES[name] = gate
        else:
            gate.set_limit(resolved)
        return gate


def keyed_gate(name: str) -> KeyedGate:
    with _REGISTRY_LOCK:
        gate = _KEYED_GATES.get(name)
        if gate is None:
            gate = KeyedGate(name=name)
            _KEYED_GATES[name] = gate
        return gate


def try_acquire_named(name: str, limit: int) -> bool:
    return named_gate(name, limit).try_acquire()


def release_named(name: str) -> None:
    with _REGISTRY_LOCK:
        gate = _NAMED_GATES.get(name)
    if gate is not None:
        gate.release()


def try_acquire_keyed(name: str, key: Any, limit: int) -> bool:
    return keyed_gate(name).try_acquire(key, limit)


def release_keyed(name: str, key: Any) -> None:
    keyed_gate(name).release(key)


@contextmanager
def named_slot(name: str, limit: int, timeout: float | None = None) -> Iterator[None]:
    gate = named_gate(name, limit)
    gate.acquire(timeout)
    try:
        yield
    finally:
        gate.release()


@contextmanager
def keyed_slot(name: str, key: Any, limit: int, timeout: float | None = None) -> Iterator[None]:
    gate = keyed_gate(name).for_key(key, limit)
    gate.acquire(timeout)
    try:
        yield
    finally:
        gate.release()


@contextmanager
def multi_slots(specs: list[tuple[str, Any | None, int]], timeout: float | None = None) -> Iterator[None]:
    """Acquire several gates in a fixed order and always release them.

    Each spec is ``(gate_name, key_or_none, limit)``.  Named gates are acquired
    before keyed gates and sorted by name to avoid lock-order deadlocks.
    """
    from contextlib import ExitStack

    ordered = sorted(
        specs,
        key=lambda spec: (0 if spec[1] is None else 1, str(spec[0]), str(spec[1] or "")),
    )
    with ExitStack() as stack:
        for name, key, limit in ordered:
            if key is None:
                stack.enter_context(named_slot(name, limit, timeout))
            else:
                stack.enter_context(keyed_slot(name, key, limit, timeout))
        yield


def gate_stats() -> dict[str, Any]:
    with _REGISTRY_LOCK:
        named = dict(_NAMED_GATES)
        keyed = dict(_KEYED_GATES)
    return {
        "named": {
            key: {"limit": gate.limit, "in_use": gate.in_use, "waiting": gate.waiting, "peak": gate.peak}
            for key, gate in named.items()
        },
        "keyed": {name: gate.snapshot() for name, gate in keyed.items()},
    }


def reset_concurrency_state() -> None:
    """Clear in-use counters/peaks (test hook; never call while workers are active)."""
    with _REGISTRY_LOCK:
        gates = list(_NAMED_GATES.values())
        keyed = list(_KEYED_GATES.values())
    for gate in gates:
        gate._in_use = 0  # noqa: SLF001 - explicit test reset
        gate._waiting = 0  # noqa: SLF001
        gate.reset_stats()
    for family in keyed:
        family.reset_stats()


# ---------------------------------------------------------------------------
# Limits (single source for env parsing + clamping)
# ---------------------------------------------------------------------------


def limits() -> dict[str, Any]:
    return {
        "batchGlobal": core_config.batch_global_concurrency(),
        "batchPerStore": core_config.batch_store_concurrency(),
        "ozonStoreRead": core_config.ozon_store_read_concurrency(),
        "ozonStoreWrite": core_config.ozon_store_write_concurrency(),
        "ozonGlobal": core_config.ozon_global_concurrency(),
        "aiText": core_config.ai_text_concurrency(),
        "aiVision": core_config.ai_vision_concurrency(),
        "aiProvider": core_config.ai_provider_concurrency(),
        "aiImage": core_config.ai_image_concurrency(),
        "imageProcess": core_config.image_process_concurrency(),
        "video": core_config.video_build_concurrency(),
        "acquireTimeoutSeconds": core_config.gate_acquire_timeout(),
        "lockTtlSeconds": core_config.product_lock_ttl_seconds(),
    }


def format_limits(values: dict[str, Any] | None = None) -> str:
    data = values if isinstance(values, dict) else limits()
    return (
        f"全局 {data['batchGlobal']} 件 / 每店 {data['batchPerStore']} 件 / "
        f"Ozon 每店读 {data['ozonStoreRead']} 写 {data['ozonStoreWrite']} 全局 {data['ozonGlobal']} / "
        f"AI 文本 {data['aiText']} 视觉 {data['aiVision']} 同 provider {data['aiProvider']} 生图 {data['aiImage']} / "
        f"本地图片 {data['imageProcess']} 视频 {data['video']}"
    )


# ---------------------------------------------------------------------------
# Backoff helpers
# ---------------------------------------------------------------------------

RETRY_AFTER_CAP_SECONDS = 60.0


def retry_after_seconds(value: Any, *, cap: float = RETRY_AFTER_CAP_SECONDS) -> float | None:
    """Parse a ``Retry-After`` header (seconds or HTTP-date) into seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            seconds = float(text)
        except ValueError:
            try:
                parsed = email.utils.parsedate_to_datetime(text)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                seconds = (parsed - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                return None
    if seconds != seconds:  # NaN
        return None
    return max(0.0, min(float(cap), seconds))


def adaptive_backoff(
    attempt: int,
    retry_after: Any = None,
    *,
    base: float = 1.0,
    cap: float = 8.0,
    retry_after_cap: float = RETRY_AFTER_CAP_SECONDS,
    jitter: bool = True,
) -> float:
    """Compute a bounded backoff delay respecting ``Retry-After``.

    Without ``Retry-After`` this uses full jitter over ``min(cap, base * 2**attempt)``
    so concurrent retries do not form a synchronized retry storm.  When a
    server-supplied ``Retry-After`` is present, the delay is at least that value
    (clamped to ``retry_after_cap``) plus up to 10% jitter.
    """
    index = max(0, int(attempt))
    exponential = min(float(cap), float(base) * (2 ** index))
    parsed = retry_after_seconds(retry_after, cap=retry_after_cap)
    if parsed is not None:
        if not jitter:
            return parsed
        return min(float(retry_after_cap) * 1.1, parsed + random.uniform(0.0, min(0.5, max(0.01, parsed * 0.1))))
    if not jitter:
        return exponential
    return random.uniform(0.0, exponential)


def peak_summary() -> dict[str, Any]:
    """Compact view useful for tests/logging."""
    stats = gate_stats()
    return {
        "named": {key: row["peak"] for key, row in stats["named"].items()},
        "keyed": {name: {key: row["peak"] for key, row in rows.items()} for name, rows in stats["keyed"].items()},
    }
