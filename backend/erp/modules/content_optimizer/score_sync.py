"""Persistent expected-score sync for content optimization records.

The optimizer projects an expected Ozon content rating; Ozon recalculates the official
rating asynchronously (~5 minutes). This module persists that pending task on the record,
lets the background poller batch-read official ratings per store, decides synced /
unchanged / retry / failed / superseded, and updates the online-product official cache
with the exact store + product + offer identity.
"""
from __future__ import annotations

import json
import os
import random
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ...shared import ozon_client
from ...shared.ozon_client import OzonAPIError
from . import rating
from .models import ContentOptimizeRecord as Record

PENDING = "pending"
CHECKING = "checking"
SYNCED = "synced"
UNCHANGED = "unchanged"
FAILED = "failed"
SUPERSEDED = "superseded"
ACTIVE_STATES = (PENDING, CHECKING, FAILED)

_BATCH_SKUS = 100
_DEFAULT_FAILURE_BACKOFF = (30, 60, 120, 300)
_DEFAULT_UNCHANGED_BACKOFF = (60, 120, 300)


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def sync_delay_seconds() -> float:
    return _env_number("CONTENT_SCORE_SYNC_DELAY_SECONDS", 300.0)


def jitter_seconds() -> float:
    return max(0.0, _env_number("CONTENT_SCORE_SYNC_JITTER_SECONDS", 30.0))


def unchanged_grace_seconds() -> float:
    return max(0.0, _env_number("CONTENT_SCORE_SYNC_UNCHANGED_GRACE_SECONDS", 600.0))


def poll_interval_seconds() -> float:
    return max(1.0, _env_number("CONTENT_SCORE_SYNC_POLL_SECONDS", 30.0))


def fail_threshold() -> int:
    value = int(_env_number("CONTENT_SCORE_SYNC_FAIL_THRESHOLD", 3))
    return max(1, value)


def failure_backoff() -> tuple[int, ...]:
    return _DEFAULT_FAILURE_BACKOFF


def unchanged_backoff() -> tuple[int, ...]:
    return _DEFAULT_UNCHANGED_BACKOFF


def _as_score(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 1)


def _platform_state(record: Record) -> dict[str, Any]:
    try:
        state = json.loads(record.report_after or "{}")
    except (TypeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _record_sku(record: Record, platform: dict[str, Any] | None = None) -> int:
    state = platform if isinstance(platform, dict) else _platform_state(record)
    sku = rating.positive_id(state.get("sku"))
    if not sku:
        sku = rating.positive_id(record.sku)
    return sku


def _before_score(record: Record) -> float | None:
    before = _as_score(record.rating_before)
    if before is not None:
        return before
    plan = _platform_state(record).get("scorePlan")
    if isinstance(plan, dict):
        return _as_score(plan.get("before"))
    return None


def _short_error(message: str) -> str:
    text = " ".join(str(message or "").split())
    return text[:180] or "Ozon 查询暂未成功，稍后重试。"


def _api_error_message(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    if status == 429:
        return "Ozon 查询限流，稍后自动重试。"
    return "Ozon 查询暂未成功，稍后自动重试。"


# ---------------------------------------------------------------- 任务创建/恢复

def schedule_new_sync(record: Record, projection: dict[str, Any], *, now: datetime | None = None) -> None:
    """Initialize a pending expected-score sync task on a freshly completed record."""
    expected = _as_score(projection.get("expected"))
    if expected is None:
        return
    stamp = now or datetime.now()
    delay = sync_delay_seconds()
    jitter = random.uniform(0.0, jitter_seconds()) if jitter_seconds() > 0 else 0.0
    record.score_expected = expected
    record.score_sync_state = PENDING
    record.score_sync_due_at = stamp + timedelta(seconds=delay + jitter)
    record.score_sync_last_at = None
    record.score_sync_attempts = 0
    record.score_sync_error = ""
    record.score_sync_settled_at = None


def supersede_older(session: Session, record: Record) -> int:
    """A new record for the same identity replaces older pending sync tasks."""
    if not record.ozon_product_id and not record.offer_id:
        return 0
    rows = session.scalars(
        select(Record).where(
            Record.id != record.id,
            Record.store_id == record.store_id,
            Record.ozon_product_id == record.ozon_product_id,
            Record.offer_id == record.offer_id,
            Record.score_sync_state.in_((PENDING, CHECKING)),
        )
    ).all()
    for old in rows:
        old.score_sync_state = SUPERSEDED
        old.score_sync_last_at = datetime.now()
        old.score_sync_error = ""
    if rows:
        session.flush()
    return len(rows)


def recover_checking(session: Session) -> int:
    """Roll back records left in the internal checking state by a previous process."""
    result = session.execute(
        update(Record).where(Record.score_sync_state == CHECKING).values(score_sync_state=PENDING)
    )
    session.commit()
    return int(result.rowcount or 0)


# ---------------------------------------------------------------- 决策

def _newer_record_exists(session: Session, record: Record) -> bool:
    return session.query(Record.id).filter(
        Record.id > record.id,
        Record.store_id == record.store_id,
        Record.ozon_product_id == record.ozon_product_id,
        Record.offer_id == record.offer_id,
        Record.status != "skipped",
    ).first() is not None


def _failure_state(record: Record, now: datetime, message: str, *, manual: bool = False) -> dict[str, Any]:
    old_attempts = int(record.score_sync_attempts or 0)
    attempts = old_attempts + 1
    old_state = str(record.score_sync_state or "")
    should_fail = attempts >= fail_threshold() or (manual and old_state == FAILED)
    offsets = failure_backoff()
    delay = offsets[min(old_attempts, len(offsets) - 1)]
    return {
        "score_sync_state": FAILED if should_fail else PENDING,
        "score_sync_last_at": now,
        "score_sync_attempts": attempts,
        "score_sync_due_at": now + timedelta(seconds=delay),
        "score_sync_error": _short_error(message),
    }


def _success_state(record: Record, official: float, now: datetime) -> dict[str, Any]:
    before = _before_score(record)
    if before is None or official != before:
        return {
            "rating_after": official,
            "score_sync_state": SYNCED,
            "score_sync_last_at": now,
            "score_sync_settled_at": now,
            "score_sync_error": "",
        }
    due_at = record.score_sync_due_at
    anchor = due_at or now
    if now < anchor + timedelta(seconds=unchanged_grace_seconds()):
        old_attempts = int(record.score_sync_attempts or 0)
        offsets = unchanged_backoff()
        delay = offsets[min(old_attempts, len(offsets) - 1)]
        # Keep the original due_at as the grace anchor; last_at + backoff gates the next retry.
        values: dict[str, Any] = {
            "score_sync_state": PENDING,
            "score_sync_last_at": now,
            "score_sync_attempts": old_attempts + 1,
            "score_sync_error": "",
            "_next_retry_at": now + timedelta(seconds=delay),
        }
        if due_at is None:
            values["score_sync_due_at"] = now
        return values
    return {
        "score_sync_state": UNCHANGED,
        "score_sync_last_at": now,
        "score_sync_settled_at": now,
        "score_sync_error": "",
    }


def _retry_gap_seconds(attempts: int) -> float:
    offsets = unchanged_backoff()
    index = max(0, min(int(attempts or 1) - 1, len(offsets) - 1))
    return float(offsets[index])


def _retry_ready(record: Record, now: datetime) -> bool:
    due_at = record.score_sync_due_at
    if due_at is not None and due_at > now:
        return False
    if record.score_sync_state != PENDING:
        return True
    if due_at is not None and now >= due_at + timedelta(seconds=unchanged_grace_seconds()):
        return True
    last_at = record.score_sync_last_at
    if last_at is None:
        return True
    # Failure/backoff already moved due_at beyond last_at; unchanged retries keep due_at fixed.
    if due_at is not None and due_at > last_at:
        return True
    gap = _retry_gap_seconds(int(record.score_sync_attempts or 1))
    return last_at + timedelta(seconds=gap) <= now


# ---------------------------------------------------------------- 写入与缓存

def _build_payload(official: float, latest: dict[str, Any] | None, sku: int) -> dict[str, Any]:
    from ..online_products import service as op_service

    raw_groups = latest.get("groups") if isinstance(latest, dict) else None
    return op_service.content_rating_payload(sku, official, raw_groups)


def _apply_cache(session: Session, record: Record, payload: dict[str, Any], sku: int) -> int:
    from ..online_products import service as op_service

    try:
        return op_service.apply_official_rating(
            session,
            store_id=record.store_id,
            ozon_product_id=record.ozon_product_id,
            offer_id=record.offer_id,
            sku=sku,
            rating_payload=payload,
        )
    except Exception as exc:  # noqa: BLE001 - record settlement must not be lost to cache errors
        print(f"[内容评分同步] 在线商品缓存更新失败 record={record.id}: {exc}")
        return 0


def _write_values(session: Session, record: Record, values: dict[str, Any],
                  *, conditional_state: str | None, commit: bool) -> bool:
    stored = {key: value for key, value in values.items() if not key.startswith("_")}
    if conditional_state is not None:
        result = session.execute(
            update(Record)
            .where(Record.id == record.id, Record.score_sync_state == conditional_state)
            .values(**stored)
        )
        if (result.rowcount or 0) != 1:
            return False
    else:
        for key, value in stored.items():
            setattr(record, key, value)
        session.flush()
    if commit:
        session.commit()
    return True


def apply_observation(session: Session, record: Record, latest: dict[str, Any] | None, *,
                      now: datetime | None = None, official: float | None = None,
                      rating_payload: dict[str, Any] | None = None, manual: bool = False,
                      conditional_state: str | None = None, commit: bool = False) -> dict[str, Any]:
    """Settle one record from an official rating observation.

    `conditional_state='checking'` is used by the background poller so only the claimer
    can transition the row; manual refresh holds a row lock and passes None.
    """
    stamp = now or datetime.now()
    platform = _platform_state(record)
    sku = _record_sku(record, platform)
    state_before = str(record.score_sync_state or "")

    if _newer_record_exists(session, record):
        values = {"score_sync_state": SUPERSEDED, "score_sync_last_at": stamp, "score_sync_error": ""}
        _write_values(session, record, values, conditional_state=conditional_state, commit=commit)
        return {"recordId": record.id, "outcome": SUPERSEDED, "state": SUPERSEDED, "cacheUpdated": 0}

    if state_before in {SYNCED, UNCHANGED, SUPERSEDED} or (
        state_before == "" and record.rating_after is not None
    ):
        return {"recordId": record.id, "outcome": state_before or SYNCED,
                "state": state_before or SYNCED, "cacheUpdated": 0}

    if official is None and latest is not None:
        official = rating.score(latest)
    if official is not None:
        official = round(float(official), 1)

    has_sync_context = (
        state_before in ACTIVE_STATES
        or record.score_expected is not None
        or bool(isinstance(platform.get("scorePlan"), dict))
    )

    if official is None:
        if not has_sync_context:
            return {"recordId": record.id, "outcome": "unavailable", "state": state_before or "unavailable",
                    "cacheUpdated": 0}
        values = _failure_state(record, stamp, "Ozon 未返回有效内容评分，稍后自动重试。", manual=manual)
        _write_values(session, record, values, conditional_state=conditional_state, commit=commit)
        return {"recordId": record.id, "outcome": values["score_sync_state"],
                "state": values["score_sync_state"], "error": values["score_sync_error"], "cacheUpdated": 0}

    if not has_sync_context:
        # Legacy record without an expected-score sync task: preserve the original behavior.
        if _before_score(record) is not None and official != _before_score(record):
            values = {"rating_after": official, "score_sync_state": SYNCED, "score_sync_last_at": stamp,
                      "score_sync_settled_at": stamp, "score_sync_error": ""}
            _write_values(session, record, values, conditional_state=conditional_state, commit=commit)
            payload = rating_payload or _build_payload(official, latest, sku)
            updated = _apply_cache(session, record, payload, sku)
            if commit:
                session.commit()
            return {"recordId": record.id, "outcome": SYNCED, "state": SYNCED, "cacheUpdated": updated}
        return {"recordId": record.id, "outcome": "unchanged_legacy", "state": state_before or "",
                "cacheUpdated": 0}

    values = _success_state(record, official, stamp)
    outcome = values["score_sync_state"]
    ok = _write_values(session, record, values, conditional_state=conditional_state, commit=False)
    if not ok:
        session.rollback()
        return {"recordId": record.id, "outcome": "skipped_locked", "state": state_before, "cacheUpdated": 0}
    updated = 0
    if outcome in {SYNCED, UNCHANGED}:
        payload = rating_payload or _build_payload(official, latest, sku)
        updated = _apply_cache(session, record, payload, sku)
    if commit:
        session.commit()
    return {"recordId": record.id, "outcome": outcome, "state": outcome, "official": official,
            "cacheUpdated": updated}


def _fail_claimed(session: Session, record: Record, now: datetime, message: str) -> dict[str, Any]:
    values = _failure_state(record, now, message)
    ok = _write_values(session, record, values, conditional_state=CHECKING, commit=True)
    if not ok:
        session.rollback()
        return {"recordId": record.id, "outcome": "skipped_locked", "cacheUpdated": 0}
    return {"recordId": record.id, "outcome": values["score_sync_state"],
            "state": values["score_sync_state"], "error": values["score_sync_error"], "cacheUpdated": 0}


# ---------------------------------------------------------------- 后台批量回读

def _claim_due(session: Session, now: datetime, limit: int) -> list[Record]:
    candidates = session.scalars(
        select(Record)
        .where(Record.score_sync_state == PENDING, Record.score_sync_due_at.is_not(None),
               Record.score_sync_due_at <= now)
        .order_by(Record.score_sync_due_at.asc(), Record.id.asc())
        .limit(max(1, int(limit)))
    ).all()
    claimed: list[Record] = []
    for record in candidates:
        if not _retry_ready(record, now):
            continue
        old_last = record.score_sync_last_at
        condition = [Record.id == record.id, Record.score_sync_state == PENDING,
                     Record.score_sync_due_at <= now]
        if old_last is None:
            condition.append(Record.score_sync_last_at.is_(None))
        else:
            condition.append(Record.score_sync_last_at == old_last)
        result = session.execute(
            update(Record).where(*condition).values(score_sync_state=CHECKING)
        )
        if (result.rowcount or 0) == 1:
            claimed.append(record)
    session.commit()
    return claimed


def _store_credentials(session: Session, store_id: Any) -> tuple[dict[str, str] | None, str]:
    from ..online_products import service as op_service

    try:
        client_id, api_key, _, store_pk = op_service.get_store_info(session, store_id)
    except Exception:  # noqa: BLE001 - credential lookup failure is recorded on the task
        return None, "原店铺凭证不可用，未查询 Ozon。"
    try:
        expected_pk = int(store_id)
    except (TypeError, ValueError):
        expected_pk = None
    if not client_id or not api_key or store_pk != expected_pk:
        return None, "原店铺凭证不可用，未查询 Ozon。"
    return {"client_id": client_id, "api_key": api_key}, ""


def run_due(session: Session, *, now: datetime | None = None, limit: int = 200) -> dict[str, Any]:
    """Scan due pending records, batch read ratings per store (<=100 SKUs), settle each."""
    stamp = now or datetime.now()
    claimed = _claim_due(session, stamp, limit)
    summary: dict[str, Any] = {"claimed": len(claimed), "synced": 0, "unchanged": 0, "pending": 0,
                               "failed": 0, "superseded": 0, "skipped_locked": 0}
    if not claimed:
        return summary
    from ..online_products import service as op_service

    by_store: dict[Any, list[int]] = {}
    for record in claimed:
        by_store.setdefault(record.store_id, []).append(record.id)

    for store_id, record_ids in by_store.items():
        credentials, credential_error = _store_credentials(session, store_id)
        records = session.scalars(select(Record).where(Record.id.in_(record_ids))).all()
        if credentials is None:
            for record in records:
                result = _fail_claimed(session, record, stamp, credential_error)
                _count(summary, result)
            continue
        sku_records: dict[int, list[Record]] = {}
        for record in records:
            sku = _record_sku(record)
            if not sku:
                result = _fail_claimed(session, record, stamp, "缺少有效 Ozon SKU，未查询 Ozon。")
                _count(summary, result)
                continue
            sku_records.setdefault(sku, []).append(record)
        skus = list(sku_records)
        for offset in range(0, len(skus), _BATCH_SKUS):
            chunk = skus[offset:offset + _BATCH_SKUS]
            try:
                rows = ozon_client.get_product_content_ratings(
                    chunk, client_id=credentials["client_id"], api_key=credentials["api_key"]
                ) or []
            except (OzonAPIError, ValueError, TypeError, OSError) as exc:
                message = _api_error_message(exc)
                for sku in chunk:
                    for record in sku_records[sku]:
                        result = _fail_claimed(session, record, stamp, message)
                        _count(summary, result)
                continue
            by_sku: dict[int, list[dict[str, Any]]] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                row_sku = rating.positive_id(row.get("sku"))
                if row_sku:
                    by_sku.setdefault(row_sku, []).append(row)
            for sku in chunk:
                matches = by_sku.get(sku) or []
                latest = matches[0] if len(matches) == 1 else None
                for record in sku_records[sku]:
                    if latest is None or rating.score(latest) is None:
                        result = _fail_claimed(session, record, stamp, "Ozon 未返回有效内容评分，稍后自动重试。")
                        _count(summary, result)
                        continue
                    # Each record settles in its own transaction so one failure cannot roll back others.
                    result = apply_observation(
                        session, record, latest, now=stamp, official=round(rating.score(latest) or 0.0, 1),
                        manual=False, conditional_state=CHECKING, commit=True,
                    )
                    _count(summary, result)
    return summary


def _count(summary: dict[str, Any], result: dict[str, Any]) -> None:
    outcome = result.get("outcome")
    if outcome in summary:
        summary[outcome] += 1
    elif outcome == "unchanged_legacy":
        summary["unchanged"] += 1


# ---------------------------------------------------------------- 单条手动刷新

def sync_record_now(session: Session, record_id: int, *, now: datetime | None = None,
                    latest: dict[str, Any] | None = None, official: float | None = None,
                    rating_payload: dict[str, Any] | None = None,
                    manual: bool = True) -> dict[str, Any] | None:
    """Immediately read back one record's official rating and settle it."""
    record = session.get(Record, record_id, with_for_update=True)
    if record is None:
        return None
    if manual and _newer_record_exists(session, record):
        raise ValueError("该商品已有更新的优化记录，请刷新最新一条。")
    stamp = now or datetime.now()
    platform = _platform_state(record)
    sku = _record_sku(record, platform)
    if latest is None and official is None and rating_payload is None:
        from ..online_products import service as op_service

        client_id, api_key, _, store_pk = op_service.get_store_info(session, record.store_id)
        try:
            expected_pk = int(record.store_id)
        except (TypeError, ValueError):
            expected_pk = None
        if not client_id or not api_key or store_pk != expected_pk:
            raise ValueError("原店铺凭证不可用，未查询 Ozon。")
        latest = rating.fetch(sku, {"client_id": client_id, "api_key": api_key})
    return apply_observation(session, record, latest, now=stamp, official=official,
                             rating_payload=rating_payload, manual=manual,
                             conditional_state=None, commit=False)


def latest_record_for_identity(session: Session, *, store_id: Any, ozon_product_id: Any,
                               offer_id: Any) -> Record | None:
    product_id = str(ozon_product_id or "").strip()
    if not product_id:
        return None
    try:
        store_pk = int(store_id)
    except (TypeError, ValueError):
        return None
    return session.scalars(
        select(Record)
        .where(Record.store_id == store_pk, Record.ozon_product_id == product_id,
               Record.offer_id == str(offer_id or "").strip(), Record.status != "skipped")
        .order_by(Record.id.desc())
        .limit(1)
    ).first()


def settle_latest_with_payload(session: Session, *, store_id: Any, ozon_product_id: Any,
                               offer_id: Any, rating_payload: dict[str, Any], official: float | None,
                               now: datetime | None = None, manual: bool = True) -> Record | None:
    """Settle the latest pending/failed record for a product after a direct official read."""
    record = latest_record_for_identity(session, store_id=store_id, ozon_product_id=ozon_product_id,
                                        offer_id=offer_id)
    if record is None:
        return None
    state = str(record.score_sync_state or "")
    has_legacy_plan = bool(isinstance(_platform_state(record).get("scorePlan"), dict))
    if state not in ACTIVE_STATES and not (state == "" and has_legacy_plan):
        return record
    # Lock and re-check before settling.
    locked = session.get(Record, record.id, with_for_update=True)
    if locked is None:
        return None
    apply_observation(session, locked, None, now=now, official=official,
                      rating_payload=rating_payload, manual=manual,
                      conditional_state=None, commit=False)
    return locked
