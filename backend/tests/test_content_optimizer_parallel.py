"""Parallel batch runner tests: bounded concurrency, isolation, locks, cancel, restart."""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from erp.core.database import Base
from erp.modules.content_optimizer import batch, batch_runner, router as co_router, service
from erp.modules.content_optimizer.models import (
    ContentOptimizeGroup,
    ContentOptimizeItem,
    ContentOptimizeProductLock,
    ContentOptimizeRecord,
)
from erp.modules.online_products.models import OnlineProduct
from erp.shared import concurrency


def _wait_group(factory, group_id: str, timeout: float = 12.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        with factory() as db:
            last = batch.progress(group_id, db)
        if last and last["status"] in ("finished", "finished_pending", "cancelled", "interrupted", "failed"):
            return last
        time.sleep(0.02)
    raise AssertionError(f"group {group_id} did not settle: {last}")


def _seed_products(factory, specs: list[dict]) -> list[dict]:
    with factory() as db:
        rows = []
        for spec in specs:
            row = OnlineProduct(
                sku=spec.get("sku", "SKU"),
                title=spec.get("title", spec.get("sku", "Товар")),
                store_id=spec.get("storeId", 1),
                store=spec.get("store", "店铺"),
                ozon_product_id=str(spec.get("ozonProductId", spec.get("id", 1))),
                ozon_offer_id=spec.get("ozonOfferId", f"OFF-{spec.get('id', 1)}"),
                content_score=50.0,
                status="selling",
            )
            db.add(row)
            rows.append(row)
        db.commit()
        result = []
        for row, spec in zip(rows, specs):
            result.append({
                "id": row.id, "sku": row.sku, "title": row.title,
                "storeId": row.store_id, "ozonOfferId": row.ozon_offer_id,
                "ozonProductId": row.ozon_product_id,
                "flags": spec.get("flags"),
            })
        return result


def _seed_manual_group(factory, group_id: str, items: list[dict], *, status: str = "running",
                       flags: dict | None = None) -> None:
    with factory() as db:
        db.add(ContentOptimizeGroup(
            id=group_id, status=status, total=len(items),
            flags=json.dumps(flags or {}, ensure_ascii=False), started_at=datetime.now(),
        ))
        for item in items:
            normalized = service.normalize_flags(item.get("flags") or {"optimizeTitle": True})
            db.add(ContentOptimizeItem(
                group_id=group_id, product_id=int(item["id"]),
                store_id=item.get("storeId"), sku=str(item.get("sku") or ""),
                title=str(item.get("title") or ""), image="",
                offer_id=str(item.get("ozonOfferId") or ""),
                status="pending", stage="queued", note="",
                flags=json.dumps(normalized, ensure_ascii=False),
            ))
        db.commit()


def _install_fake_optimize(monkeypatch, behavior):
    def fake(session, item, flags, record=None, *, on_stage=None, on_checkpoint=None,
             should_cancel=None):
        return behavior(session, item, flags, record=record, on_stage=on_stage,
                        should_cancel=should_cancel)

    monkeypatch.setattr(service, "optimize_one", fake)


@pytest.fixture()
def parallel_env(tmp_path, monkeypatch):
    path = tmp_path / "parallel.sqlite3"
    engine = create_engine(
        f"sqlite:///{path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    monkeypatch.setenv("CONTENT_OPTIMIZER_BATCH_GLOBAL_CONCURRENCY", "6")
    monkeypatch.setenv("CONTENT_OPTIMIZER_BATCH_STORE_CONCURRENCY", "2")
    monkeypatch.setenv("CONTENT_OPTIMIZER_DISPATCH_POLL_SECONDS", "0.02")
    monkeypatch.setenv("CONTENT_OPTIMIZER_LOCK_TTL_SECONDS", "600")
    batch_runner.shutdown_batch_runner(wait=True)
    concurrency.reset_concurrency_state()
    try:
        yield SimpleNamespace(engine=engine, factory=factory)
    finally:
        batch_runner.shutdown_batch_runner(wait=True)
        concurrency.reset_concurrency_state()
        engine.dispose()


def test_parallel_batch_runs_faster_and_keeps_results_isolated(parallel_env, monkeypatch):
    monkeypatch.setenv("CONTENT_OPTIMIZER_BATCH_GLOBAL_CONCURRENCY", "6")
    monkeypatch.setenv("CONTENT_OPTIMIZER_BATCH_STORE_CONCURRENCY", "2")
    factory = parallel_env.factory
    specs = [
        {"sku": f"S-{i}", "storeId": (i % 4) + 1, "ozonOfferId": f"OFF-{i}"}
        for i in range(8)
    ]
    products = _seed_products(factory, specs)
    flags_by_id = {
        int(row["id"]): ({"optimizeTitle": True} if index % 2 == 0 else {"optimizeDescription": True})
        for index, row in enumerate(products)
    }
    active = {"now": 0, "peak": 0}
    store_active: dict[int, int] = {}
    store_peak: dict[int, int] = {}
    lock = threading.Lock()
    seen_calls: list[tuple[int, str, dict]] = []

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        pid = int(item["id"])
        with lock:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
            store = int(item.get("storeId") or 0)
            store_active[store] = store_active.get(store, 0) + 1
            store_peak[store] = max(store_peak.get(store, 0), store_active[store])
            seen_calls.append((pid, str(item.get("sku")), dict(flags)))
        try:
            if on_stage:
                on_stage("ai", None)
                on_stage("submitting", None)
            time.sleep(0.9)
            if record is not None:
                record.status = "done"
                record.result_note = f"note-{item['sku']}"
                record.flags = json.dumps(flags, ensure_ascii=False)
                record.finished_at = datetime.now()
            return {
                "status": "done",
                "note": f"note-{item['sku']}",
                "taskId": f"task-{item['ozonOfferId']}",
            }
        finally:
            with lock:
                active["now"] -= 1
                store = int(item.get("storeId") or 0)
                store_active[store] = max(0, store_active.get(store, 1) - 1)

    _install_fake_optimize(monkeypatch, behavior)
    started = time.monotonic()
    started_info = batch.start_batch(
        factory, products, {"skipOptimized": False},
        item_flags=flags_by_id,
    )
    state = _wait_group(factory, started_info["groupId"])
    elapsed = time.monotonic() - started

    assert elapsed < 2.5, f"8 items x0.9s with global=6 took {elapsed:.2f}s"
    assert state["status"] == "finished" and state["done"] == 8 and state["failed"] == 0
    assert 2 <= active["peak"] <= 6, active
    assert all(peak <= 2 for peak in store_peak.values()), store_peak

    by_product = {int(row["id"]): row for row in products}
    with factory() as db:
        entries = db.query(ContentOptimizeItem).filter_by(group_id=started_info["groupId"]).all()
        records = {row.id: row for row in db.query(ContentOptimizeRecord).all()}
        assert db.query(ContentOptimizeProductLock).count() == 0
    assert len(entries) == len(products)
    for entry in entries:
        expected_flags = service.normalize_flags(flags_by_id[entry.product_id])
        assert entry.status == "done" and entry.claimed_by
        assert entry.started_at is not None and entry.finished_at is not None
        assert entry.heartbeat_at is not None
        assert entry.store_id == by_product[entry.product_id]["storeId"]
        assert entry.note == f"note-{entry.sku}"
        assert entry.task_id == f"task-{entry.offer_id}"
        assert entry.record_id in records
        record = records[entry.record_id]
        assert record.sku == entry.sku and record.offer_id == entry.offer_id
        assert json.loads(record.flags) == expected_flags
    assert len(seen_calls) == len(products)
    for product_id, sku, flags in seen_calls:
        assert sku == by_product[product_id]["sku"]
        assert flags == service.normalize_flags(flags_by_id[product_id])
    assert state["concurrency"]["global"] == 6 and state["concurrency"]["perStore"] == 2
    assert state["limits"]["batchGlobal"] == 6


def test_failure_is_isolated_to_one_item(parallel_env, monkeypatch):
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {"sku": "OK-1", "storeId": 1, "ozonOfferId": "O-1"},
        {"sku": "BAD", "storeId": 1, "ozonOfferId": "O-2"},
        {"sku": "OK-2", "storeId": 2, "ozonOfferId": "O-3"},
        {"sku": "OK-3", "storeId": 2, "ozonOfferId": "O-4"},
    ])

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        if item["sku"] == "BAD":
            raise RuntimeError("boom")
        time.sleep(0.05)
        return {"status": "done", "note": f"ok-{item['sku']}", "taskId": f"t-{item['sku']}"}

    _install_fake_optimize(monkeypatch, behavior)
    started_info = batch.start_batch(factory, products, {})
    state = _wait_group(factory, started_info["groupId"])
    assert state["status"] == "finished"
    assert state["failed"] == 1 and state["done"] == 3
    by_sku = {row["sku"]: row for row in state["items"]}
    assert by_sku["BAD"]["status"] == "failed" and "RuntimeError: boom" in by_sku["BAD"]["note"]
    for sku in ("OK-1", "OK-2", "OK-3"):
        assert by_sku[sku]["status"] == "done"
        assert by_sku[sku]["note"] == f"ok-{sku}"


def test_duplicate_precheck_and_single_optimize_share_locks(parallel_env, monkeypatch):
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {"sku": "DUP-1", "storeId": 1, "ozonOfferId": "DUP-OFF"},
        {"sku": "SAME-SKU", "storeId": 1, "ozonOfferId": "OTHER-OFF"},
    ])
    gate = threading.Event()
    started_evt = threading.Event()
    calls: list[int] = []

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        calls.append(int(item["id"]))
        started_evt.set()
        gate.wait(timeout=5)
        return {"status": "done", "note": "ok"}

    _install_fake_optimize(monkeypatch, behavior)
    monkeypatch.setattr(co_router, "_readiness_checks", lambda *a, **k: ([], {"ready": True, "checks": []}))
    first = batch.start_batch(factory, [products[0]], {})
    assert started_evt.wait(timeout=5)
    try:
        with pytest.raises(batch.DuplicateActiveItemsError) as excinfo:
            batch.start_batch(factory, [products[0]], {})
        assert excinfo.value.duplicates[0]["id"] == products[0]["id"]
        # Router maps duplicate rejection to 409 with detail.duplicates.
        with factory() as db:
            body = co_router.BatchBody(ids=[products[0]["id"]], flags={"optimizeTitle": True})
            with pytest.raises(HTTPException) as http_exc:
                co_router.start_batch(body, db)
        assert http_exc.value.status_code == 409
        assert http_exc.value.detail["duplicates"][0]["id"] == products[0]["id"]
        # POST /optimize-one on the same running product is rejected by the lease.
        with factory() as db:
            with pytest.raises(HTTPException) as single_exc:
                co_router.optimize_one(co_router.OptimizeBody(id=products[0]["id"], flags={}), db)
        assert single_exc.value.status_code == 409
        # Different online product but same store+SKU is also rejected by precheck.
        with pytest.raises(batch.DuplicateActiveItemsError):
            dup_sku = dict(products[0], id=products[1]["id"], sku="DUP-1", ozonOfferId="different")
            batch.start_batch(factory, [dup_sku], {})
    finally:
        gate.set()
    _wait_group(factory, first["groupId"])
    assert calls == [products[0]["id"]]


def test_same_store_sku_locks_are_mutually_exclusive_but_other_store_is_not(parallel_env, monkeypatch):
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {"sku": "LOCK-SKU", "storeId": 1, "ozonOfferId": "LOCK-A"},
        {"sku": "LOCK-OTHER", "storeId": 1, "ozonOfferId": "LOCK-B"},
        {"sku": "LOCK-SKU", "storeId": 2, "ozonOfferId": "LOCK-C"},
    ])
    _seed_manual_group(factory, "g-lock-1", [
        {"id": products[0]["id"], "storeId": 1, "sku": "LOCK-SKU", "ozonOfferId": "LOCK-A"},
        {"id": products[1]["id"], "storeId": 1, "sku": "LOCK-SKU", "ozonOfferId": "LOCK-B"},
    ])
    _seed_manual_group(factory, "g-lock-2", [
        {"id": products[2]["id"], "storeId": 2, "sku": "LOCK-SKU", "ozonOfferId": "LOCK-A"},
    ])
    writes: list[str] = []
    write_lock = threading.Lock()

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        time.sleep(0.25)
        with write_lock:
            writes.append(str(item.get("ozonOfferId")))
        return {"status": "done", "note": f"w-{item['id']}"}

    _install_fake_optimize(monkeypatch, behavior)
    runner = batch_runner.get_batch_runner()
    runner.submit_group(factory, "g-lock-1", {})
    runner.submit_group(factory, "g-lock-2", {})
    state1 = _wait_group(factory, "g-lock-1")
    state2 = _wait_group(factory, "g-lock-2")
    assert sorted(writes) == ["LOCK-A", "LOCK-C"]
    assert state1["done"] == 1 and state1["failed"] == 1
    failed_item = next(row for row in state1["items"] if row["status"] == "failed")
    assert "同商品/同 SKU" in failed_item["note"]
    assert state2["done"] == 1 and state2["failed"] == 0
    with factory() as db:
        assert db.query(ContentOptimizeProductLock).count() == 0


def test_lock_insert_uses_returning_when_driver_reports_negative_rowcount():
    """psycopg returns rowcount=-1 for ON CONFLICT DO NOTHING even after insert."""
    from sqlalchemy.dialects.postgresql import dialect as pg_dialect

    dialect = pg_dialect()
    bind = SimpleNamespace(dialect=dialect)

    class Result:
        rowcount = -1

        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    executed = []

    class FakeSession:
        def get_bind(self):
            return bind

        def execute(self, statement):
            executed.append(str(statement.compile(dialect=dialect)))
            return Result("store:1:sku:LOCK-1" if len(executed) == 1 else None)

    values = {
        "lock_key": "store:1:sku:LOCK-1",
        "group_id": "g",
        "item_id": 1,
        "acquired_at": datetime.now(),
        "expires_at": datetime.now() + timedelta(minutes=5),
    }
    db = FakeSession()
    assert batch._try_insert_lock(db, values) is True
    assert batch._try_insert_lock(db, values) is False
    assert "RETURNING" in executed[0]
    assert "lock_key" in executed[0]


def test_fifty_same_store_distinct_skus_complete_without_false_lock_conflict(
    parallel_env, monkeypatch,
):
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {
            "sku": f"AI-S-{index:010d}",
            "storeId": 32,
            "ozonOfferId": f"AI-S-{index:010d}",
        }
        for index in range(50)
    ])
    calls: list[str] = []

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        time.sleep(0.005)
        calls.append(str(item["sku"]))
        return {"status": "done", "note": "ok"}

    _install_fake_optimize(monkeypatch, behavior)
    started = batch.start_batch(factory, products, {"optimizeTitle": True})
    state = _wait_group(factory, started["groupId"], timeout=20.0)

    assert state["status"] == "finished"
    assert state["done"] == 50 and state["failed"] == 0
    assert {row["status"] for row in state["items"]} == {"done"}
    assert len(calls) == 50 and len(set(calls)) == 50
    with factory() as db:
        assert db.query(ContentOptimizeProductLock).count() == 0


def test_real_conflict_item_can_retry_after_owner_finishes(parallel_env, monkeypatch):
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {"sku": "SAME-SKU", "storeId": 1, "ozonOfferId": "OFF-A"},
        {"sku": "SAME-SKU", "storeId": 1, "ozonOfferId": "OFF-B"},
    ])
    _seed_manual_group(factory, "g-owner", [products[0]])
    gate = threading.Event()
    started_evt = threading.Event()

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        started_evt.set()
        gate.wait(timeout=5)
        return {"status": "done", "note": "ok"}

    _install_fake_optimize(monkeypatch, behavior)
    runner = batch_runner.get_batch_runner()
    runner.submit_group(factory, "g-owner", {})
    assert started_evt.wait(timeout=5)
    try:
        _seed_manual_group(factory, "g-conflict", [products[1]])
        runner.submit_group(factory, "g-conflict", {})
        conflict_state = _wait_group(factory, "g-conflict")
        assert conflict_state["failed"] == 1
        assert "同商品/同 SKU" in conflict_state["items"][0]["note"]
    finally:
        gate.set()
    owner_state = _wait_group(factory, "g-owner")
    assert owner_state["done"] == 1 and owner_state["failed"] == 0
    with factory() as db:
        assert db.query(ContentOptimizeProductLock).count() == 0

    retried = batch.start_batch(factory, [products[1]], {"optimizeTitle": True})
    retry_state = _wait_group(factory, retried["groupId"])
    assert retry_state["status"] == "finished"
    assert retry_state["done"] == 1 and retry_state["failed"] == 0
    assert retry_state["items"][0]["note"] == "ok"


def test_failed_item_can_retry_after_group_finishes(parallel_env, monkeypatch):
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {"sku": "RETRY-FAIL", "storeId": 1, "ozonOfferId": "RETRY-FAIL"},
    ])
    attempts = {"value": 0}

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        attempts["value"] += 1
        if attempts["value"] == 1:
            raise RuntimeError("temporary failure")
        return {"status": "done", "note": "ok"}

    _install_fake_optimize(monkeypatch, behavior)
    first = batch.start_batch(factory, products, {"optimizeTitle": True})
    first_state = _wait_group(factory, first["groupId"])
    assert first_state["failed"] == 1 and first_state["done"] == 0
    with factory() as db:
        assert db.query(ContentOptimizeProductLock).count() == 0

    second = batch.start_batch(factory, products, {"optimizeTitle": True})
    second_state = _wait_group(factory, second["groupId"])
    assert second_state["done"] == 1 and second_state["failed"] == 0
    assert attempts["value"] == 2


def test_cancel_stops_dispatch_lets_inflight_finish_and_finalizes_cancelled(parallel_env, monkeypatch):
    monkeypatch.setenv("CONTENT_OPTIMIZER_BATCH_GLOBAL_CONCURRENCY", "2")
    monkeypatch.setenv("CONTENT_OPTIMIZER_BATCH_STORE_CONCURRENCY", "2")
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {"sku": f"CAN-{i}", "storeId": 1, "ozonOfferId": f"CAN-OFF-{i}"}
        for i in range(6)
    ])
    started_evt = threading.Event()
    release_evt = threading.Event()
    active_lock = threading.Lock()
    active_now = {"count": 0}
    executed: list[str] = []

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        with active_lock:
            active_now["count"] += 1
            executed.append(str(item["sku"]))
            if active_now["count"] >= 2:
                started_evt.set()
        try:
            release_evt.wait(timeout=5)
            return {"status": "done", "note": f"finished-{item['sku']}"}
        finally:
            with active_lock:
                active_now["count"] -= 1

    _install_fake_optimize(monkeypatch, behavior)
    started_info = batch.start_batch(factory, products, {})
    assert started_evt.wait(timeout=5)
    with factory() as db:
        assert batch.cancel(started_info["groupId"], db) is True
        group = db.get(ContentOptimizeGroup, started_info["groupId"])
        assert group.status == "cancelling"
        statuses = [row.status for row in db.query(ContentOptimizeItem).filter_by(group_id=started_info["groupId"]).all()]
        assert statuses.count("cancelled") == 4 and statuses.count("running") == 2
    release_evt.set()
    state = _wait_group(factory, started_info["groupId"])
    assert state["status"] == "cancelled"
    assert state["done"] == 2 and state["cancelled"] == 4 and state["failed"] == 0
    assert len(executed) == 2
    with factory() as db:
        assert db.query(ContentOptimizeProductLock).count() == 0
    assert concurrency.gate_stats()["named"]["content_optimizer_global"]["in_use"] == 0


def test_cooperative_cancel_at_safe_point_marks_cancelled_without_write(parallel_env, monkeypatch):
    factory = parallel_env.factory
    products = _seed_products(factory, [{"sku": "SAFE-1", "storeId": 1, "ozonOfferId": "SAFE-OFF"}])

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        assert should_cancel is not None
        if should_cancel():
            raise service.OptimizeCancelled("任务已取消，未写入 Ozon。")
        return {"status": "done", "note": "ok"}

    _install_fake_optimize(monkeypatch, behavior)
    with factory() as db:
        group = ContentOptimizeGroup(id="g-precancel", status="running", total=1, flags="{}")
        db.add(group)
        db.add(ContentOptimizeItem(
            group_id="g-precancel", product_id=products[0]["id"], store_id=1,
            sku="SAFE-1", offer_id="SAFE-OFF", status="pending", flags="{}",
        ))
        db.commit()
        assert batch.cancel("g-precancel", db) is True
    state = _wait_group(factory, "g-precancel")
    assert state["status"] == "cancelled" and state["cancelled"] == 1


def test_restart_marks_interrupted_without_auto_resend_and_clears_locks(parallel_env, monkeypatch):
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {"sku": "INT-1", "storeId": 1, "ozonOfferId": "INT-A"},
        {"sku": "INT-2", "storeId": 1, "ozonOfferId": "INT-B"},
    ])
    _seed_manual_group(factory, "g-restart", [
        {"id": products[0]["id"], "storeId": 1, "sku": "INT-1", "ozonOfferId": "INT-A"},
        {"id": products[1]["id"], "storeId": 1, "sku": "INT-2", "ozonOfferId": "INT-B"},
    ])
    with factory() as db:
        entry = db.query(ContentOptimizeItem).filter_by(group_id="g-restart", sku="INT-1").one()
        entry.status = "running"
        db.add(ContentOptimizeProductLock(
            lock_key="store:1:sku:INT-1", group_id="g-restart", item_id=entry.id,
            acquired_at=datetime.now(), expires_at=datetime.now() + timedelta(minutes=5),
        ))
        db.commit()
    calls: list[int] = []
    _install_fake_optimize(monkeypatch, lambda *a, **k: calls.append(1) or {"status": "done"})
    changed = batch.mark_interrupted(factory)
    assert changed == 2
    with factory() as db:
        group = db.get(ContentOptimizeGroup, "g-restart")
        assert group.status == "interrupted" and group.finished_at is not None
        assert {row.status for row in db.query(ContentOptimizeItem).filter_by(group_id="g-restart").all()} == {"interrupted"}
        assert db.query(ContentOptimizeProductLock).count() == 0
    runner = batch_runner.get_batch_runner()
    time.sleep(0.2)
    assert calls == []
    assert runner.snapshot()["groups"] == []
    with factory() as db:
        db.add(ContentOptimizeProductLock(
            lock_key="store:1:sku:OLD", group_id="old", item_id=1,
            acquired_at=datetime.now() - timedelta(hours=1),
            expires_at=datetime.now() - timedelta(minutes=1),
        ))
        db.commit()
        assert batch.acquire_product_locks(db, ["store:1:sku:OLD"], group_id="new", item_id=2) is True
        assert batch.acquire_product_locks(db, ["store:1:sku:OLD"], group_id="newer", item_id=3) is False
        assert batch.release_product_locks(db, ["store:1:sku:OLD"], group_id="new", item_id=2) == 1

    retried = batch.start_batch(factory, [products[0]], {"optimizeTitle": True})
    retry_state = _wait_group(factory, retried["groupId"])
    assert retry_state["status"] == "finished"
    assert retry_state["done"] == 1 and retry_state["failed"] == 0
    assert calls == [1]


def test_progress_polling_conserves_counts_and_only_finishes_when_all_terminal(parallel_env, monkeypatch):
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {"sku": f"POLL-{i}", "storeId": (i % 3) + 1, "ozonOfferId": f"POLL-OFF-{i}"}
        for i in range(20)
    ])

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        time.sleep(0.03 + (int(item["id"]) % 4) * 0.02)
        if on_stage:
            on_stage("media", None)
        return {"status": "done", "note": f"ok-{item['id']}"}

    _install_fake_optimize(monkeypatch, behavior)
    started_info = batch.start_batch(factory, products, {})
    group_id = started_info["groupId"]
    samples: list[dict] = []
    errors: list[str] = []
    stop = threading.Event()

    def poll():
        while not stop.is_set():
            try:
                with factory() as db:
                    state = batch.progress(group_id, db)
                if state:
                    samples.append(state)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
            time.sleep(0.004)

    poller = threading.Thread(target=poll, daemon=True)
    poller.start()
    final = _wait_group(factory, group_id, timeout=15)
    stop.set()
    poller.join(timeout=2)
    assert not errors, errors[:3]
    keys = ("done", "partial", "skipped", "failed", "cancelled", "interrupted", "pending_submission", "pending_review")
    for state in samples:
        counted = sum(int(state.get(key, 0)) for key in keys) + int(state.get("running", 0))
        pending = int(state["total"]) - counted
        assert pending >= 0
        assert counted + pending == int(state["total"])
        if state["status"] in ("finished", "finished_pending"):
            assert state["running"] == 0
            assert all(row["status"] not in ("pending", "running") for row in state["items"])
            assert counted == int(state["total"])
    percents = [int(sample.get("percent") or 0) for sample in samples]
    assert percents == sorted(percents), "percent must be monotonic non-decreasing"
    assert final["status"] == "finished" and final["done"] == 20 and final["failed"] == 0


def test_cancelled_while_running_is_marked_cancelled_at_safe_point(parallel_env, monkeypatch):
    factory = parallel_env.factory
    products = _seed_products(factory, [{"sku": "INFLIGHT", "storeId": 1, "ozonOfferId": "INF-OFF"}])
    entered = threading.Event()
    proceed = threading.Event()

    def behavior(session, item, flags, *, record=None, on_stage=None, should_cancel=None):
        entered.set()
        proceed.wait(timeout=5)
        if should_cancel and should_cancel():
            raise service.OptimizeCancelled("任务已取消，未写入 Ozon。")
        return {"status": "done", "note": "should-not-happen"}

    _install_fake_optimize(monkeypatch, behavior)
    started_info = batch.start_batch(factory, products, {})
    assert entered.wait(timeout=5)
    with factory() as db:
        assert batch.cancel(started_info["groupId"], db) is True
    proceed.set()
    state = _wait_group(factory, started_info["groupId"])
    assert state["status"] == "cancelled" and state["cancelled"] == 1
    assert state["items"][0]["status"] == "cancelled"
    assert "任务已取消" in state["items"][0]["note"]


def test_real_parallel_optimize_one_writes_once_per_item(parallel_env, monkeypatch):
    """Parallel workers through the real optimize_one write each product once."""
    factory = parallel_env.factory
    products = _seed_products(factory, [
        {"sku": "P-1", "storeId": 1, "ozonOfferId": "WRITE-1"},
        {"sku": "P-2", "storeId": 1, "ozonOfferId": "WRITE-2"},
        {"sku": "P-3", "storeId": 2, "ozonOfferId": "WRITE-3"},
    ])
    from erp.shared import ai_config, ozon_client

    by_offer = {row["ozonOfferId"]: row for row in products}
    lock = threading.Lock()
    writes: list[str] = []

    def fake_fetch(session, item):
        row = by_offer[item["ozonOfferId"]]
        info = {
            "id": int(row["ozonProductId"]), "offer_id": row["ozonOfferId"],
            "sku": int(row["sku"].replace("P-", "100")), "name": "Старое название",
            "description": "x", "primary_image": ["https://cdn.test/1.jpg"],
            "images": [f"https://cdn.test/{i}.jpg" for i in range(2, 8)],
        }
        return {
            "client_id": "cid", "api_key": "key", "info": info,
            "attr_info": {**info, "description_category_id": 44, "type_id": 55,
                          "attributes": [{"id": 21841, "values": [{"value": "https://cdn.test/v.mp4"}]}]},
            "attrs": [{"id": 21841, "values": [{"value": "https://cdn.test/v.mp4"}]}],
            "description": {"description": "д" * 600},
        }

    monkeypatch.setattr(service, "fetch_product_data", fake_fetch)
    monkeypatch.setattr(ai_config, "get_purposes_summary", lambda: {
        "text": {"enabled": True, "has_key": True, "model": "fixture"},
        "vision": {"enabled": False, "has_key": False, "model": ""},
    })
    monkeypatch.setattr(service, "_call_ai", lambda *a, **k: json.dumps({"title": "Новое название товара"}))
    monkeypatch.setattr(service.rating, "fetch", lambda *a, **k: {})

    def fake_write_back(session, item, changed_attrs, new_title, new_description, **kwargs):
        time.sleep(0.05)
        with lock:
            writes.append(str(item["ozonOfferId"]))
        reply = ozon_client.import_products(
            [{"offer_id": item["ozonOfferId"], "name": new_title}],
            client_id="cid", api_key="key",
        )
        return {"changed": True, "taskId": reply["result"]["task_id"]}

    import_calls: list[str] = []

    def fake_import(items, **kwargs):
        import_calls.append(str(items[0]["offer_id"]))
        return {"result": {"task_id": f"task-{items[0]['offer_id']}"}}

    monkeypatch.setattr(service, "write_back", fake_write_back)
    monkeypatch.setattr(ozon_client, "import_products", fake_import)
    monkeypatch.setattr(ozon_client, "update_product_attributes",
                        lambda *a, **k: pytest.fail("title-only item submitted attributes"))
    monkeypatch.setattr(service, "confirm_import_task",
                        lambda task_id, *a, **k: {"status": "done", "note": "ok"})

    started = batch.start_batch(factory, products, {"optimizeTitle": True})
    state = _wait_group(factory, started["groupId"])
    assert state["status"] == "finished" and state["done"] == 3 and state["failed"] == 0, [
        (row["status"], row["note"], row["warning"]) for row in state["items"]
    ]
    assert sorted(import_calls) == ["WRITE-1", "WRITE-2", "WRITE-3"]
    assert sorted(writes) == ["WRITE-1", "WRITE-2", "WRITE-3"]
    for item in state["items"]:
        assert item["taskId"] == f"task-{item['offerId']}"
        assert "标题已改" in item["note"]


def test_real_optimize_one_safe_cancel_before_write(parallel_env, monkeypatch):
    """The real service checks should_cancel before write_back and never calls Ozon write."""
    factory = parallel_env.factory
    products = _seed_products(factory, [{"sku": "REAL-SKU", "storeId": 1, "ozonOfferId": "REAL-OFF"}])
    product = products[0]
    data = {
        "client_id": "cid", "api_key": "key",
        "info": {
            "id": int(product["ozonProductId"]), "offer_id": product["ozonOfferId"],
            "sku": 12345, "name": "Старое название", "description": "x",
            "primary_image": ["https://cdn.test/1.jpg"],
            "images": [f"https://cdn.test/{i}.jpg" for i in range(2, 8)],
        },
        "attr_info": {"description_category_id": 1, "type_id": 1, "attributes": []},
        "attrs": [], "description": {"description": "x" * 600},
    }
    from erp.shared import ai_config, ozon_client

    monkeypatch.setattr(service, "fetch_product_data", lambda *a, **k: data)
    monkeypatch.setattr(service, "new_record", lambda item: ContentOptimizeRecord(
        store_id=item.get("storeId"), sku=item.get("sku") or "",
        offer_id=item.get("ozonOfferId") or "",
        ozon_product_id=str(item.get("ozonProductId") or ""), title=item.get("title") or "",
    ))
    monkeypatch.setattr(ai_config, "get_purposes_summary", lambda: {
        "text": {"enabled": True, "has_key": True, "model": "fixture"},
        "vision": {"enabled": False, "has_key": False, "model": ""},
    })
    cancelled = {"value": False}

    def fake_ai(*args, **kwargs):
        cancelled["value"] = True
        return json.dumps({"title": "Новое название товара"})

    monkeypatch.setattr(service, "_call_ai", fake_ai)
    monkeypatch.setattr(ozon_client, "import_products", lambda *a, **k: pytest.fail("write must not run after cancel"))
    monkeypatch.setattr(ozon_client, "get_product_content_ratings", lambda *a, **k: [])
    monkeypatch.setattr(service.rating, "fetch", lambda *a, **k: {})
    with factory() as db:
        item = {
            "id": product["id"], "storeId": product["storeId"], "sku": product["sku"],
            "ozonOfferId": product["ozonOfferId"], "ozonProductId": product["ozonProductId"],
            "title": product["title"],
        }
        with pytest.raises(service.OptimizeCancelled):
            service.optimize_one(
                db, item, {"optimizeTitle": True},
                should_cancel=lambda: cancelled["value"],
            )
