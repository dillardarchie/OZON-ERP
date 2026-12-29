"""采集箱类目自动同步持久化任务（P1-3）。

职责：
- 持久化 ``catalog_category_sync_jobs`` / ``catalog_category_sync_job_items``；
- 幂等入队：同一时间只保留一个活动任务，重复调用只增量追加需要同步的商品；
- 本地匹配优先（不调用 AI），仅未解决商品调用 AI（经 shared.ai_service 闸门）；
- 瞬时失败（429/网络/超时）指数退避，冷却期过后由下次页面进入/手动重试再处理；
- 人工锁定（manualLocked / matchedBy=manual）或 platform=manual 商品不改写；
- 有效 ID 对 + matched=false 的旧数据校准为 existing_valid，不重新匹配；
- 历史未校验缓存（_source=cache 且无 verified/版本）与错误类目重新本地匹配。
"""
from __future__ import annotations

import os
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from ..category import ai_matcher, matcher as category_matcher
from ..category import service as category_service
from ..category import sync as category_sync
from ..category import textnorm as category_textnorm
from . import service as catalog_service
from .models import (
    CatalogCategorySyncJob,
    CatalogCategorySyncJobItem,
    Product,
)

ACTIVE_STATUSES = ("pending", "running")
TERMINAL_STATUSES = ("completed", "interrupted")
MAX_JOBS = 200
MAX_JOB_ITEMS = 200
MAX_AI_CALLS_PER_JOB = 120
MAX_ATTEMPTS = 3
LOCKED_MATCH_BY = {"manual", "manual_selection"}

_LOCK = threading.RLock()
_ACTIVE_IDS: set[str] = set()
AUTO_SPAWN = os.getenv("CATEGORY_SYNC_AUTO_SPAWN", "1") != "0"


def _now() -> datetime:
    return datetime.now()


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def cooldown_seconds() -> float:
    try:
        value = float(os.getenv("CATEGORY_SYNC_COOLDOWN_SECONDS", "300"))
    except (TypeError, ValueError):
        value = 300.0
    return max(10.0, min(value, 3600.0))


def _next_retry_at(attempts: int, now: datetime | None = None) -> str:
    base = cooldown_seconds()
    backoff = base * (2 ** max(0, int(attempts) - 1))
    backoff = min(backoff, 3600.0 * 6)
    return ((now or _now()) + timedelta(seconds=backoff)).isoformat(timespec="seconds")


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _match_dict(product: dict[str, Any]) -> dict[str, Any]:
    match = product.get("categoryMatch")
    return dict(match) if isinstance(match, dict) else {}


def is_manual_locked(product: dict[str, Any]) -> bool:
    match = _match_dict(product)
    if match.get("manualLocked"):
        return True
    if str(match.get("matchedBy") or "").strip().lower() in LOCKED_MATCH_BY:
        return True
    if str(product.get("platform") or "").strip().lower() == "manual":
        return True
    return False


def locked_reason(product: dict[str, Any]) -> str:
    match = _match_dict(product)
    if match.get("manualLocked") or str(match.get("matchedBy") or "").strip().lower() in LOCKED_MATCH_BY:
        return "人工锁定类目，自动同步不覆盖"
    if str(product.get("platform") or "").strip().lower() == "manual":
        return "手动创建商品，不自动匹配类目"
    return ""


def _pair_validation(session, product: dict[str, Any]) -> dict[str, Any] | None:
    desc_id = product.get("descriptionCategoryId")
    type_id = product.get("typeId")
    if desc_id in (None, "") or type_id in (None, ""):
        return None
    return category_service.validate_category_pair(session, desc_id, type_id)


def _pair_is_valid(validation: dict[str, Any] | None) -> bool:
    if not validation:
        return False
    return bool(validation.get("valid") or validation.get("code") == "category_db_empty")


def _label_mismatch(match: dict[str, Any], validation: dict[str, Any] | None) -> bool:
    if not validation or not validation.get("valid"):
        return False
    old_label = str(match.get("label") or "").strip()
    db_label = str(validation.get("label") or "").strip()
    if not old_label or not db_label:
        return False
    return textnorm_compact(old_label) != textnorm_compact(db_label)


def textnorm_compact(value: str) -> str:
    parts = [category_textnorm.compact_segment(seg) for seg in category_textnorm.split_path_raw(value)]
    return "|".join(part for part in parts if part)


def classify_product(
    session,
    product: dict[str, Any],
    *,
    now: datetime | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """判断单个商品是否需要进入类目同步。

    返回 ``{"eligible": bool, "action": str, "status": str, "reason": str}``：
    - action: ``calibrate``（有效 ID 对 + matched=false 校准）/ ``rematch`` / ``none``
    - status: eligible 时的目标状态（pending/locked/ok/cooldown/failed/non_retryable/needs_review）
    """
    now = now or _now()
    match = _match_dict(product)
    if is_manual_locked(product):
        return {"eligible": False, "action": "none", "status": "locked", "reason": locked_reason(product)}

    validation = _pair_validation(session, product)
    ids_present = product.get("descriptionCategoryId") not in (None, "") and product.get("typeId") not in (None, "")
    valid_pair = ids_present and _pair_is_valid(validation)

    if valid_pair:
        matched_flag = match.get("matched")
        source = str(match.get("_source") or "")
        verified = bool(match.get("verified")) is True and match.get("cacheVersion") == category_service.CACHE_VERSION
        trusted_source = source in (
            "general", "type_id_database", "existing_valid",
            "exact_l3_zh", "exact_l3_ru", "exact_l3_ru_norm",
        ) and match.get("matched") is not False
        label_bad = _label_mismatch(match, validation)
        if matched_flag is False or matched_flag is None:
            return {
                "eligible": True,
                "action": "calibrate",
                "status": "pending",
                "reason": "valid_pair_unmarked",
            }
        if verified or trusted_source:
            if label_bad:
                return {
                    "eligible": True,
                    "action": "rematch",
                    "status": "pending",
                    "reason": "label_mismatch",
                }
            return {"eligible": False, "action": "none", "status": "ok", "reason": "trusted_matched"}
        if source == "cache" and not match.get("verified"):
            return {
                "eligible": True,
                "action": "rematch",
                "status": "pending",
                "reason": "legacy_untrusted_cache",
            }
        if source in ("keyword", "partial_l3", "cache"):
            # 旧自动匹配未带审计版本 → 重新校准
            return {
                "eligible": True,
                "action": "rematch",
                "status": "pending",
                "reason": "unverified_match",
            }
        if not match or not match.get("matched"):
            return {
                "eligible": True,
                "action": "calibrate",
                "status": "pending",
                "reason": "valid_pair_unmarked",
            }
        return {"eligible": False, "action": "none", "status": "ok", "reason": "trusted_matched"}

    # 无有效 ID 对（缺失 / 非法 / ID 错配）
    sync_state = str(match.get("syncState") or "")
    error_code = str(match.get("errorCode") or "")
    needs_review = bool(match.get("needsReview")) or sync_state == "needs_review" or error_code == "low_confidence"
    retryable = bool(match.get("retryable"))
    attempts = int(match.get("attempts") or 0 or 0)

    if force:
        if sync_state == "running":
            return {"eligible": False, "action": "none", "status": "syncing", "reason": "already_running"}
        return {"eligible": True, "action": "rematch", "status": "pending", "reason": "manual_force"}

    if sync_state == "running":
        return {"eligible": False, "action": "none", "status": "syncing", "reason": "already_running"}

    if needs_review:
        return {"eligible": False, "action": "none", "status": "needs_review", "reason": "needs_review"}

    if error_code in ("not_configured", "invalid_candidate", "parse_error", "no_candidate") and not retryable:
        return {"eligible": False, "action": "none", "status": "failed", "reason": "non_retryable"}
    if sync_state == "failed" or (error_code and error_code not in ("no_match", "ambiguous", "needs_ai")):
        if not retryable:
            return {"eligible": False, "action": "none", "status": "failed", "reason": "non_retryable"}
        if attempts >= MAX_ATTEMPTS:
            return {"eligible": False, "action": "none", "status": "failed", "reason": "max_attempts"}
        next_retry = _parse_iso(match.get("nextRetryAt")) or _parse_iso(match.get("lastAttemptAt"))
        if next_retry and now < next_retry:
            return {"eligible": False, "action": "none", "status": "cooldown", "reason": "cooldown"}
        return {"eligible": True, "action": "rematch", "status": "pending", "reason": "retry_due"}

    return {"eligible": True, "action": "rematch", "status": "pending", "reason": "missing_or_invalid_category"}


def _recompute_counts(session, job: CatalogCategorySyncJob) -> None:
    rows = session.scalars(
        select(CatalogCategorySyncJobItem).where(CatalogCategorySyncJobItem.job_id == job.id)
    ).all()
    pending = running = matched = needs_review = failed = skipped = locked = 0
    for item in rows:
        status = str(item.status or "pending")
        if status == "pending":
            pending += 1
        elif status == "running":
            running += 1
        elif status == "matched":
            matched += 1
        elif status == "needs_review":
            needs_review += 1
        elif status == "failed":
            failed += 1
        elif status == "skipped":
            skipped += 1
        elif status == "locked":
            locked += 1
    job.total_count = len(rows)
    job.processed_count = len(rows) - pending - running
    job.matched_count = matched
    job.needs_review_count = needs_review
    job.failed_count = failed
    job.skipped_count = skipped
    job.locked_count = locked


def _public_item(item: CatalogCategorySyncJobItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "jobId": item.job_id,
        "position": item.position,
        "productId": item.product_id,
        "status": item.status,
        "layer": item.layer,
        "descriptionCategoryId": item.description_category_id,
        "typeId": item.type_id,
        "confidence": item.confidence,
        "reason": item.reason,
        "model": item.model,
        "promptVersion": item.prompt_version,
        "attempts": item.attempts,
        "lastError": item.last_error,
        "errorCode": item.error_code,
        "retryable": bool(item.retryable),
        "candidates": list(item.candidates or []),
        "startedAt": item.started_at.isoformat(sep=" ", timespec="seconds") if item.started_at else None,
        "finishedAt": item.finished_at.isoformat(sep=" ", timespec="seconds") if item.finished_at else None,
    }


def _public_job(session, job: CatalogCategorySyncJob, *, include_items: bool = False) -> dict[str, Any]:
    total = int(job.total_count or 0)
    processed = int(job.processed_count or 0)
    progress = round(processed * 100.0 / total, 1) if total else 0.0
    data: dict[str, Any] = {
        "id": job.id,
        "status": job.status,
        "trigger": job.trigger,
        "total": total,
        "processed": processed,
        "matched": int(job.matched_count or 0),
        "needsReview": int(job.needs_review_count or 0),
        "failed": int(job.failed_count or 0),
        "skipped": int(job.skipped_count or 0),
        "locked": int(job.locked_count or 0),
        "pending": max(0, total - processed),
        "aiCalls": int(job.ai_calls or 0),
        "progress": progress,
        "createdAt": job.created_at.isoformat(sep=" ", timespec="seconds") if job.created_at else None,
        "startedAt": job.started_at.isoformat(sep=" ", timespec="seconds") if job.started_at else None,
        "finishedAt": job.finished_at.isoformat(sep=" ", timespec="seconds") if job.finished_at else None,
        "updatedAt": job.updated_at.isoformat(sep=" ", timespec="seconds") if job.updated_at else None,
    }
    if include_items:
        items = session.scalars(
            select(CatalogCategorySyncJobItem)
            .where(CatalogCategorySyncJobItem.job_id == job.id)
            .order_by(CatalogCategorySyncJobItem.position)
        ).all()
        data["items"] = [_public_item(item) for item in items]
        data["productIds"] = [item.product_id for item in items]
    return data


def _mark_interrupted_row(session, job: CatalogCategorySyncJob, now: datetime | None = None) -> int:
    now = now or _now()
    job.status = "interrupted"
    job.finished_at = now
    job.updated_at = now
    changed = 0
    for item in session.scalars(
        select(CatalogCategorySyncJobItem).where(CatalogCategorySyncJobItem.job_id == job.id)
    ).all():
        if item.status in ("pending", "running"):
            item.status = "failed"
            item.retryable = True
            item.error_code = item.error_code or "interrupted"
            item.last_error = item.last_error or "服务重启时任务未完成，已中断；下次进入采集箱或手动重试继续"
            item.reason = item.reason or item.last_error
            item.finished_at = now
            changed += 1
    _recompute_counts(session, job)
    return changed


def mark_interrupted(factory) -> int:
    changed_jobs = 0
    now = _now()
    with factory() as db:
        jobs = list(
            db.scalars(
                select(CatalogCategorySyncJob).where(CatalogCategorySyncJob.status.in_(ACTIVE_STATUSES))
            )
        )
        changed_ids: list[str] = []
        for job in jobs:
            _mark_interrupted_row(db, job, now)
            changed_jobs += 1
            changed_ids.append(job.id)
        if changed_jobs:
            db.commit()
        else:
            db.rollback()
    if changed_jobs:
        with _LOCK:
            for job_id in changed_ids:
                _ACTIVE_IDS.discard(job_id)
    return changed_jobs


def _is_active(job_id: str) -> bool:
    with _LOCK:
        return job_id in _ACTIVE_IDS


def _reconcile_stale_job(session, job: CatalogCategorySyncJob) -> bool:
    """清理失去执行者的任务：running 且不在本进程活跃表 → 立即标记中断；
    pending 仅当长时间无人认领（默认 10 分钟，线程启动失败/进程崩溃遗留）才回收，
    避免页面刚 ensure 入队、后台线程尚未 spawn 的窗口被误判为陈旧任务。"""
    if job.status not in ACTIVE_STATUSES or _is_active(job.id):
        return False
    if job.status == "pending":
        created = job.created_at
        if created is not None:
            age = (_now() - created.replace(tzinfo=None)).total_seconds()
            if age < 600:
                return False
    _mark_interrupted_row(session, job)
    session.flush()
    return True


def _prune(session, now: datetime) -> None:
    terminal = list(
        session.scalars(
            select(CatalogCategorySyncJob)
            .where(CatalogCategorySyncJob.status.in_(TERMINAL_STATUSES))
            .order_by(CatalogCategorySyncJob.created_at.asc())
        )
    )
    if len(terminal) < MAX_JOBS:
        return
    excess = len(terminal) - MAX_JOBS + 1
    for job in terminal[:excess]:
        session.delete(job)
    session.flush()


def _active_job(session) -> CatalogCategorySyncJob | None:
    return session.scalar(
        select(CatalogCategorySyncJob)
        .where(CatalogCategorySyncJob.status.in_(ACTIVE_STATUSES))
        .order_by(CatalogCategorySyncJob.created_at.desc())
        .limit(1)
    )


def _enqueue_locked(
    session,
    product_ids: list[str],
    *,
    trigger: str = "collect_page",
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or _now()
    ids = list(dict.fromkeys(str(pid).strip() for pid in product_ids if str(pid or "").strip()))
    if not ids:
        return {"job": None, "created": False, "added": 0, "requeued": 0, "eligible": 0, "locked": 0, "skipped": 0}

    products: list[dict[str, Any]] = []
    for pid in ids:
        product = catalog_service.find_by_id(session, pid)
        if product:
            products.append(product)

    existing_job = _active_job(session)
    if existing_job is not None and _reconcile_stale_job(session, existing_job):
        existing_job = None
        session.flush()
    existing_job = _active_job(session)

    eligible: list[tuple[str, dict[str, Any]]] = []
    locked_count = 0
    skipped_count = 0
    for product in products:
        decision = classify_product(session, product, now=now, force=force)
        if decision["eligible"]:
            eligible.append((product["id"], decision))
        elif decision["status"] == "locked":
            locked_count += 1
        else:
            skipped_count += 1

    if existing_job is None:
        if not eligible:
            return {
                "job": None, "created": False, "added": 0, "requeued": 0,
                "eligible": 0, "locked": locked_count, "skipped": skipped_count,
            }
        _prune(session, now)
        job = CatalogCategorySyncJob(
            id=f"ccs_{uuid.uuid4().hex[:16]}",
            status="pending",
            trigger=str(trigger or "collect_page")[:24],
            options={"force": bool(force)},
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        session.flush()
        for position, (pid, decision) in enumerate(eligible[:MAX_JOB_ITEMS]):
            session.add(
                CatalogCategorySyncJobItem(
                    job_id=job.id,
                    position=position,
                    product_id=pid,
                    status="pending",
                    reason="",
                )
            )
        session.flush()
        _recompute_counts(session, job)
        session.flush()
        return {
            "job": _public_job(session, job),
            "created": True,
            "added": min(len(eligible), MAX_JOB_ITEMS),
            "requeued": 0,
            "eligible": len(eligible),
            "locked": locked_count,
            "skipped": skipped_count,
        }

    # 复用活动任务：已有未完成项跳过；终态项（失败/待确认）按条件重置；新商品追加
    existing_items = list(
        session.scalars(
            select(CatalogCategorySyncJobItem)
            .where(CatalogCategorySyncJobItem.job_id == existing_job.id)
            .order_by(CatalogCategorySyncJobItem.position)
        )
    )
    by_product: dict[str, list[CatalogCategorySyncJobItem]] = {}
    for item in existing_items:
        by_product.setdefault(item.product_id, []).append(item)
    next_position = (max((item.position for item in existing_items), default=-1) + 1)
    added = 0
    requeued = 0
    for pid, decision in eligible:
        prior = by_product.get(pid) or []
        if any(item.status in ("pending", "running") for item in prior):
            continue
        if prior:
            # 活动任务里已有终态记录：重置最近一条以便重试（不改 attempts 以外的审计）
            item = prior[-1]
            item.status = "pending"
            item.reason = ""
            item.last_error = ""
            item.error_code = ""
            item.retryable = False
            item.candidates = []
            item.started_at = None
            item.finished_at = None
            requeued += 1
            continue
        if len(existing_items) + added >= MAX_JOB_ITEMS:
            continue
        session.add(
            CatalogCategorySyncJobItem(
                job_id=existing_job.id,
                position=next_position + added,
                product_id=pid,
                status="pending",
                reason="",
            )
        )
        added += 1
    existing_job.options = {**dict(existing_job.options or {}), "force": bool(force) or bool((existing_job.options or {}).get("force"))}
    existing_job.updated_at = now
    session.flush()
    _recompute_counts(session, existing_job)
    session.flush()
    return {
        "job": _public_job(session, existing_job),
        "created": False,
        "added": added,
        "requeued": requeued,
        "eligible": len(eligible),
        "locked": locked_count,
        "skipped": skipped_count,
    }


def enqueue_products_in_session(
    session,
    product_ids: list[str],
    *,
    trigger: str = "import",
    force: bool = False,
) -> dict[str, Any]:
    """在当前事务内幂等入队（导入/选择资产批量转换调用；不主动开线程）。"""
    with _LOCK:
        return _enqueue_locked(session, product_ids, trigger=trigger, force=force)


def ensure_job(
    *,
    trigger: str = "collect_page",
    product_ids: list[str] | None = None,
    force: bool = False,
    spawn: bool = True,
) -> dict[str, Any]:
    """页面进入/手动触发入口：只为需要同步的商品创建或复用活动任务。"""
    from ...core import database as core_database

    with _LOCK:
        with core_database.session_scope() as session:
            if product_ids:
                ids = list(product_ids)
            else:
                ids = list(session.scalars(select(Product.id)).all())
            result = _enqueue_locked(
                session, ids, trigger=trigger, force=force, now=_now()
            )
            job_id = (result.get("job") or {}).get("id")
            started = bool(job_id) and (result.get("created") or result.get("added") or result.get("requeued"))
    if spawn and AUTO_SPAWN and started and job_id:
        spawn_job_thread(job_id)
    overview = status_overview()
    result["jobId"] = job_id
    result["started"] = started
    result["status"] = overview
    return result


def get_job(job_id: str, *, include_items: bool = True) -> dict[str, Any] | None:
    from ...core import database as core_database

    key = str(job_id or "").strip()
    if not key:
        return None
    with core_database.session_scope() as session:
        job = session.get(CatalogCategorySyncJob, key)
        if not job:
            return None
        _reconcile_stale_job(session, job)
        return _public_job(session, job, include_items=include_items)


def list_jobs(limit: int = 20, *, active_only: bool = False) -> list[dict[str, Any]]:
    from ...core import database as core_database

    limit = max(1, min(int(limit or 20), 100))
    with core_database.session_scope() as session:
        stmt = select(CatalogCategorySyncJob).order_by(CatalogCategorySyncJob.created_at.desc()).limit(limit)
        if active_only:
            stmt = select(CatalogCategorySyncJob).where(
                CatalogCategorySyncJob.status.in_(ACTIVE_STATUSES)
            ).order_by(CatalogCategorySyncJob.created_at.desc()).limit(limit)
        jobs = list(session.scalars(stmt))
        for job in jobs:
            _reconcile_stale_job(session, job)
        return [_public_job(session, job) for job in jobs]


def status_overview() -> dict[str, Any]:
    """采集箱类目同步总览（页面轻量进度/状态展示用）。"""
    from ...core import database as core_database

    now = _now()
    with core_database.session_scope() as session:
        active = _active_job(session)
        if active is not None and _reconcile_stale_job(session, active):
            active = _active_job(session)
        job_payload = _public_job(session, active) if active else None
        products = [catalog_service._product_to_dict(row) for row in session.scalars(select(Product)).all()]
        counts = {
            "total": len(products),
            "needsSync": 0,
            "matched": 0,
            "needsReview": 0,
            "failed": 0,
            "manual": 0,
            "pending": 0,
            "syncing": 0,
        }
        active_item_states: set[str] = set()
        if active is not None:
            active_item_states = {
                item.product_id
                for item in session.scalars(
                    select(CatalogCategorySyncJobItem).where(
                        CatalogCategorySyncJobItem.job_id == active.id,
                        CatalogCategorySyncJobItem.status.in_(("pending", "running")),
                    )
                ).all()
            }
        for product in products:
            pid = str(product.get("id") or "")
            if is_manual_locked(product):
                counts["manual"] += 1
                continue
            decision = classify_product(session, product, now=now, force=False)
            if decision["eligible"]:
                counts["needsSync"] += 1
                counts["pending"] += 1
            elif decision["status"] == "ok":
                counts["matched"] += 1
            elif decision["status"] == "needs_review":
                counts["needsReview"] += 1
            elif decision["status"] == "failed":
                display_state = _product_display_state(session, product)
                if display_state == "needs_review":
                    counts["needsReview"] += 1
                else:
                    counts["failed"] += 1
            elif decision["status"] == "cooldown":
                counts["failed"] += 1
            elif decision["status"] == "syncing" or pid in active_item_states:
                counts["syncing"] += 1
        overview = {
            "activeJob": job_payload,
            "job": job_payload,
            "syncing": bool(active is not None),
            "needsSync": counts["needsSync"],
            "counts": counts,
            "updatedAt": _now_iso(),
        }
        if active is not None:
            overview["jobId"] = active.id
            overview["progress"] = job_payload.get("progress", 0.0) if job_payload else 0.0
            overview["processed"] = job_payload.get("processed", 0) if job_payload else 0
            overview["total"] = job_payload.get("total", 0) if job_payload else 0
        return overview


def _product_display_state(session, product: dict[str, Any]) -> str:
    try:
        return catalog_service.category_display_fields(session, product)["categoryDisplayState"]
    except Exception:  # noqa: BLE001
        return "pending"


def _write_product(
    session,
    product_id: str,
    updates: dict[str, Any],
    *,
    item: CatalogCategorySyncJobItem,
    layer: str,
    desc_id: int | None,
    type_id: int | None,
    confidence: str,
    reason: str,
    model: str = "",
    prompt_version: str = "",
    status_value: str = "matched",
    error_code: str = "",
    retryable: bool = False,
    candidates: list[Any] | None = None,
) -> None:
    catalog_service.update_product(session, product_id, updates, restrict=False)
    item.status = status_value
    item.layer = layer
    item.description_category_id = desc_id
    item.type_id = type_id
    item.confidence = confidence or ""
    item.reason = reason or ""
    item.model = model or ""
    item.prompt_version = prompt_version or ""
    item.error_code = error_code or ""
    item.retryable = bool(retryable)
    item.candidates = list(candidates or [])
    if status_value != "matched":
        item.last_error = reason or ""
    item.finished_at = _now()


def _process_item(job_id: str, item_db_id: int, tree: list[dict[str, Any]] | None) -> None:
    from ...core import database as core_database

    now = _now()
    with core_database.session_scope() as session:
        item = session.get(CatalogCategorySyncJobItem, item_db_id)
        job = session.get(CatalogCategorySyncJob, job_id)
        if not item or not job or item.status != "pending":
            return
        product_id = item.product_id
        item.status = "running"
        item.started_at = now
        item.attempts = int(item.attempts or 0)
        job.updated_at = now
        job_force = bool((job.options or {}).get("force"))

    try:
        with core_database.session_scope() as session:
            item = session.get(CatalogCategorySyncJobItem, item_db_id)
            job = session.get(CatalogCategorySyncJob, job_id)
            if not item or not job or item.status != "running":
                return
            product = catalog_service.find_by_id(session, product_id)
            if not product:
                _write_product(
                    session, product_id, {}, item=item, layer="", desc_id=None, type_id=None,
                    confidence="", reason="采集箱商品不存在或已删除", status_value="failed",
                    error_code="not_found", retryable=False,
                )
                return
            existing_match = _match_dict(product)
            if is_manual_locked(product):
                _write_product(
                    session, product_id, {}, item=item, layer=existing_match.get("layer") or "manual",
                    desc_id=product.get("descriptionCategoryId"), type_id=product.get("typeId"),
                    confidence=str(existing_match.get("confidence") or "high"),
                    reason=locked_reason(product), status_value="locked",
                )
                return

            validation = _pair_validation(session, product)
            valid_pair = _pair_is_valid(validation)
            if valid_pair:
                matched_flag = existing_match.get("matched")
                source = str(existing_match.get("_source") or "")
                verified = bool(existing_match.get("verified")) is True and existing_match.get("cacheVersion") == category_service.CACHE_VERSION
                trusted_source = source in (
                    "general", "type_id_database", "existing_valid",
                    "exact_l3_zh", "exact_l3_ru", "exact_l3_ru_norm",
                ) and matched_flag is not False
                label_bad = _label_mismatch(existing_match, validation)
                if matched_flag is False or matched_flag is None:
                    # 有效 ID 对 + matched=false：直接校准，不重新匹配
                    audit = {
                        **existing_match,
                        "matched": True,
                        "confidence": "high",
                        "label": validation.get("label") or existing_match.get("label") or "",
                        "sourceCategory": existing_match.get("sourceCategory")
                        or product.get("categorySourceRaw") or product.get("categoryPath") or "",
                        "description_category_id": product.get("descriptionCategoryId"),
                        "type_id": product.get("typeId"),
                        "_source": "existing_valid",
                        "layer": "existing_valid",
                        "matchedBy": "existing_valid",
                        "verified": True,
                        "cacheVersion": category_service.CACHE_VERSION,
                        "matchedAt": _now_iso(),
                        "manualLocked": False,
                        "needsReview": False,
                        "syncState": "matched",
                        "errorCode": "",
                        "retryable": False,
                        "reason": "现有有效类目 ID 对已通过本地类目库校验，校准为已匹配",
                    }
                    _write_product(
                        session, product_id, {"categoryMatch": audit}, item=item, layer="existing_valid",
                        desc_id=product.get("descriptionCategoryId"), type_id=product.get("typeId"),
                        confidence="high", reason=audit["reason"], status_value="matched",
                    )
                    return
                if (verified or trusted_source) and not label_bad and not job_force:
                    _write_product(
                        session, product_id, {}, item=item, layer=str(existing_match.get("layer") or source or "local"),
                        desc_id=product.get("descriptionCategoryId"), type_id=product.get("typeId"),
                        confidence=str(existing_match.get("confidence") or "high"),
                        reason="类目已可信匹配，无需处理", status_value="skipped",
                    )
                    return
                if (verified or trusted_source) and not label_bad and job_force:
                    # 手动批量重匹配只应针对失败/待确认；可信匹配仍不覆盖
                    _write_product(
                        session, product_id, {}, item=item, layer=str(existing_match.get("layer") or source or "local"),
                        desc_id=product.get("descriptionCategoryId"), type_id=product.get("typeId"),
                        confidence=str(existing_match.get("confidence") or "high"),
                        reason="类目已可信匹配，自动同步不覆盖", status_value="skipped",
                    )
                    return

            # 重新匹配：本地层优先。旧未校验缓存/无效 ID 先清空，避免错误类目残留。
            raw_source = str(
                product.get("categorySourceRaw")
                or product.get("categoryPathRaw")
                or existing_match.get("sourceCategory")
                or product.get("categoryPath")
                or product.get("category")
                or ""
            )
            matching_source = str(product.get("categoryPath") or product.get("category") or raw_source)
            trusted = str(product.get("categoryTrusted") or "")
            platform = str(product.get("platform") or "ozon")
            title = str(product.get("title") or "")
            description = str(product.get("description") or "")
            images = [str(url) for url in (product.get("images") or []) if str(url or "").strip()][:4]
            clear_ids = not valid_pair or not (
                bool(existing_match.get("verified")) is True
                or str(existing_match.get("_source") or "") in (
                    "general", "type_id_database", "existing_valid",
                    "exact_l3_zh", "exact_l3_ru", "exact_l3_ru_norm",
                )
            )
            if clear_ids:
                catalog_service.update_product(
                    session, product_id,
                    {"descriptionCategoryId": None, "typeId": None}, restrict=False,
                )

            local_result = category_matcher.match_category(
                session,
                matching_source,
                platform,
                title=title,
                description=description,
                tree=tree,
                use_ai=False,
                images=images,
                trusted_category=trusted,
                brand=str(product.get("brand") or ""),
            )
            local_validation = (
                category_service.validate_category_pair(
                    session, local_result.get("description_category_id"), local_result.get("type_id")
                )
                if local_result.get("matched") else None
            )
            local_accepted = bool(
                local_result.get("matched")
                and category_matcher.is_accepted_match(local_result, platform)
                and _pair_is_valid(local_validation)
            )
            if local_accepted:
                audit = catalog_service._build_match_audit(
                    local_result,
                    source_category=raw_source,
                    cleaned_source=matching_source,
                    accepted=True,
                    validation=local_validation,
                )
                audit["layer"] = "local"
                audit["matchedBy"] = str(local_result.get("_source") or "local")
                audit["_source"] = str(local_result.get("_source") or "local")
                catalog_service.update_product(
                    session, product_id,
                    {
                        "descriptionCategoryId": local_result["description_category_id"],
                        "typeId": local_result["type_id"],
                        "categoryMatch": audit,
                    },
                    restrict=False,
                )
                category_matcher.cache_accepted_result(session, matching_source, platform, local_result)
                _write_product(
                    session, product_id, {}, item=item, layer="local",
                    desc_id=local_result["description_category_id"], type_id=local_result["type_id"],
                    confidence=str(local_result.get("confidence") or "high"),
                    reason=str(local_result.get("reason") or "本地类目匹配成功"),
                    status_value="matched",
                )
                return

            # 本地未解决 → AI 兜底（受任务 AI 调用预算控制）
            if int(job.ai_calls or 0) >= MAX_AI_CALLS_PER_JOB:
                audit = catalog_service._build_match_audit(
                    {**local_result, "error_code": "ai_budget_exceeded", "retryable": True},
                    source_category=raw_source,
                    cleaned_source=matching_source,
                    accepted=False,
                )
                audit["nextRetryAt"] = _next_retry_at(int(existing_match.get("attempts") or 0) + 1)
                catalog_service.update_product(
                    session, product_id,
                    {"descriptionCategoryId": None, "typeId": None, "categoryMatch": audit},
                    restrict=False,
                )
                _write_product(
                    session, product_id, {}, item=item, layer="local", desc_id=None, type_id=None,
                    confidence=str(local_result.get("confidence") or "low"),
                    reason="AI 调用预算已用尽，稍后重试", status_value="failed",
                    error_code="ai_budget_exceeded", retryable=True,
                )
                return

            ai_result = ai_matcher.ai_match_category(
                session,
                source_category=matching_source,
                title=title,
                description=description,
                tree=tree,
                images=images,
                platform=platform,
            )
            job.ai_calls = int(job.ai_calls or 0) + (2 if str(ai_result.get("layer") or "") == "ai_vision" else 1)
            ai_validation = (
                category_service.validate_category_pair(
                    session, ai_result.get("description_category_id"), ai_result.get("type_id")
                )
                if ai_result.get("matched") else None
            )
            ai_accepted = bool(
                ai_result.get("matched")
                and str(ai_result.get("confidence") or "").lower() == "high"
                and _pair_is_valid(ai_validation)
            )
            attempts = int(existing_match.get("attempts") or 0) + 1
            if ai_accepted:
                audit = catalog_service._build_match_audit(
                    {**ai_result, "layer": ai_result.get("layer") or "ai_text", "_source": ai_result.get("_source") or "ai_text"},
                    source_category=raw_source,
                    cleaned_source=matching_source,
                    accepted=True,
                    validation=ai_validation,
                )
                audit["layer"] = str(ai_result.get("layer") or "ai_text")
                audit["matchedBy"] = audit["layer"]
                audit["attempts"] = attempts
                catalog_service.update_product(
                    session, product_id,
                    {
                        "descriptionCategoryId": ai_result["description_category_id"],
                        "typeId": ai_result["type_id"],
                        "categoryMatch": audit,
                    },
                    restrict=False,
                )
                _write_product(
                    session, product_id, {}, item=item, layer=audit["layer"],
                    desc_id=ai_result["description_category_id"], type_id=ai_result["type_id"],
                    confidence="high", reason=str(ai_result.get("reason") or "AI 高置信匹配"),
                    model=str(ai_result.get("model") or ""),
                    prompt_version=str(ai_result.get("prompt_version") or ""),
                    status_value="matched",
                )
                return

            error_code = str(ai_result.get("error_code") or "")
            candidates = list(ai_result.get("candidates") or [])
            ai_layer = str(ai_result.get("layer") or "")
            has_valid_candidate = any(
                isinstance(c, dict) and c.get("description_category_id") and c.get("type_id")
                for c in candidates
            )
            if not error_code:
                error_code = "low_confidence" if has_valid_candidate else "no_candidate"
            needs_review = bool(ai_result.get("needs_review")) or (
                error_code == "low_confidence" and has_valid_candidate
            )
            transient_retryable = bool(ai_result.get("retryable")) and error_code in (
                "rate_limited", "network", "timeout", "ai_budget_exceeded", "ai_error", "internal_error"
            )
            effective_retryable = bool(transient_retryable and attempts < MAX_ATTEMPTS)
            audit = {
                **existing_match,
                "matched": False,
                "confidence": str(ai_result.get("confidence") or "low"),
                "label": "",
                "sourceCategory": existing_match.get("sourceCategory") or raw_source,
                "sourceCategoryCleaned": matching_source,
                "description_category_id": None,
                "type_id": None,
                "candidates": candidates,
                "reason": str(ai_result.get("reason") or "类目同步未完成"),
                "_source": str(ai_result.get("_source") or ai_layer or "ai"),
                "layer": ai_layer,
                "matchedBy": ai_layer,
                "model": str(ai_result.get("model") or ""),
                "promptVersion": str(ai_result.get("prompt_version") or ""),
                "matchedAt": _now_iso(),
                "lastAttemptAt": _now_iso(),
                "attempts": attempts,
                "verified": False,
                "manualLocked": False,
                "needsReview": needs_review,
                "syncState": "needs_review" if needs_review else "failed",
                "errorCode": error_code,
                "retryable": effective_retryable,
                "nextRetryAt": _next_retry_at(attempts) if effective_retryable else "",
            }
            catalog_service.update_product(
                session, product_id,
                {"descriptionCategoryId": None, "typeId": None, "categoryMatch": audit},
                restrict=False,
            )
            _write_product(
                session, product_id, {}, item=item,
                layer=ai_layer or "ai_text",
                desc_id=None, type_id=None,
                confidence=str(ai_result.get("confidence") or "low"),
                reason=str(ai_result.get("reason") or "类目同步未完成"),
                model=str(ai_result.get("model") or ""),
                prompt_version=str(ai_result.get("prompt_version") or ""),
                status_value="needs_review" if needs_review else "failed",
                error_code=error_code,
                retryable=effective_retryable,
                candidates=candidates,
            )
            item.attempts = attempts
    except Exception as exc:  # noqa: BLE001 - 单商品异常不拖垮整批
        try:
            from ...core import database as core_database
            with core_database.session_scope() as session:
                item = session.get(CatalogCategorySyncJobItem, item_db_id)
                if item:
                    attempts = int(item.attempts or 0) + 1
                    item.status = "failed"
                    item.attempts = attempts
                    item.error_code = "internal_error"
                    item.retryable = attempts < MAX_ATTEMPTS
                    item.reason = f"类目同步异常：{type(exc).__name__}: {str(exc)[:160]}"
                    item.last_error = item.reason
                    item.finished_at = _now()
                    product = catalog_service.find_by_id(session, item.product_id)
                    if product and not is_manual_locked(product):
                        match = _match_dict(product)
                        match.update(
                            {
                                "matched": False,
                                "lastAttemptAt": _now_iso(),
                                "attempts": attempts,
                                "syncState": "failed",
                                "errorCode": "internal_error",
                                "retryable": attempts < MAX_ATTEMPTS,
                                "nextRetryAt": _next_retry_at(attempts) if attempts < MAX_ATTEMPTS else "",
                                "reason": item.reason,
                            }
                        )
                        catalog_service.update_product(
                            session, item.product_id, {"categoryMatch": match}, restrict=False
                        )
        except Exception:  # noqa: BLE001
            pass


def run_job(job_id: str) -> None:
    """执行一个持久化类目同步 job（后台线程入口；测试可同步调用或替换 spawn）。"""
    from ...core import database as core_database

    key = str(job_id or "")
    with _LOCK:
        _ACTIVE_IDS.add(key)
    try:
        with core_database.session_scope() as session:
            job = session.get(CatalogCategorySyncJob, key)
            if not job or job.status != "pending":
                return
            now = _now()
            job.status = "running"
            job.started_at = job.started_at or now
            job.finished_at = None
            job.updated_at = now

        tree: list[dict[str, Any]] | None = None
        try:
            with core_database.session_scope() as session:
                tree = category_sync.get_category_tree_bilingual(session, use_cache=True)
        except Exception as exc:  # noqa: BLE001 - 树加载失败时 AI/关键词层会如实返回原因
            print(f"[类目同步] 加载类目树失败: {exc}")
            tree = None

        while True:
            with core_database.session_scope() as session:
                pending_ids = list(
                    session.scalars(
                        select(CatalogCategorySyncJobItem.id)
                        .where(
                            CatalogCategorySyncJobItem.job_id == key,
                            CatalogCategorySyncJobItem.status == "pending",
                        )
                        .order_by(CatalogCategorySyncJobItem.position)
                    )
                )
            if not pending_ids:
                break
            for item_db_id in pending_ids:
                _process_item(key, item_db_id, tree)
                with core_database.session_scope() as session:
                    job = session.get(CatalogCategorySyncJob, key)
                    if job:
                        _recompute_counts(session, job)
                        job.updated_at = _now()

        with core_database.session_scope() as session:
            job = session.get(CatalogCategorySyncJob, key)
            if job and job.status == "running":
                now = _now()
                job.status = "completed"
                job.finished_at = now
                job.updated_at = now
                _recompute_counts(session, job)
    finally:
        with _LOCK:
            _ACTIVE_IDS.discard(key)


def spawn_job_thread(job_id: str) -> threading.Thread:
    key = str(job_id or "")
    with _LOCK:
        _ACTIVE_IDS.add(key)

    def _entry() -> None:
        try:
            run_job(key)
        finally:
            with _LOCK:
                _ACTIVE_IDS.discard(key)

    thread = threading.Thread(target=_entry, name=f"catalog-category-sync-{key}", daemon=True)
    thread.start()
    return thread


def spawn_active_pending() -> int:
    """导入/保存事务提交后调用：把 pending 活动任务交给后台线程执行。"""
    if not AUTO_SPAWN:
        return 0
    from ...core import database as core_database

    spawned = 0
    try:
        with core_database.session_scope() as session:
            jobs = list(
                session.scalars(
                    select(CatalogCategorySyncJob).where(
                        CatalogCategorySyncJob.status == "pending"
                    )
                )
            )
            for job in jobs:
                if not _is_active(job.id):
                    spawn_job_thread(job.id)
                    spawned += 1
    except Exception as exc:  # noqa: BLE001
        print(f"[类目同步] 启动后台任务失败: {exc}")
    return spawned


def retry_scope(
    *,
    scope: str = "failed",
    product_ids: list[str] | None = None,
    trigger: str = "manual",
) -> dict[str, Any]:
    """手动重新匹配入口：单个/失败/待确认/未匹配商品（人工锁定仍跳过）。"""
    scope = str(scope or "failed").strip().lower()
    ids: list[str] = list(product_ids or [])
    if not ids:
        from ...core import database as core_database

        with core_database.session_scope() as session:
            products = [catalog_service._product_to_dict(row) for row in session.scalars(select(Product)).all()]
            for product in products:
                if is_manual_locked(product):
                    continue
                decision = classify_product(session, product, force=False)
                state = _product_display_state(session, product)
                if scope in ("all", "pending"):
                    if decision["eligible"] or state in ("pending", "failed", "needs_review", "syncing"):
                        ids.append(product["id"])
                elif scope == "needs_review":
                    if state == "needs_review" or str(decision.get("status")) == "needs_review":
                        ids.append(product["id"])
                else:  # failed（默认）
                    if state == "failed" or decision.get("status") in ("failed", "cooldown", "needs_review"):
                        ids.append(product["id"])
    return ensure_job(
        trigger=trigger, product_ids=ids, force=True, spawn=True
    )


def reset_registry_for_tests() -> None:
    with _LOCK:
        _ACTIVE_IDS.clear()
