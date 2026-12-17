"""Durable batch orchestration for content optimization."""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from ...core import config as core_config
from ...shared.concurrency import limits as concurrency_limits
from . import service
from .models import (
    ContentOptimizeGroup,
    ContentOptimizeItem,
    ContentOptimizeProductLock,
    ContentOptimizeRecord,
)

_REAL_THREAD = threading.Thread
_START_LOCK = threading.Lock()
_TERMINAL = {"done", "skipped", "failed", "partial", "cancelled", "interrupted"}
# 本地已停止处理、但仍等 Ozon 确认或等待人工确认草稿的状态；不参与 100% 完成度计算。
_SETTLED = _TERMINAL | {"pending_submission", "pending_review"}

_FINAL_STAGE = {"done": "finished", "skipped": "finished",
                "pending_submission": "confirming",
                "pending_review": "confirming"}  # 其余状态保留本次 worker 最后一次真实阶段

_STAGE = {
    "queued": (0, "等待执行…"), "reading": (5, "拉取在线商品详情…"),
    "planning": (15, "读取评分缺口和类目候选…"), "ai": (25, "AI 优化中…"),
    "media": (50, "处理中：商品图片或视频…"), "submitting": (65, "校验变更并提交 Ozon…"),
    "confirming": (75, "等待 Ozon 确认写入…"), "attributes": (85, "提交并回读商品属性…"),
    "rating": (95, "读取 Ozon 内容评级…"),
}


class BatchDispatchError(RuntimeError):
    """任务组已落库，但后台线程未能启动；携带 groupId 供调用方保留跟踪。"""

    def __init__(self, group_id: str, message: str):
        super().__init__(message)
        self.group_id = group_id


class DuplicateActiveItemsError(RuntimeError):
    """Requested products overlap active groups (same product / store+offer / store+SKU)."""

    def __init__(self, duplicates: list[dict[str, Any]]):
        self.duplicates = duplicates
        super().__init__("以下商品正在其他任务中处理，请等待完成或刷新历史后重试。")


def _lock_store_id(store_id: Any) -> int | None:
    if isinstance(store_id, bool):
        return None
    try:
        value = int(str(store_id).strip()) if store_id not in (None, "") else 0
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def product_lock_keys(item: dict[str, Any], store_id: Any = None) -> list[str]:
    """Mutual-exclusion keys for one store+offer and store+SKU, sorted to avoid deadlocks."""
    resolved_store = _lock_store_id(store_id if store_id is not None else item.get("storeId"))
    store_token = str(resolved_store) if resolved_store is not None else "0"
    offer = str(item.get("ozonOfferId") or item.get("offerId") or item.get("offer_id") or "").strip()
    sku = str(item.get("sku") or "").strip()
    product = str(item.get("ozonProductId") or item.get("productId") or "").strip()
    keys: list[str] = []
    if offer:
        keys.append(f"store:{store_token}:offer:{offer}"[:160])
    if sku:
        keys.append(f"store:{store_token}:sku:{sku}"[:160])
    if not keys and product:
        keys.append(f"store:{store_token}:product:{product}"[:160])
    return sorted(dict.fromkeys(keys))


def _try_insert_lock(db: Session, values: dict[str, Any]) -> bool:
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert

        stmt = dialect_insert(ContentOptimizeProductLock).values(**values).on_conflict_do_nothing(
            index_elements=["lock_key"]
        )
        return int(db.execute(stmt).rowcount or 0) == 1
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert

        stmt = dialect_insert(ContentOptimizeProductLock).values(**values).on_conflict_do_nothing(
            index_elements=["lock_key"]
        )
        return int(db.execute(stmt).rowcount or 0) == 1
    try:
        if db.get(ContentOptimizeProductLock, values["lock_key"]) is not None:
            return False
        with db.begin_nested():
            db.add(ContentOptimizeProductLock(**values))
            db.flush()
        return True
    except IntegrityError:
        return False


def acquire_product_locks(
    db: Session,
    keys: list[str],
    *,
    group_id: str,
    item_id: int | None = None,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Acquire all keys atomically (insert new, take over expired, otherwise fail fast)."""
    if not keys:
        return True
    now = now or datetime.now()
    ttl = int(ttl_seconds or core_config.product_lock_ttl_seconds())
    expires = now + timedelta(seconds=max(1, ttl))
    try:
        for key in sorted(dict.fromkeys(keys)):
            values = {"lock_key": key, "group_id": group_id, "item_id": item_id,
                      "acquired_at": now, "expires_at": expires}
            if _try_insert_lock(db, values):
                continue
            updated = (
                db.query(ContentOptimizeProductLock)
                .filter(
                    ContentOptimizeProductLock.lock_key == key,
                    or_(
                        ContentOptimizeProductLock.expires_at.is_(None),
                        ContentOptimizeProductLock.expires_at < now,
                    ),
                )
                .update(values, synchronize_session=False)
            )
            if updated == 1:
                continue
            db.rollback()
            return False
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def renew_product_locks(
    db: Session,
    *,
    group_id: str,
    item_id: int | None,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
) -> int:
    now = now or datetime.now()
    ttl = int(ttl_seconds or core_config.product_lock_ttl_seconds())
    query = db.query(ContentOptimizeProductLock).filter(
        ContentOptimizeProductLock.group_id == group_id
    )
    if item_id is not None:
        query = query.filter(ContentOptimizeProductLock.item_id == item_id)
    else:
        query = query.filter(ContentOptimizeProductLock.item_id.is_(None))
    return query.update({"expires_at": now + timedelta(seconds=max(1, ttl))}, synchronize_session=False)


def release_product_locks(
    db: Session,
    keys: list[str],
    *,
    group_id: str,
    item_id: int | None = None,
) -> int:
    if not keys:
        return 0
    query = db.query(ContentOptimizeProductLock).filter(
        ContentOptimizeProductLock.lock_key.in_(list(keys)),
        ContentOptimizeProductLock.group_id == group_id,
    )
    if item_id is not None:
        query = query.filter(ContentOptimizeProductLock.item_id == item_id)
    else:
        query = query.filter(ContentOptimizeProductLock.item_id.is_(None))
    deleted = query.delete(synchronize_session=False)
    db.commit()
    return int(deleted or 0)


def release_locks_for_factory(
    factory: sessionmaker,
    keys: list[str],
    *,
    group_id: str,
    item_id: int | None,
) -> None:
    if not keys:
        return
    try:
        with factory() as db:
            release_product_locks(db, keys, group_id=group_id, item_id=item_id)
    except Exception:  # noqa: BLE001 - lease expires on its own if cleanup fails
        pass


def cleanup_product_locks(factory: sessionmaker, *, only_expired: bool = False,
                          now: datetime | None = None) -> int:
    now = now or datetime.now()
    with factory() as db:
        query = db.query(ContentOptimizeProductLock)
        if only_expired:
            query = query.filter(
                or_(
                    ContentOptimizeProductLock.expires_at.is_(None),
                    ContentOptimizeProductLock.expires_at < now,
                )
            )
        deleted = query.delete(synchronize_session=False)
        db.commit()
        return int(deleted or 0)


def find_active_duplicates(db: Session, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return requested items already meaningfully active in another durable group."""
    active_rows = (
        db.query(ContentOptimizeItem, ContentOptimizeGroup.id)
        .join(ContentOptimizeGroup, ContentOptimizeGroup.id == ContentOptimizeItem.group_id)
        .filter(
            ContentOptimizeGroup.status.in_(("pending", "running", "cancelling")),
            ContentOptimizeItem.status.in_(("pending", "running")),
        )
        .all()
    )
    duplicates: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in items:
        try:
            product_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if product_id in seen:
            continue
        store = _lock_store_id(item.get("storeId"))
        offer = str(item.get("ozonOfferId") or item.get("offerId") or "").strip()
        sku = str(item.get("sku") or "").strip()
        matched_group: str | None = None
        reason = ""
        for active_item, group_id in active_rows:
            if int(active_item.product_id) == product_id:
                matched_group, reason = str(group_id), "商品正在其他任务中处理"
                break
            active_store = _lock_store_id(active_item.store_id)
            if store is not None and active_store == store:
                if offer and str(active_item.offer_id or "").strip() == offer:
                    matched_group, reason = str(group_id), "同店铺同货号商品正在其他任务中处理"
                    break
                if sku and str(active_item.sku or "").strip() == sku:
                    matched_group, reason = str(group_id), "同店铺同 SKU 商品正在其他任务中处理"
                    break
        if matched_group:
            seen.add(product_id)
            duplicates.append({
                "id": product_id, "sku": sku, "offerId": offer,
                "groupId": matched_group, "reason": reason,
            })
    return duplicates


def _item_flags_for_snapshot(item_id: int, *, flags: dict[str, Any],
                             item_flags: dict[int, dict[str, Any]] | None) -> dict[str, Any]:
    """单件开关独立归一化；绝不把组级动作并集或其他商品的动作合并进来。"""
    if item_flags is None:
        return service.normalize_flags(flags)
    shared = service.shared_flags(flags)
    override = item_flags.get(int(item_id))
    if override is None:
        return service.normalize_flags(shared)
    return service.normalize_flags({**shared, **override})


def start_batch(factory: sessionmaker, items: list[dict[str, Any]], flags: dict[str, Any],
                item_flags: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Persist task and item snapshots before dispatching the worker thread.

    ``item_flags`` 为逐商品完整开关映射：每个商品独立归一化并原样写入
    ``ContentOptimizeItem.flags``，执行时只读该快照；组级 ``flags`` 只保留共享策略。
    """
    group_id = uuid.uuid4().hex
    normalized_shared = service.shared_flags(flags)

    # Single API process: serialize the check+insert window so two concurrent
    # HTTP requests cannot both pass the duplicate precheck.  Multi-process
    # safety still comes from the DB lease table at claim time.
    with _START_LOCK:
        with factory() as db:
            duplicates = find_active_duplicates(db, items)
            if duplicates:
                raise DuplicateActiveItemsError(duplicates)
            group = ContentOptimizeGroup(id=group_id, status="running", total=len(items),
                                         flags=json.dumps(normalized_shared, ensure_ascii=False),
                                         started_at=datetime.now())
            db.add(group)
            db.add_all(ContentOptimizeItem(
                group_id=group_id, product_id=int(item["id"]), store_id=_lock_store_id(item.get("storeId")),
                sku=str(item.get("sku") or ""),
                title=str(item.get("title") or ""), image=str(item.get("image") or ""), status="pending",
                offer_id=str(item.get("ozonOfferId") or ""),
                flags=json.dumps(_item_flags_for_snapshot(int(item["id"]), flags=flags, item_flags=item_flags),
                                 ensure_ascii=False),
                previously_optimized=service.has_successful_history(db, str(item.get("sku") or ""), item.get("storeId")),
            ) for item in items)
            db.commit()
    # Unit tests monkeypatch batch.threading with an inline/detached worker and
    # rely on the legacy synchronous path (shared in-memory SQLite connection).
    if getattr(threading, "Thread", None) is not _REAL_THREAD:
        thread = threading.Thread(target=_run_group, args=(group_id, factory, normalized_shared),
                                  daemon=True, name=f"content-optimize-{group_id[:12]}")
        try:
            thread.start()
        except Exception as exc:
            message = f"后台任务线程启动失败：{type(exc).__name__}: {exc}"
            _mark_dispatch_failed(factory, group_id, message)
            raise BatchDispatchError(group_id, message) from exc
        return {"groupId": group_id, "total": len(items)}
    try:
        from .batch_runner import get_batch_runner

        get_batch_runner().submit_group(factory, group_id, normalized_shared)
    except Exception as exc:
        message = f"后台任务派发失败：{type(exc).__name__}: {exc}"
        _mark_dispatch_failed(factory, group_id, message)
        raise BatchDispatchError(group_id, message) from exc
    return {"groupId": group_id, "total": len(items)}


def _mark_dispatch_failed(factory: sessionmaker, group_id: str, message: str) -> None:
    with factory() as db:
        group = db.get(ContentOptimizeGroup, group_id)
        if group:
            group.status = "failed"
            group.error = message
            group.finished_at = datetime.now()
            for entry in db.query(ContentOptimizeItem).filter_by(group_id=group_id).all():
                if entry.status in ("pending", "running"):
                    entry.status = "failed"
                    entry.note = message
                    entry.stage = "finished"
                    entry.finished_at = datetime.now()
            _refresh_counts(db, group)
            db.commit()


def _refresh_counts(db: Session, group: ContentOptimizeGroup) -> None:
    counts: dict[str, int] = {}
    for status, count in db.query(ContentOptimizeItem.status, func.count()).filter(
        ContentOptimizeItem.group_id == group.id
    ).group_by(ContentOptimizeItem.status).all():
        counts[status] = count
    group.done = counts.get("done", 0)
    group.running = counts.get("running", 0)
    group.skipped = counts.get("skipped", 0)
    group.failed = counts.get("failed", 0)
    group.partial = counts.get("partial", 0)
    group.cancelled = counts.get("cancelled", 0)
    group.pending_submission = counts.get("pending_submission", 0)


def _run_group(group_id: str, factory: sessionmaker, flags: dict[str, Any]) -> None:
    with factory() as db:
        group = db.get(ContentOptimizeGroup, group_id)
        if not group:
            return
        item_ids = [row.id for row in db.query(ContentOptimizeItem).filter_by(group_id=group_id).order_by(ContentOptimizeItem.id)]
    for item_row_id in item_ids:
        with factory() as db:
            group = db.get(ContentOptimizeGroup, group_id)
            entry = db.get(ContentOptimizeItem, item_row_id)
            if not group or not entry:
                return
            if group.status in ("cancelling", "cancelled"):
                entry.status = "cancelled"
                entry.note = "任务已取消，尚未开始处理。"
                _refresh_counts(db, group)
                db.commit()
                continue
            entry.status = "running"
            entry.stage = "reading"
            entry.note = _STAGE[entry.stage][1]
            db.commit()
            product_id = entry.product_id
            try:
                stored = json.loads(entry.flags or "{}")
            except ValueError:
                stored = {}
            if stored:
                # 逐商品快照为准，独立归一化（含套图/补图模板保留），不叠加其他商品的动作。
                effective_flags = service.normalize_flags(stored)
            else:
                effective_flags = service.normalize_flags(flags)

        result: dict[str, Any]
        try:
            with factory() as db:
                from ..online_products import service as op_service
                item = op_service.find_by_id(db, product_id)
                if not item:
                    result = {"status": "failed", "note": "在线商品已删除或不存在。"}
                else:
                    record = service.new_record(item)
                    db.add(record)
                    db.flush()
                    db.get(ContentOptimizeItem, item_row_id).record_id = record.id

                    def checkpoint(stage: str, rating_before: float | None) -> None:
                        current = db.get(ContentOptimizeItem, item_row_id)
                        if current and current.status == "running":
                            current.stage = stage
                            current.note = _STAGE[stage][1]
                            current.rating_before = rating_before
                            db.commit()
                    result = service.optimize_one(db, item, effective_flags, record=record, on_stage=checkpoint)
                    db.commit()
        except Exception as exc:  # one product failure must not cancel the group
            result = {"status": "failed", "note": f"{type(exc).__name__}: {exc}"}
        status = result.get("status", "failed")
        if status not in _SETTLED:
            status = "failed"
        with factory() as db:
            entry = db.get(ContentOptimizeItem, item_row_id)
            group = db.get(ContentOptimizeGroup, group_id)
            if not entry or not group:
                continue
            entry.status = status
            entry.stage = _FINAL_STAGE.get(status, entry.stage or "finished")
            entry.note = str(result.get("note") or "")
            entry.warning = str(result.get("warning") or "")
            entry.task_id = str(result.get("taskId") or "")
            _refresh_counts(db, group)
            db.commit()
    with factory() as db:
        group = db.get(ContentOptimizeGroup, group_id)
        if group:
            _refresh_counts(db, group)
            if group.cancelled:
                group.status = "cancelled"
            elif group.pending_submission or db.query(ContentOptimizeItem).filter_by(
                    group_id=group_id, status="pending_review").count():
                group.status = "finished_pending"
            else:
                group.status = "finished"
            group.finished_at = datetime.now()
            db.commit()


def effective_item_flags(entry: ContentOptimizeItem, flags_default: dict[str, Any]) -> dict[str, Any]:
    try:
        stored = json.loads(entry.flags or "{}")
    except ValueError:
        stored = {}
    if stored:
        # 逐商品快照为准，独立归一化（含套图/补图模板保留），不叠加其他商品的动作。
        return service.normalize_flags(stored)
    return service.normalize_flags(flags_default)


def execute_claimed_item(
    factory: sessionmaker,
    group_id: str,
    item_id: int,
    flags_default: dict[str, Any],
    *,
    checkpoint_cb=None,
    should_cancel=None,
) -> dict[str, Any]:
    """Run one already-claimed item in its own sessions, mirroring the legacy worker body."""
    with factory() as db:
        entry = db.get(ContentOptimizeItem, item_id)
        if not entry:
            return {"status": "failed", "note": "任务项不存在。"}
        product_id = entry.product_id
        effective_flags = effective_item_flags(entry, flags_default)

    result: dict[str, Any]
    try:
        with factory() as db:
            from ..online_products import service as op_service

            item = op_service.find_by_id(db, product_id)
            if not item:
                result = {"status": "failed", "note": "在线商品已删除或不存在。"}
            else:
                record = service.new_record(item)
                db.add(record)
                db.flush()
                current = db.get(ContentOptimizeItem, item_id)
                if current is not None:
                    current.record_id = record.id
                # Persist the record link and release the write transaction
                # before long external reads/AI work so parallel workers and
                # SQLite tests do not serialize on an open write lock.
                db.commit()

                def checkpoint(stage: str, rating_before: float | None) -> None:
                    current_item = db.get(ContentOptimizeItem, item_id)
                    if current_item and current_item.status == "running":
                        current_item.stage = stage
                        current_item.note = _STAGE[stage][1]
                        current_item.rating_before = rating_before
                        current_item.heartbeat_at = datetime.now()
                        if checkpoint_cb is not None:
                            checkpoint_cb(db, current_item)
                        db.commit()

                try:
                    result = service.optimize_one(
                        db, item, effective_flags, record=record,
                        on_stage=checkpoint, should_cancel=should_cancel,
                    )
                    db.commit()
                except service.OptimizeCancelled:
                    if record.id:
                        record.status = "cancelled"
                        record.result_note = "任务已取消，未写入 Ozon。"
                        record.finished_at = datetime.now()
                        db.commit()
                    result = {"status": "cancelled", "note": "任务已取消，未写入 Ozon。"}
    except Exception as exc:  # one product failure must not cancel the group
        result = {"status": "failed", "note": f"{type(exc).__name__}: {exc}"}
    return result


def _finalize_group_if_done(db: Session, group: ContentOptimizeGroup, now: datetime | None = None) -> bool:
    """Recompute counts under a locked group row and finish only when nothing is active."""
    _refresh_counts(db, group)
    pending = (
        db.query(func.count(ContentOptimizeItem.id))
        .filter(
            ContentOptimizeItem.group_id == group.id,
            ContentOptimizeItem.status.in_(("pending", "running")),
        )
        .scalar()
        or 0
    )
    if pending:
        return False
    if group.status not in ("running", "cancelling"):
        return False
    pending_review = (
        db.query(func.count(ContentOptimizeItem.id))
        .filter(
            ContentOptimizeItem.group_id == group.id,
            ContentOptimizeItem.status == "pending_review",
        )
        .scalar()
        or 0
    )
    if group.cancelled:
        group.status = "cancelled"
    elif group.pending_submission or pending_review:
        group.status = "finished_pending"
    else:
        group.status = "finished"
    group.finished_at = now or datetime.now()
    return True


def finalize_group(factory: sessionmaker, group_id: str) -> bool:
    """Short transaction with a group-row lock; safe to call from every worker."""
    with factory() as db:
        group = (
            db.query(ContentOptimizeGroup)
            .filter(ContentOptimizeGroup.id == group_id)
            .with_for_update()
            .one_or_none()
        )
        if not group:
            return False
        if _finalize_group_if_done(db, group):
            db.commit()
            return True
        db.rollback()
        return False


def progress(group_id: str, db: Session) -> dict[str, Any] | None:
    group = db.get(ContentOptimizeGroup, group_id)
    if not group:
        return None
    entries = db.query(ContentOptimizeItem).filter_by(group_id=group_id).order_by(ContentOptimizeItem.id).all()
    record_ids = [row.record_id for row in entries if row.record_id is not None]
    records = {row.id: row for row in db.query(ContentOptimizeRecord).filter(ContentOptimizeRecord.id.in_(record_ids))} if record_ids else {}
    items = [_progress_item(row, records.get(row.record_id)) for row in entries]
    counts: dict[str, int] = {}
    for row in items:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    status = group.status
    if status in {"finished", "finished_pending"}:
        status = ("finished_pending"
                  if counts.get("pending_submission") or counts.get("pending_review")
                  else "finished")
    terminal_count = sum(counts.get(key, 0) for key in
                         ("done", "skipped", "failed", "partial", "cancelled", "interrupted"))
    awaiting_confirmation = bool(counts.get("pending_submission") or counts.get("pending_review"))
    awaiting_review = bool(counts.get("pending_review"))
    if status == "finished_pending":
        phase = "pending_confirmation"
    elif status in {"finished", "cancelled", "interrupted", "failed"}:
        phase = "finished"
    else:
        phase = "processing"
    current_limits = concurrency_limits()
    return {
        "groupId": group.id, "status": status, "phase": phase, "total": group.total,
        "previouslyOptimized": sum(row.previously_optimized for row in entries),
        "percent": sum(
            (75 if row["status"] in {"pending_submission", "pending_review"} else
             100 if row["status"] in _TERMINAL else _STAGE.get(row["stage"], (0, ""))[0])
            for row in items
        ) // len(items) if items else 0,
        "settled": terminal_count,
        "awaitingConfirmation": awaiting_confirmation,
        "awaitingReview": awaiting_review,
        "done": counts.get("done", 0), "running": counts.get("running", 0), "skipped": counts.get("skipped", 0),
        "failed": counts.get("failed", 0), "partial": counts.get("partial", 0), "cancelled": counts.get("cancelled", 0),
        "interrupted": counts.get("interrupted", 0),
        "pending_submission": counts.get("pending_submission", 0),
        "pending_review": counts.get("pending_review", 0),
        "createdAt": group.created_at.strftime("%Y-%m-%d %H:%M:%S") if group.created_at else "",
        "finishedAt": group.finished_at.strftime("%Y-%m-%d %H:%M:%S") if group.finished_at else "",
        "concurrency": {
            "global": current_limits["batchGlobal"],
            "perStore": current_limits["batchPerStore"],
            "running": counts.get("running", 0),
            "aiText": current_limits["aiText"],
            "aiVision": current_limits["aiVision"],
            "aiImage": current_limits["aiImage"],
            "imageProcess": current_limits["imageProcess"],
            "video": current_limits["video"],
            "ozonStoreRead": current_limits["ozonStoreRead"],
            "ozonStoreWrite": current_limits["ozonStoreWrite"],
        },
        "limits": current_limits,
        "items": items,
    }


def _progress_item(row: ContentOptimizeItem, record: ContentOptimizeRecord | None) -> dict[str, Any]:
    result = {"id": row.product_id, "sku": row.sku, "title": row.title, "image": row.image,
              "offerId": row.offer_id, "ratingBefore": row.rating_before, "stage": row.stage,
              "status": row.status, "note": row.note, "warning": row.warning, "taskId": row.task_id}
    if record is not None:
        report = service.history_row(record)
        result.update(historyId=record.id, attributeGroup=report["attributeGroup"],
                      media=report["media"], scoreGroups=report["scoreGroups"])
        for key in ("phase", "draftId", "draftVersion", "draftStatus", "contentHash"):
            if report.get(key) is not None:
                result[key] = report[key]
        if row.status in _SETTLED and record.finished_at:
            result.update({key: report[key] for key in ("ratingAfter", "scoreBefore", "scoreExpected", "scoreSynced",
                                                        "scoreActual", "scoreSyncState", "scoreSyncDueAt",
                                                        "scoreSyncLastAt", "scoreSyncError", "scoreSyncSettledAt",
                                                        "platformRating", "attributes", "attributeCompletion", "canRefresh")})
            if row.status in {"pending_submission", "pending_review", "done", "partial", "failed"} and report["status"] in _SETTLED:
                result.update(status=report["status"], note=report["resultNote"] or result["note"], warning=report["error"])
    if result["status"] in {"pending_submission", "pending_review"}:
        result["stage"] = "confirming"
    elif row.status in {"pending_submission", "pending_review"}:
        result["stage"] = "finished"
    return result


def cancel(group_id: str, db: Session) -> bool:
    """Stop dispatching new items and cancel every pending item immediately.

    In-flight workers keep running to a safe point (or to completion once an Ozon
    write has begun); the last worker finalizes the group as ``cancelled``.
    """
    group = db.get(ContentOptimizeGroup, group_id)
    if not group or group.status not in ("pending", "running"):
        return False
    group.status = "cancelling"
    now = datetime.now()
    entries = db.query(ContentOptimizeItem).filter_by(group_id=group_id).all()
    for entry in entries:
        if entry.status == "pending":
            entry.status = "cancelled"
            entry.note = "任务已取消，尚未开始处理。"
            entry.finished_at = now
    db.flush()
    _refresh_counts(db, group)
    running = (
        db.query(func.count(ContentOptimizeItem.id))
        .filter(
            ContentOptimizeItem.group_id == group_id,
            ContentOptimizeItem.status.in_(("pending", "running")),
        )
        .scalar()
        or 0
    )
    if not running:
        _finalize_group_if_done(db, group, now)
    db.commit()
    try:
        from .batch_runner import wake_batch_runner

        wake_batch_runner()
    except Exception:  # noqa: BLE001 - cancellation remains durable in DB
        pass
    return True


def mark_interrupted(factory: sessionmaker) -> int:
    """Mark tasks left active by a process restart; never claim they resumed."""
    changed = 0
    now = datetime.now()
    with factory() as db:
        groups = db.query(ContentOptimizeGroup).filter(ContentOptimizeGroup.status.in_(("pending", "running", "cancelling"))).all()
        for group in groups:
            for item in db.query(ContentOptimizeItem).filter(ContentOptimizeItem.group_id == group.id,
                                                               ContentOptimizeItem.status.in_(("pending", "running"))).all():
                item.status = "interrupted"
                item.note = "服务重启时任务未完成；需重新选择并启动。"
                item.finished_at = now
                changed += 1
            _refresh_counts(db, group)
            group.status = "interrupted"
            group.finished_at = now
        db.commit()
    # Single API process: any leftover lease belongs to the previous process.
    try:
        cleanup_product_locks(factory)
    except Exception:  # noqa: BLE001 - old DB may not have the migration yet
        pass
    return changed


def has_database_tables(db: Session) -> bool:
    from sqlalchemy import inspect
    inspector = inspect(db.connection())
    names = set(inspector.get_table_names())
    required_tables = {
        "content_optimize_records", "content_optimize_groups",
        "content_optimize_items", "content_optimize_product_locks",
    }
    if not required_tables.issubset(names):
        return False
    columns = {row["name"] for row in inspector.get_columns("content_optimize_items")}
    return {
        "offer_id", "rating_before", "stage", "previously_optimized", "record_id",
        "store_id", "started_at", "finished_at", "claimed_by", "heartbeat_at",
    }.issubset(columns)
