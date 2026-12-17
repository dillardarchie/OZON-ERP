"""Process-level durable batch dispatcher for parallel content optimization.

The database remains the single source of truth: groups/items are persisted and
claimed atomically, workers only touch their own item/record via their own
Session, store slots and global concurrency are bounded, and product/SKU leases
in ``content_optimize_product_locks`` prevent two workers from writing the same
Ozon product or SKU concurrently.  A single dispatcher thread wakes on
submit/cancel/completion and also falls back to a short poll so a missed wakeup
can never strand a batch.
"""
from __future__ import annotations

import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from ...core.config import env_float, product_lock_ttl_seconds
from ...shared import concurrency
from ...shared.concurrency import GateTimeoutError
from . import batch
from .models import ContentOptimizeGroup, ContentOptimizeItem

logger = logging.getLogger(__name__)

_GLOBAL_GATE = "content_optimizer_global"
_STORE_GATE = "content_optimizer_store"


class BatchRunner:
    """One dispatcher + bounded worker pool per API process."""

    def __init__(self) -> None:
        self.worker_id = f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._condition = threading.Condition()
        self._groups: dict[str, tuple[sessionmaker, dict[str, Any]]] = {}
        self._active = 0
        self._store_counts: dict[str, int] = {}
        self._rr = 0
        self._executor: ThreadPoolExecutor | None = None
        self._dispatcher: threading.Thread | None = None
        self._started = False
        self._stopping = False
        self._poll_seconds = env_float(
            "CONTENT_OPTIMIZER_DISPATCH_POLL_SECONDS", 0.1, 0.02, 2.0
        )

    # ------------------------------------------------------------------ public
    def submit_group(self, factory: sessionmaker, group_id: str, flags: dict[str, Any]) -> None:
        with self._condition:
            if self._stopping:
                raise RuntimeError("BatchRunner 已关闭")
            self._ensure_started_locked()
            self._groups[group_id] = (factory, dict(flags or {}))
            self._condition.notify_all()

    def wake(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            return {
                "active": self._active, "store_counts": dict(self._store_counts),
                "groups": list(self._groups), "stopping": self._stopping,
            }

    def shutdown(self, wait: bool = True) -> None:
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            dispatcher = self._dispatcher
            executor = self._executor
        if dispatcher is not None and dispatcher.is_alive() and dispatcher is not threading.current_thread():
            dispatcher.join(timeout=5.0 if wait else 0.1)
        if executor is not None:
            executor.shutdown(wait=wait)
        with self._condition:
            self._executor = None
            self._dispatcher = None
            self._started = False
            self._groups.clear()

    # ------------------------------------------------------------- dispatcher
    def _ensure_started_locked(self) -> None:
        if self._started and self._dispatcher is not None and self._dispatcher.is_alive():
            return
        if self._executor is None:
            max_workers = max(1, concurrency.limits()["batchGlobal"])
            self._executor = ThreadPoolExecutor(
                max_workers=max_workers, thread_name_prefix="co-item"
            )
        self._stopping = False
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop, daemon=True, name="co-batch-dispatcher"
        )
        self._dispatcher.start()
        self._started = True

    def _dispatch_loop(self) -> None:
        while True:
            with self._condition:
                if self._stopping:
                    return
            progressed = False
            try:
                progressed = self._dispatch_once()
            except Exception:  # noqa: BLE001 - dispatcher must survive transient DB errors
                logger.exception("content optimizer dispatcher scan failed")
            if progressed:
                continue
            with self._condition:
                if self._stopping:
                    return
                if self._active >= concurrency.limits()["batchGlobal"]:
                    self._condition.wait(timeout=self._poll_seconds)
                else:
                    self._condition.wait(timeout=self._poll_seconds)

    def _dispatch_once(self) -> bool:
        limits = concurrency.limits()
        global_limit = max(1, int(limits["batchGlobal"]))
        per_store = max(1, int(limits["batchPerStore"]))
        with self._condition:
            if self._stopping or self._active >= global_limit:
                return False
            entries = list(self._groups.items())
        if not entries:
            return False
        count = len(entries)
        start = self._rr % count
        ordered = entries[start:] + entries[:start]
        progressed = False
        for group_id, (factory, flags_default) in ordered:
            with self._condition:
                if self._stopping or self._active >= global_limit:
                    break
            try:
                did = self._claim_next(
                    factory, group_id, flags_default,
                    global_limit=global_limit, per_store=per_store,
                )
            except Exception:  # noqa: BLE001
                logger.exception("content optimizer dispatcher claim failed for %s", group_id)
                did = False
            if did:
                progressed = True
        if progressed and count:
            self._rr = (self._rr + 1) % count
        return progressed

    def _claim_next(
        self, factory: sessionmaker, group_id: str, flags_default: dict[str, Any],
        *, global_limit: int, per_store: int,
    ) -> bool:
        with factory() as db:
            group_status = (
                db.query(ContentOptimizeGroup.status)
                .filter(ContentOptimizeGroup.id == group_id)
                .scalar()
            )
            if group_status != "running":
                return False
            rows = (
                db.query(
                    ContentOptimizeItem.id,
                    ContentOptimizeItem.store_id,
                    ContentOptimizeItem.sku,
                    ContentOptimizeItem.offer_id,
                    ContentOptimizeItem.product_id,
                )
                .filter(
                    ContentOptimizeItem.group_id == group_id,
                    ContentOptimizeItem.status == "pending",
                )
                .order_by(ContentOptimizeItem.id)
                .all()
            )
        if not rows:
            return False
        for item_id, store_id, sku, offer_id, product_id in rows:
            store_key = str(store_id or 0)
            with self._condition:
                if self._stopping:
                    return False
                if self._active >= global_limit:
                    return False
                if self._store_counts.get(store_key, 0) >= per_store:
                    continue
            if not concurrency.try_acquire_named(_GLOBAL_GATE, global_limit):
                return False
            if not concurrency.try_acquire_keyed(_STORE_GATE, store_key, per_store):
                concurrency.release_named(_GLOBAL_GATE)
                continue
            try:
                if not self._atomic_claim(factory, group_id, int(item_id)):
                    concurrency.release_named(_GLOBAL_GATE)
                    concurrency.release_keyed(_STORE_GATE, store_key)
                    continue
                keys = batch.product_lock_keys(
                    {"sku": sku, "ozonOfferId": offer_id, "productId": product_id},
                    store_id=store_id,
                )
                acquired = False
                try:
                    with factory() as db:
                        acquired = batch.acquire_product_locks(
                            db, keys, group_id=group_id, item_id=int(item_id)
                        )
                except Exception:  # noqa: BLE001 - treat DB lease error as conflict, never double-write
                    logger.exception("acquire product locks failed for item %s", item_id)
                    acquired = False
                if not acquired:
                    self._mark_claimed_failed(
                        factory, group_id, int(item_id),
                        "同商品/同 SKU 正在其他任务中处理，请等待完成或刷新历史后重试。",
                    )
                    concurrency.release_named(_GLOBAL_GATE)
                    concurrency.release_keyed(_STORE_GATE, store_key)
                    self._safe_finalize(factory, group_id)
                    return True
                with self._condition:
                    self._active += 1
                    self._store_counts[store_key] = self._store_counts.get(store_key, 0) + 1
                try:
                    assert self._executor is not None
                    self._executor.submit(
                        self._run_worker, factory, group_id, int(item_id), flags_default,
                        keys, store_key,
                    )
                except Exception as exc:  # noqa: BLE001 - submit failure must release every slot
                    logger.exception("submit content optimizer item failed")
                    with self._condition:
                        self._active = max(0, self._active - 1)
                        remaining = self._store_counts.get(store_key, 1) - 1
                        if remaining > 0:
                            self._store_counts[store_key] = remaining
                        else:
                            self._store_counts.pop(store_key, None)
                        self._condition.notify_all()
                    batch.release_locks_for_factory(
                        factory, keys, group_id=group_id, item_id=int(item_id)
                    )
                    concurrency.release_named(_GLOBAL_GATE)
                    concurrency.release_keyed(_STORE_GATE, store_key)
                    self._mark_claimed_failed(
                        factory, group_id, int(item_id),
                        f"后台任务派发失败：{type(exc).__name__}: {exc}",
                    )
                    self._safe_finalize(factory, group_id)
                    return True
                return True
            except Exception:  # noqa: BLE001
                logger.exception("content optimizer claim pipeline failed for item %s", item_id)
                # Best effort cleanup of gate tokens; the lease either was not
                # persisted or will expire on its own.
                concurrency.release_named(_GLOBAL_GATE)
                concurrency.release_keyed(_STORE_GATE, store_key)
                raise
        return False

    def _atomic_claim(self, factory: sessionmaker, group_id: str, item_id: int) -> bool:
        now = datetime.now()
        stmt = (
            update(ContentOptimizeItem)
            .where(
                ContentOptimizeItem.id == item_id,
                ContentOptimizeItem.group_id == group_id,
                ContentOptimizeItem.status == "pending",
                exists().where(
                    and_(
                        ContentOptimizeGroup.id == group_id,
                        ContentOptimizeGroup.status == "running",
                    )
                ),
            )
            .values(
                status="running",
                stage="reading",
                note=batch._STAGE["reading"][1],  # noqa: SLF001
                claimed_by=self.worker_id,
                started_at=now,
                heartbeat_at=now,
            )
            .execution_options(synchronize_session=False)
        )

        def _run() -> bool:
            with factory() as db:
                result = db.execute(stmt)
                db.commit()
                return int(result.rowcount or 0) == 1

        return self._retry_db(_run)

    def _mark_claimed_failed(
        self, factory: sessionmaker, group_id: str, item_id: int, note: str,
    ) -> None:
        now = datetime.now()

        def _run() -> None:
            with factory() as db:
                entry = db.get(ContentOptimizeItem, item_id)
                if not entry:
                    return
                entry.status = "failed"
                entry.stage = "finished"
                entry.note = note
                entry.finished_at = now
                entry.heartbeat_at = now
                db.commit()

        try:
            self._retry_db(_run)
        except Exception:  # noqa: BLE001
            logger.exception("mark claimed item failed %s", item_id)

    # ------------------------------------------------------------------ worker
    def _run_worker(
        self, factory: sessionmaker, group_id: str, item_id: int,
        flags_default: dict[str, Any], keys: list[str], store_key: str,
    ) -> None:
        def checkpoint_cb(db, _current) -> None:
            batch.renew_product_locks(
                db, group_id=group_id, item_id=item_id,
                ttl_seconds=product_lock_ttl_seconds(),
            )

        def should_cancel() -> bool:
            try:
                with factory() as probe:
                    status = (
                        probe.query(ContentOptimizeGroup.status)
                        .filter(ContentOptimizeGroup.id == group_id)
                        .scalar()
                    )
                return status in ("cancelling", "cancelled")
            except Exception:  # noqa: BLE001
                return False

        try:
            result = batch.execute_claimed_item(
                factory, group_id, item_id, flags_default,
                checkpoint_cb=checkpoint_cb, should_cancel=should_cancel,
            )
        except Exception as exc:  # noqa: BLE001 - one item failure must be isolated
            logger.exception("content optimizer worker crashed for item %s", item_id)
            result = {"status": "failed", "note": f"{type(exc).__name__}: {exc}"}
        try:
            self._store_result(factory, group_id, item_id, result)
        except Exception:  # noqa: BLE001
            logger.exception("store item result failed for item %s", item_id)
        try:
            batch.release_locks_for_factory(factory, keys, group_id=group_id, item_id=item_id)
        except Exception:  # noqa: BLE001
            logger.exception("release locks failed for item %s", item_id)
        try:
            self._safe_finalize(factory, group_id)
        except Exception:  # noqa: BLE001
            logger.exception("finalize group failed for %s", group_id)
        concurrency.release_named(_GLOBAL_GATE)
        concurrency.release_keyed(_STORE_GATE, store_key)
        with self._condition:
            self._active = max(0, self._active - 1)
            remaining = self._store_counts.get(store_key, 1) - 1
            if remaining > 0:
                self._store_counts[store_key] = remaining
            else:
                self._store_counts.pop(store_key, None)
            self._condition.notify_all()

    def _store_result(
        self, factory: sessionmaker, group_id: str, item_id: int, result: dict[str, Any],
    ) -> None:
        status = str(result.get("status") or "failed")
        if status not in batch._SETTLED:  # noqa: SLF001
            status = "failed"
        now = datetime.now()

        def _run() -> None:
            with factory() as db:
                entry = db.get(ContentOptimizeItem, item_id)
                if not entry:
                    return
                entry.status = status
                entry.stage = batch._FINAL_STAGE.get(status, entry.stage or "finished")  # noqa: SLF001
                entry.note = str(result.get("note") or "")
                entry.warning = str(result.get("warning") or "")
                entry.task_id = str(result.get("taskId") or "")
                entry.finished_at = now
                entry.heartbeat_at = now
                db.commit()

        self._retry_db(_run)

    def _safe_finalize(self, factory: sessionmaker, group_id: str) -> None:
        try:
            self._retry_db(lambda: batch.finalize_group(factory, group_id))
        except Exception:  # noqa: BLE001
            logger.exception("finalize group failed for %s", group_id)

    @staticmethod
    def _retry_db(fn, attempts: int = 6, delay: float = 0.03):
        last_error: Exception | None = None
        for attempt in range(max(1, attempts)):
            try:
                return fn()
            except OperationalError as exc:
                text = str(exc).lower()
                if "locked" not in text and "busy" not in text:
                    raise
                last_error = exc
                import time as _time

                _time.sleep(delay * (attempt + 1))
        if last_error is not None:
            raise last_error
        return None


# ---------------------------------------------------------------------------
# Singleton helpers (test shutdown hook included)
# ---------------------------------------------------------------------------

_RUNNER_LOCK = threading.RLock()
_RUNNER: BatchRunner | None = None


def get_batch_runner() -> BatchRunner:
    global _RUNNER
    with _RUNNER_LOCK:
        if _RUNNER is None or _RUNNER._stopping:  # noqa: SLF001
            _RUNNER = BatchRunner()
        return _RUNNER


def wake_batch_runner() -> None:
    with _RUNNER_LOCK:
        runner = _RUNNER
    if runner is not None:
        runner.wake()


def shutdown_batch_runner(wait: bool = True) -> None:
    """Shutdown the process singleton (used by app shutdown and test fixtures)."""
    global _RUNNER
    with _RUNNER_LOCK:
        runner = _RUNNER
        _RUNNER = None
    if runner is not None:
        runner.shutdown(wait=wait)


# Convenience aliases for callers/tests that use the shorter names.
get_runner = get_batch_runner
shutdown_runner = shutdown_batch_runner
