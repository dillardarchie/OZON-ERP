"""DB 持久化的店铺指标刷新任务。

店铺指标刷新会串行访问 Ozon 角色、额度、仓库、财务多个只读接口，总耗时可能
超过浏览器默认 30s。HTTP 请求只负责创建/查询任务，worker 逐店执行并提交缓存；
任务状态写入 ``store_metrics_refresh_jobs``，进程重启后把遗留活动任务标记为
``interrupted``，不自动重发外部请求。
"""
from __future__ import annotations

import copy
import threading
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from . import service
from .models import Store, StoreMetricsRefreshJob

ACTIVE_STATUSES = ("queued", "running")
TERMINAL_STATUSES = ("succeeded", "partial", "failed", "interrupted")
_create_lock = threading.Lock()


class MetricsJobError(ValueError):
    """指标刷新任务入参无效。"""


def _now() -> datetime:
    return datetime.now()


def _fmt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""


def balance_error_from_metrics(metrics_error: str | None) -> str:
    """从组合 metricsError 文本中提取 balance 段。"""
    if not metrics_error:
        return ""
    for part in str(metrics_error).split(";"):
        segment = part.strip()
        if segment.startswith("balance:"):
            return segment[len("balance:"):].strip()
    return ""


def _summarize_metrics(data: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    metrics_error = str(data.get("metricsError") or "")
    balance_error = balance_error_from_metrics(metrics_error)
    return {
        **base,
        "ok": not bool(metrics_error),
        "error": metrics_error,
        "balanceOk": not bool(balance_error),
        "balanceError": balance_error,
        "balanceCurrency": data.get("balanceCurrency"),
        "balanceCnyAmount": data.get("balanceCnyAmount"),
        "balanceRateSource": data.get("balanceRateSource"),
    }


def _percent(job: StoreMetricsRefreshJob) -> int:
    if job.status == "succeeded":
        return 100
    total = int(job.total or 0)
    processed = int(job.processed or 0)
    if total <= 0:
        return 0
    return max(0, min(100, int(processed * 100 / total)))


def job_dict(job: StoreMetricsRefreshJob) -> dict[str, Any]:
    return {
        "jobId": job.id,
        "scope": job.scope,
        "storePk": job.store_id,
        "status": job.status,
        "total": int(job.total or 0),
        "processed": int(job.processed or 0),
        "succeeded": int(job.succeeded or 0),
        "failed": int(job.failed or 0),
        "percent": _percent(job),
        "error": job.error or "",
        "result": job.result_json or {},
        "createdAt": _fmt(job.created_at),
        "startedAt": _fmt(job.started_at),
        "finishedAt": _fmt(job.finished_at),
        "updatedAt": _fmt(job.updated_at),
        "heartbeatAt": _fmt(job.updated_at),
    }


def get_job(session: Session, job_id: str) -> StoreMetricsRefreshJob | None:
    return session.get(StoreMetricsRefreshJob, str(job_id))


def active_jobs(session: Session) -> list[StoreMetricsRefreshJob]:
    return list(
        session.scalars(
            select(StoreMetricsRefreshJob)
            .where(StoreMetricsRefreshJob.status.in_(ACTIVE_STATUSES))
            .order_by(StoreMetricsRefreshJob.created_at.asc(), StoreMetricsRefreshJob.id.asc())
        )
    )


def latest_job(
    session: Session,
    *,
    scope: str | None = None,
    store_pk: int | None = None,
) -> StoreMetricsRefreshJob | None:
    stmt = select(StoreMetricsRefreshJob)
    if scope:
        stmt = stmt.where(StoreMetricsRefreshJob.scope == scope)
    if store_pk is not None:
        stmt = stmt.where(StoreMetricsRefreshJob.store_id == store_pk)
    return session.scalar(
        stmt.order_by(StoreMetricsRefreshJob.created_at.desc(), StoreMetricsRefreshJob.id.desc()).limit(1)
    )


def _job_targets(job: StoreMetricsRefreshJob) -> list[dict[str, Any]]:
    raw = job.result_json if isinstance(job.result_json, dict) else {}
    targets = raw.get("targets") if isinstance(raw, dict) else None
    if not isinstance(targets, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in targets:
        if not isinstance(item, dict):
            continue
        try:
            store_pk = int(item.get("storePk"))
        except (TypeError, ValueError):
            continue
        cleaned.append({
            "storePk": store_pk,
            "storeId": str(item.get("storeId") or ""),
            "alias": str(item.get("alias") or ""),
        })
    return cleaned


def _failure_summary(results: list[dict[str, Any]]) -> str:
    failed = [
        f"{item.get('alias') or item.get('storeId') or '店铺'}："
        f"{item.get('balanceError') or item.get('error') or '未知原因'}"
        for item in results
        if not item.get("ok")
    ]
    if not failed:
        return ""
    return "；".join(failed)[:1200]


def _run_job(
    job_id: str,
    factory: sessionmaker,
    scope: str,
    store_id: int | None = None,
) -> None:
    with factory() as session:
        job = session.get(StoreMetricsRefreshJob, job_id)
        if not job:
            return
        job.status = "running"
        job.started_at = _now()
        job.updated_at = job.started_at
        session.commit()

        result = copy.deepcopy(job.result_json) if isinstance(job.result_json, dict) else {}
        targets = _job_targets(job)
        if not targets and job.store_id is not None:
            targets = [{"storePk": int(job.store_id), "storeId": str(job.store_id), "alias": ""}]
        results = result.get("results") if isinstance(result.get("results"), list) else []
        result = {
            "targets": targets,
            "results": results,
        }
        job.result_json = copy.deepcopy(result)
        job.total = len(targets)
        job.updated_at = _now()
        session.commit()

        try:
            for target in targets:
                store_pk = int(target["storePk"])
                base = {
                    "storePk": store_pk,
                    "storeId": str(target.get("storeId") or ""),
                    "alias": str(target.get("alias") or ""),
                }
                store = session.get(Store, store_pk)
                if store is None:
                    outcome = {
                        **base,
                        "ok": False,
                        "error": "店铺不存在或已删除",
                        "balanceOk": False,
                        "balanceError": "店铺不存在或已删除",
                    }
                else:
                    base["storeId"] = str(store.store_id or base["storeId"])
                    base["alias"] = str(store.alias or base["alias"] or store.store_id or "")
                    try:
                        data = service.fetch_store_metrics(session, store_pk)
                        outcome = _summarize_metrics(data, base)
                    except Exception as exc:  # noqa: BLE001 - 单店失败隔离
                        session.rollback()
                        job = session.get(StoreMetricsRefreshJob, job_id)
                        if not job:
                            return
                        result = copy.deepcopy(job.result_json) if isinstance(job.result_json, dict) else {}
                        results = result.get("results") if isinstance(result.get("results"), list) else []
                        message = str(exc)[:200] or "刷新失败"
                        outcome = {
                            **base,
                            "ok": False,
                            "error": message,
                            "balanceOk": False,
                            "balanceError": message,
                        }
                results.append(outcome)
                job.processed = int(job.processed or 0) + 1
                if outcome["ok"]:
                    job.succeeded = int(job.succeeded or 0) + 1
                else:
                    job.failed = int(job.failed or 0) + 1
                result["results"] = results
                job.result_json = copy.deepcopy(result)
                job.updated_at = _now()
                session.commit()
        except Exception as exc:  # noqa: BLE001 - worker 异常必须落终态
            try:
                session.rollback()
            except Exception:  # noqa: BLE001
                pass
            try:
                job = session.get(StoreMetricsRefreshJob, job_id)
                if not job:
                    return
                job.status = "failed"
                job.error = f"任务执行异常：{str(exc)[:500]}"
                job.finished_at = _now()
                job.updated_at = job.finished_at
                session.commit()
            except Exception:  # noqa: BLE001
                return
            return

        failed_items = [item for item in results if not item.get("ok")]
        if not failed_items:
            job.status = "succeeded"
        elif int(job.succeeded or 0) > 0:
            job.status = "partial"
        else:
            job.status = "failed"
        job.error = _failure_summary(results)
        job.result_json = copy.deepcopy(result)
        job.finished_at = _now()
        job.updated_at = job.finished_at
        session.commit()


def _start_worker(
    job_id: str,
    factory: sessionmaker,
    scope: str,
    store_id: int | None,
) -> None:
    thread = threading.Thread(
        target=_run_job,
        args=(job_id, factory, scope, store_id),
        daemon=True,
        name=f"store-metrics-{job_id[:8]}",
    )
    thread.start()


def create_job(
    session: Session,
    store_id_ref: Any = None,
    *,
    factory: sessionmaker | None = None,
) -> tuple[StoreMetricsRefreshJob, bool]:
    """创建单店或全店指标刷新任务；同范围已有活动任务时幂等返回现有任务。"""
    target: Store | None = None
    if store_id_ref not in (None, ""):
        target = service.resolve_store(session, store_id_ref)
        if target is None:
            raise LookupError(f"店铺不存在：{store_id_ref}")
        scope = "store"
        stores = [target]
    else:
        scope = "all"
        stores = service.find_all(session)
    targets = [
        {
            "storePk": int(store.id),
            "storeId": str(store.store_id or ""),
            "alias": str(store.alias or store.store_id or ""),
        }
        for store in stores
    ]

    with _create_lock:
        stmt = select(StoreMetricsRefreshJob).where(
            StoreMetricsRefreshJob.scope == scope,
            StoreMetricsRefreshJob.status.in_(ACTIVE_STATUSES),
        )
        if target is None:
            stmt = stmt.where(StoreMetricsRefreshJob.store_id.is_(None))
        else:
            stmt = stmt.where(StoreMetricsRefreshJob.store_id == target.id)
        existing = session.scalar(stmt.order_by(StoreMetricsRefreshJob.created_at.desc()).limit(1))
        if existing:
            return existing, True

        now = _now()
        job = StoreMetricsRefreshJob(
            id=uuid.uuid4().hex,
            scope=scope,
            store_id=target.id if target else None,
            status="queued",
            total=len(targets),
            processed=0,
            succeeded=0,
            failed=0,
            error="",
            result_json={"targets": targets, "results": []},
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        session.commit()
        session.refresh(job)
        session.commit()
        actual_factory = factory or sessionmaker(bind=session.get_bind(), expire_on_commit=False)
        try:
            _start_worker(job.id, actual_factory, scope, target.id if target else None)
        except Exception as exc:  # noqa: BLE001 - 线程启动失败必须落 failed
            job.status = "failed"
            job.error = f"后台任务线程启动失败：{str(exc)[:500]}"
            job.finished_at = _now()
            job.updated_at = job.finished_at
            session.commit()
            return job, False
        session.refresh(job)
        return job, False


def mark_interrupted(factory: sessionmaker) -> int:
    """把上一进程遗留的 queued/running 任务标记为 interrupted，不自动重发。"""
    changed = 0
    with factory() as session:
        jobs = list(
            session.scalars(
                select(StoreMetricsRefreshJob).where(
                    StoreMetricsRefreshJob.status.in_(ACTIVE_STATUSES)
                )
            )
        )
        now = _now()
        for job in jobs:
            job.status = "interrupted"
            job.error = "服务重启时任务未完成，请重新刷新"
            job.finished_at = now
            job.updated_at = now
            changed += 1
        session.commit()
    return changed
