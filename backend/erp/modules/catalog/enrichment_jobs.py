"""采集箱 AI 丰富信息 / 评分缺口优化后台任务（数据库持久化）。

持久化与恢复语义
----------------
* 任务与逐商品状态/审核草稿落在 ``catalog_enrichment_jobs`` /
  ``catalog_enrichment_job_items``（迁移 ``0044_catalog_enrichment_jobs``），
  ``persistence="db"``；不再依赖进程内存字典。
* 进程重启或首次访问时把未完成的 ``pending/running`` 任务与项如实标记为
  ``interrupted``，不声称仍在运行；可通过 ``POST .../retry`` 重试。
* 仅保存待审核草稿；真正写回仍必须经 ``POST /api/catalog/enrichment/apply``
  白名单/校验落库到 ``products`` 并写 ``extra.enrichmentAudit``，不自动发布、
  不写线上商品。
* 单商品建议 JSON（含富内容 V03 文档）受 ``MAX_ITEM_SUGGESTIONS_BYTES`` 约束，
  超限时省略最大项并记录 note，避免无界载荷进入任务表；生成阶段的
  ``MAX_RICH_SUGGESTION_BYTES`` 仍优先拦截超大富内容。
* 终态任务（completed/interrupted）按 ``JOB_TTL_SECONDS`` 过期、按
  ``MAX_JOBS`` 上限在创建新任务时清理。
"""
from __future__ import annotations

import json
import threading
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select

from ...core import database as core_database
from . import content_score
from . import enrichment_service
from . import enrichment_templates
from . import service as catalog_service
from .models import CatalogEnrichmentJob, CatalogEnrichmentJobItem

MAX_JOBS = 50
MAX_JOB_ITEMS = 200
JOB_TTL_SECONDS = 2 * 60 * 60
MAX_ITEM_SUGGESTIONS_BYTES = 512_000

# 全局任务悬浮框：任务来源标识（本版仅采集箱；后续来源可复用同一摘要形状）
JOB_SOURCE = "catalog_enrichment"
LIST_DEFAULT_LIMIT = 20
LIST_MAX_LIMIT = 50
_LIST_STATUS_FILTERS = ("pending", "running", "completed", "interrupted", "failed")

ACTIVE_STATUSES = ("pending", "running")
TERMINAL_STATUSES = ("completed", "interrupted")

DEFAULT_JOB_NOTE = (
    "任务与建议草稿已持久化到数据库；服务重启时未完成任务会标记为中断，可点击重试继续；"
    "已应用内容写回采集箱商品及审计日志，未自动发布、未写线上商品"
)

_LOCK = threading.RLock()
_ACTIVE_IDS: set[str] = set()

_SUMMARY_KEYS = ("pending", "running", "success", "failed", "skipped", "interrupted")


def _now() -> datetime:
    return datetime.now()


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat(timespec="seconds")


def _opt_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_options(options: dict[str, Any] | None) -> dict[str, Any]:
    raw = options if isinstance(options, dict) else {}
    snapshot = enrichment_templates.normalize_snapshot(raw.get("richTemplate"))
    rich_template_id = str(raw.get("richTemplateId") or "").strip()
    if snapshot is not None and not rich_template_id:
        rich_template_id = str(snapshot.get("id") or "")
    return {
        "allowRewriteTitle": bool(raw.get("allowRewriteTitle", False)),
        "allowRewriteDescription": bool(raw.get("allowRewriteDescription", False)),
        # 富内容默认生成（已有有效富内容不覆盖）；显式 allowRichContent=false 可关闭
        "allowRichContent": bool(raw.get("allowRichContent", True)),
        # 「已有副内容也替换」：仅当生成富内容开启时才生效；默认关闭（沿用默认保留不覆盖）
        "allowReplaceRichContent": bool(raw.get("allowReplaceRichContent", False))
        and bool(raw.get("allowRichContent", True)),
        # 副内容模板：任务创建时落快照，运行期修改/删除模板不影响已创建任务
        "richTemplateId": rich_template_id,
        "richTemplate": snapshot,
        # allowAi 默认开启；仅用于本地/测试显式关闭 AI 调用（UI 不暴露）
        "allowAi": bool(raw.get("allowAi", True)),
        # 评分缺口优化可按项开关各类建议；手动丰富信息默认全部开启（保持既有行为）
        "optimizeTitle": bool(raw.get("optimizeTitle", True)),
        "optimizeDescription": bool(raw.get("optimizeDescription", True)),
        "optimizeHashtags": bool(raw.get("optimizeHashtags", True)),
        "optimizeAttributes": bool(raw.get("optimizeAttributes", True)),
    }


def is_job_active(job_id: str) -> bool:
    with _LOCK:
        return str(job_id or "") in _ACTIVE_IDS


_is_active = is_job_active


def _dedupe_ids(product_ids: list[str] | None) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for raw in product_ids or []:
        pid = str(raw or "").strip()
        if pid and pid not in seen:
            seen.add(pid)
            ids.append(pid)
    return ids


def _summarize_statuses(statuses: list[str]) -> dict[str, int]:
    summary = {"total": len(statuses), **{key: 0 for key in _SUMMARY_KEYS}}
    for status in statuses:
        key = status if status in _SUMMARY_KEYS else "pending"
        summary[key] += 1
    return summary


def _summarize(items: list[CatalogEnrichmentJobItem]) -> dict[str, int]:
    return _summarize_statuses([str(item.status or "pending") for item in items])


def _fit_suggestions(suggestions: list[dict[str, Any]] | None) -> tuple[list[dict[str, Any]], str]:
    """Bound stored suggestion JSON; drop the largest entries first when oversized."""
    rows = list(suggestions or [])

    def payload_bytes(seq: list[dict[str, Any]]) -> int:
        return len(json.dumps(seq, ensure_ascii=False, default=str).encode("utf-8"))

    if payload_bytes(rows) <= MAX_ITEM_SUGGESTIONS_BYTES:
        return rows, ""
    sizes = sorted(
        (
            (len(json.dumps(row, ensure_ascii=False, default=str).encode("utf-8")), index)
            for index, row in enumerate(rows)
        ),
        reverse=True,
    )
    dropped: set[int] = set()
    for _, index in sizes:
        remaining = [row for idx, row in enumerate(rows) if idx not in dropped]
        if payload_bytes(remaining) <= MAX_ITEM_SUGGESTIONS_BYTES:
            break
        dropped.add(index)
    kept = [row for idx, row in enumerate(rows) if idx not in dropped]
    return kept, (
        f"建议体积超过 {MAX_ITEM_SUGGESTIONS_BYTES} 字节上限，已省略 {len(dropped)} 项大体积建议"
        "（可在该商品上重新生成）"
    )


def _load_items(session, job_id: str) -> list[CatalogEnrichmentJobItem]:
    return list(
        session.scalars(
            select(CatalogEnrichmentJobItem)
            .where(CatalogEnrichmentJobItem.job_id == job_id)
            .order_by(CatalogEnrichmentJobItem.position, CatalogEnrichmentJobItem.id)
        )
    )


def _item_dict(item: CatalogEnrichmentJobItem, *, mode: str) -> dict[str, Any]:
    data: dict[str, Any] = {
        "productId": item.product_id,
        "status": item.status,
        "reason": item.reason or "",
        "error": item.error or "",
        "suggestions": item.suggestions or [],
        "notes": item.notes or [],
        "baseHash": item.base_hash or "",
        "scoreBefore": item.score_before,
        "scoreAfterEstimate": item.score_after_estimate,
        "estimatedGain": item.estimated_gain or 0,
    }
    visual = next((row for row in item.notes or [] if isinstance(row, dict)
                   and row.get("scope") == "visualAnalysis"), None)
    if visual:
        data["visualAnalysis"] = {key: value for key, value in visual.items() if key != "scope"}
    if item.error_code:
        data["errorCode"] = item.error_code
    if item.title:
        data["title"] = item.title
    if item.schema_status:
        data["schemaStatus"] = item.schema_status
        data["schemaNote"] = item.schema_note or ""
    if item.enrich_version:
        data["enrichVersion"] = item.enrich_version
    if item.started_at is not None:
        data["startedAt"] = _iso(item.started_at)
    if item.finished_at is not None:
        data["finishedAt"] = _iso(item.finished_at)
    if mode == "score_optimize":
        data["actions"] = list(item.actions or [])
        if item.item_options:
            data["itemOptions"] = item.item_options
    return data


def _public_job(session, job: CatalogEnrichmentJob) -> dict[str, Any]:
    items = _load_items(session, job.id)
    mode = job.mode or "manual"
    payload: dict[str, Any] = {
        "id": job.id,
        "createdAt": _iso(job.created_at),
        "updatedAt": _iso(job.updated_at),
        "startedAt": _iso(job.started_at),
        "finishedAt": _iso(job.finished_at),
        "status": job.status,
        "mode": mode,
        "options": job.options or {},
        "items": [_item_dict(item, mode=mode) for item in items],
        "summary": _summarize(items),
        "enrichVersion": job.enrich_version or enrichment_service.ENRICH_VERSION,
        "previewVersion": job.preview_version or content_score.PREVIEW_VERSION,
        "persistence": "db",
        "note": job.note or DEFAULT_JOB_NOTE,
        "expectedGain": job.expected_gain or 0,
    }
    return payload


def _truncate(text: Any, max_len: int) -> str:
    raw = str(text or "")
    if max_len <= 0 or len(raw) <= max_len:
        return raw
    return raw[: max_len - 1] + "…"


def _brief_item(item: CatalogEnrichmentJobItem) -> dict[str, Any]:
    """列表用逐商品摘要：不返回 suggestions/richContent/notes/baseHash 等大载荷。"""
    data: dict[str, Any] = {
        "productId": item.product_id,
        "status": item.status,
        "title": _truncate(item.title, 120),
        "reason": _truncate(item.reason, 200),
        "error": _truncate(item.error, 200),
        "scoreBefore": item.score_before,
        "scoreAfterEstimate": item.score_after_estimate,
        "estimatedGain": item.estimated_gain or 0,
    }
    if item.error_code:
        data["errorCode"] = item.error_code
    if item.actions:
        data["actions"] = list(item.actions)
    return data


def _summary_from_counts(counts: dict[str, int]) -> dict[str, int]:
    summary = {"total": sum(int(v) for v in counts.values()), **{key: 0 for key in _SUMMARY_KEYS}}
    for status, count in counts.items():
        key = status if status in _SUMMARY_KEYS else "pending"
        summary[key] += int(count)
    return summary


def _job_summary(
    job: CatalogEnrichmentJob,
    summary: dict[str, int],
    items: list[CatalogEnrichmentJobItem],
) -> dict[str, Any]:
    active = job.status in ACTIVE_STATUSES
    failed = int(summary.get("failed", 0))
    interrupted = int(summary.get("interrupted", 0))
    skipped = int(summary.get("skipped", 0))
    total = int(summary.get("total", 0))
    done = max(0, total - int(summary.get("pending", 0)) - int(summary.get("running", 0)))
    percent = round(done * 100 / total) if total else 0
    return {
        "id": job.id,
        "jobId": job.id,
        "source": JOB_SOURCE,
        "status": job.status,
        "mode": job.mode or "manual",
        "createdAt": _iso(job.created_at),
        "updatedAt": _iso(job.updated_at),
        "startedAt": _iso(job.started_at),
        "finishedAt": _iso(job.finished_at),
        "summary": summary,
        "progress": {"done": done, "total": total, "percent": percent},
        "expectedGain": job.expected_gain or 0,
        "note": _truncate(job.note, 160),
        "productIds": [item.product_id for item in items],
        "items": [_brief_item(item) for item in items],
        "canRetry": (not active) and (failed + interrupted) > 0,
        "canRetrySkipped": (not active) and skipped > 0,
    }


def _is_same_day(value: datetime | None, day) -> bool:
    return value is not None and value.date() == day


def list_jobs(
    limit: int = LIST_DEFAULT_LIMIT,
    active_only: bool = False,
    status: str = "",
) -> dict[str, Any]:
    """全局任务列表摘要（只读查询；仅执行既有遗留活动任务惰性中断核对）。

    不创建或修改其它数据；``suggestions`` 等大载荷仅在详情接口返回。
    """
    limit_value = max(1, min(int(limit or LIST_DEFAULT_LIMIT), LIST_MAX_LIMIT))
    status_filter = str(status or "").strip()
    if status_filter and status_filter not in _LIST_STATUS_FILTERS:
        raise enrichment_service.EnrichmentError(
            f"未知任务状态筛选：{status_filter}", status_code=422, code="invalid_status"
        )
    today = _now().date()
    with core_database.session_scope() as session:
        jobs = list(session.scalars(select(CatalogEnrichmentJob)))
        for job in jobs:
            _reconcile_stale_job(session, job)
        # 逐 job 状态计数（MAX_JOBS × MAX_JOB_ITEMS 有界），不装载建议等大字段
        status_counts: dict[str, dict[str, int]] = defaultdict(dict)
        rows = session.execute(
            select(
                CatalogEnrichmentJobItem.job_id,
                CatalogEnrichmentJobItem.status,
                func.count(),
            ).group_by(CatalogEnrichmentJobItem.job_id, CatalogEnrichmentJobItem.status)
        ).all()
        for job_id, item_status, count in rows:
            status_counts[job_id][item_status or "pending"] = int(count)

        summaries = {job.id: _summary_from_counts(status_counts.get(job.id, {})) for job in jobs}
        failed_job_ids = {
            job.id for job in jobs if int(summaries[job.id].get("failed", 0)) > 0
        }
        counts = {
            "total": len(jobs),
            "active": 0,
            "pending": 0,
            "running": 0,
            "completed": 0,
            "interrupted": 0,
            "failed": 0,
            "completedToday": 0,
        }
        for job in jobs:
            if job.status == "pending":
                counts["pending"] += 1
                counts["active"] += 1
            elif job.status == "running":
                counts["running"] += 1
                counts["active"] += 1
            elif job.status == "completed":
                counts["completed"] += 1
                if _is_same_day(job.finished_at or job.updated_at or job.created_at, today):
                    counts["completedToday"] += 1
            elif job.status == "interrupted":
                counts["interrupted"] += 1
            if job.status == "failed" or (
                job.status == "completed" and job.id in failed_job_ids
            ):
                counts["failed"] += 1

        # createdAt 倒序（与 DB 方言无关；任务总数受 MAX_JOBS 上限约束）
        jobs.sort(key=lambda job: (job.created_at or datetime.min, job.id), reverse=True)
        matched: list[tuple[CatalogEnrichmentJob, dict[str, int]]] = []
        for job in jobs:
            summary = summaries[job.id]
            if active_only and job.status not in ACTIVE_STATUSES:
                continue
            if status_filter == "failed":
                if not (
                    job.status == "failed"
                    or (job.status == "completed" and job.id in failed_job_ids)
                ):
                    continue
            elif status_filter and job.status != status_filter:
                continue
            matched.append((job, summary))
        total = len(matched)
        page = matched[:limit_value]
        page_ids = [job.id for job, _ in page]
        items_by_job: dict[str, list[CatalogEnrichmentJobItem]] = defaultdict(list)
        if page_ids:
            page_items = session.scalars(
                select(CatalogEnrichmentJobItem)
                .where(CatalogEnrichmentJobItem.job_id.in_(page_ids))
                .order_by(
                    CatalogEnrichmentJobItem.job_id,
                    CatalogEnrichmentJobItem.position,
                    CatalogEnrichmentJobItem.id,
                )
            )
            for item in page_items:
                items_by_job[item.job_id].append(item)
        return {
            "list": [
                _job_summary(job, summary, items_by_job.get(job.id, []))
                for job, summary in page
            ],
            "total": total,
            "counts": counts,
        }


def _delete_jobs(session, job_ids: list[str]) -> None:
    if not job_ids:
        return
    session.execute(
        delete(CatalogEnrichmentJobItem).where(CatalogEnrichmentJobItem.job_id.in_(job_ids))
    )
    session.execute(
        delete(CatalogEnrichmentJob).where(CatalogEnrichmentJob.id.in_(job_ids))
    )


def _prune(session, now: datetime) -> None:
    """Drop expired terminal jobs, then keep total job count under MAX_JOBS."""
    cutoff = now - timedelta(seconds=int(JOB_TTL_SECONDS))
    terminal = list(
        session.scalars(
            select(CatalogEnrichmentJob)
            .where(CatalogEnrichmentJob.status.in_(TERMINAL_STATUSES))
            .order_by(CatalogEnrichmentJob.created_at.asc())
        )
    )
    stale_ids: list[str] = []
    for job in terminal:
        finished = job.finished_at or job.created_at
        if finished is not None and finished < cutoff:
            stale_ids.append(job.id)
    _delete_jobs(session, stale_ids)
    session.flush()
    total = int(session.scalar(select(func.count()).select_from(CatalogEnrichmentJob)) or 0)
    if total >= MAX_JOBS:
        excess = total - MAX_JOBS + 1
        candidates = [
            job
            for job in terminal
            if job.id not in set(stale_ids)
        ][: max(0, excess)]
        _delete_jobs(session, [job.id for job in candidates])
        session.flush()


def create_job(
    product_ids: list[str],
    options: dict[str, Any] | None = None,
    *,
    mode: str = "manual",
    item_plans: list[dict[str, Any]] | None = None,
    expected_gain: float = 0.0,
    note: str = "",
) -> dict[str, Any]:
    ids = _dedupe_ids(product_ids)
    if not ids:
        raise enrichment_service.EnrichmentError("请选择至少一个采集箱商品", code="empty_product_ids")
    if len(ids) > MAX_JOB_ITEMS:
        raise enrichment_service.EnrichmentError(
            f"单次最多处理 {MAX_JOB_ITEMS} 个商品，请分批提交", code="too_many_products"
        )
    opts = normalize_options(options)
    mode_value = str(mode or "manual")
    plans_by_id: dict[str, dict[str, Any]] = {}
    for plan in item_plans or []:
        if not isinstance(plan, dict):
            continue
        pid = str(plan.get("productId") or "").strip()
        if pid:
            plans_by_id[pid] = plan
    job_id = f"enr_{uuid.uuid4().hex[:16]}"
    now = _now()
    with core_database.session_scope() as session:
        _prune(session, now)
        try:
            snapshot = enrichment_templates.snapshot_for_job(session, opts.get("richTemplateId"))
        except enrichment_templates.RichTemplateError as exc:
            raise enrichment_service.EnrichmentError(
                exc.message, status_code=exc.status_code, code=exc.code
            ) from exc
        opts["richTemplateId"] = snapshot["id"]
        opts["richTemplate"] = snapshot
        job = CatalogEnrichmentJob(
            id=job_id,
            status="pending",
            mode=mode_value,
            options=opts,
            enrich_version=enrichment_service.ENRICH_VERSION,
            preview_version=content_score.PREVIEW_VERSION,
            expected_gain=float(expected_gain or 0.0),
            note=str(note or ""),
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        session.flush()
        for position, pid in enumerate(ids):
            plan = plans_by_id.get(pid) or {}
            item_opts = plan.get("itemOptions") if isinstance(plan.get("itemOptions"), dict) else None
            pre_skipped = bool(plan.get("skipped"))
            score_before = _opt_float(plan.get("scoreBefore"))
            item = CatalogEnrichmentJobItem(
                job_id=job_id,
                position=position,
                product_id=pid,
                status="skipped" if pre_skipped else "pending",
                reason=str(plan.get("reason") or "") if pre_skipped else "",
                title=str(plan.get("title") or ""),
                score_before=score_before,
                score_after_estimate=score_before if pre_skipped else None,
                estimated_gain=0.0,
                actions=list(plan.get("actions") or []),
                item_options=item_opts,
                suggestions=[],
                notes=[],
            )
            session.add(item)
        session.flush()
        return _public_job(session, job)


def _mark_interrupted_row(session, job: CatalogEnrichmentJob, now: datetime | None = None) -> int:
    now = now or _now()
    job.status = "interrupted"
    job.finished_at = now
    job.updated_at = now
    changed = 0
    for item in _load_items(session, job.id):
        if item.status in ACTIVE_STATUSES:
            item.status = "interrupted"
            if not item.reason:
                item.reason = "服务重启时任务未完成，已标记为中断；可点击重试继续"
            item.finished_at = now
            changed += 1
    return changed


def mark_interrupted(factory) -> int:
    """Mark jobs left active by a previous process as interrupted; never claim they resumed."""
    changed_jobs = 0
    changed_items = 0
    now = _now()
    with factory() as db:
        jobs = list(
            db.scalars(
                select(CatalogEnrichmentJob).where(CatalogEnrichmentJob.status.in_(ACTIVE_STATUSES))
            )
        )
        changed_ids: list[str] = []
        for job in jobs:
            changed_items += _mark_interrupted_row(db, job, now)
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


def _reconcile_stale_job(session, job: CatalogEnrichmentJob) -> bool:
    """既有惰性核对：库内仍是活动状态但本进程无执行线程 → 如实标中断。

    ``get_job`` / ``retry_job`` / ``list_jobs`` 共用同一判定，不另写一套；
    本进程正在执行的任务（``_is_active``）不会被误标。
    """
    if job.status in ACTIVE_STATUSES and not _is_active(job.id):
        _mark_interrupted_row(session, job)
        session.flush()
        return True
    return False


def get_job(job_id: str) -> dict[str, Any] | None:
    key = str(job_id or "")
    if not key:
        return None
    with core_database.session_scope() as session:
        job = session.get(CatalogEnrichmentJob, key)
        if not job:
            return None
        # 首次访问核对：数据库仍是活动状态但本进程没有执行线程 → 如实标记中断
        _reconcile_stale_job(session, job)
        return _public_job(session, job)


def run_job(job_id: str) -> None:
    """执行一个持久化 job（后台线程入口；测试可同步调用或替换 spawn_job_thread）。"""
    key = str(job_id or "")
    with _LOCK:
        _ACTIVE_IDS.add(key)
    claimed = False
    try:
        with core_database.session_scope() as session:
            job = session.get(CatalogEnrichmentJob, key)
            if not job or job.status != "pending":
                return
            now = _now()
            job.status = "running"
            job.started_at = job.started_at or now
            job.finished_at = None
            job.updated_at = now
            claimed = True
        schema_cache: dict[tuple[int, int], list[dict[str, Any]]] = {}
        while claimed:
            with core_database.session_scope() as session:
                pending_ids = list(
                    session.scalars(
                        select(CatalogEnrichmentJobItem.id)
                        .where(
                            CatalogEnrichmentJobItem.job_id == key,
                            CatalogEnrichmentJobItem.status == "pending",
                        )
                        .order_by(CatalogEnrichmentJobItem.position)
                    )
                )
            if not pending_ids:
                break
            for item_db_id in pending_ids:
                with core_database.session_scope() as session:
                    item = session.get(CatalogEnrichmentJobItem, item_db_id)
                    job = session.get(CatalogEnrichmentJob, key)
                    if not item or not job or item.status != "pending":
                        continue
                    work_options = normalize_options(
                        {**(job.options or {}), **(item.item_options or {})}
                    )
                    product_id = item.product_id
                    item.status = "running"
                    item.started_at = _now()
                    job.updated_at = item.started_at
                try:
                    with core_database.session_scope() as session:
                        item = session.get(CatalogEnrichmentJobItem, item_db_id)
                        if not item or item.status != "running":
                            continue
                        job = session.get(CatalogEnrichmentJob, key)
                        product = catalog_service.find_by_id(session, product_id)
                        if not product:
                            raise enrichment_service.EnrichmentError(
                                "采集箱商品不存在或已被删除", status_code=404, code="not_found"
                            )
                        outcome = enrichment_service.generate_suggestions(
                            session,
                            product,
                            options=work_options,
                            schema_cache=schema_cache,
                            allow_ai=bool(work_options.get("allowAi", True)),
                        )
                        suggestions = outcome.get("suggestions") or []
                        fitted, trim_note = _fit_suggestions(suggestions)
                        notes = list(outcome.get("notes") or [])
                        if visual := outcome.get("visualAnalysis"):
                            notes.append({"scope": "visualAnalysis", **visual})
                        if trim_note:
                            notes.append({"scope": "suggestions", "reason": trim_note})
                        item_status = "success" if fitted else "skipped"
                        item.status = item_status
                        item.reason = outcome.get("reason") or (
                            "" if fitted else "未发现可安全补全的内容"
                        )
                        item.error = ""
                        item.error_code = ""
                        item.title = outcome.get("title") or product.get("title") or ""
                        item.suggestions = fitted
                        item.notes = notes
                        item.base_hash = outcome.get("baseHash") or ""
                        item.score_before = outcome.get("scoreBefore")
                        item.score_after_estimate = outcome.get("scoreAfterEstimate")
                        item.estimated_gain = outcome.get("estimatedGain", 0) or 0
                        item.schema_status = outcome.get("schemaStatus") or ""
                        item.schema_note = outcome.get("schemaNote") or ""
                        item.enrich_version = (
                            outcome.get("enrichVersion") or enrichment_service.ENRICH_VERSION
                        )
                        item.finished_at = _now()
                        if job:
                            job.updated_at = item.finished_at
                except enrichment_service.EnrichmentError as exc:
                    with core_database.session_scope() as session:
                        item = session.get(CatalogEnrichmentJobItem, item_db_id)
                        if item:
                            item.status = "failed"
                            item.reason = exc.message
                            item.error = exc.message
                            item.error_code = exc.code
                            item.finished_at = _now()
                            job = session.get(CatalogEnrichmentJob, key)
                            if job:
                                job.updated_at = item.finished_at
                except Exception as exc:  # noqa: BLE001 - 单商品异常不拖垮整批
                    with core_database.session_scope() as session:
                        item = session.get(CatalogEnrichmentJobItem, item_db_id)
                        if item:
                            item.status = "failed"
                            item.reason = f"生成失败：{type(exc).__name__}: {str(exc)[:160]}"
                            item.error = f"{type(exc).__name__}: {str(exc)[:200]}"
                            item.error_code = "internal_error"
                            item.finished_at = _now()
                            job = session.get(CatalogEnrichmentJob, key)
                            if job:
                                job.updated_at = item.finished_at
        with core_database.session_scope() as session:
            job = session.get(CatalogEnrichmentJob, key)
            if job and job.status == "running":
                now = _now()
                job.status = "completed"
                job.finished_at = now
                job.updated_at = now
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

    thread = threading.Thread(target=_entry, name=f"collect-enrich-{key}", daemon=True)
    thread.start()
    return thread


def retry_job(job_id: str, include_skipped: bool = False) -> dict[str, Any]:
    """重试失败/中断项（可选包含已跳过项）；已成功项保留。"""
    key = str(job_id or "")
    target_ids = {"failed", "interrupted"}
    if include_skipped:
        target_ids.add("skipped")
    with core_database.session_scope() as session:
        job = session.get(CatalogEnrichmentJob, key)
        if not job:
            raise enrichment_service.EnrichmentError(
                "任务不存在", status_code=404, code="job_not_found"
            )
        if job.status == "running" and _is_active(key):
            raise enrichment_service.EnrichmentError(
                "任务正在运行中，无法重试", status_code=409, code="job_running"
            )
        # 数据库仍标记活动但本进程已无执行线程 → 先核对为中断再允许重试
        _reconcile_stale_job(session, job)
        reset_count = 0
        for item in _load_items(session, key):
            if item.status in target_ids:
                item.status = "pending"
                item.reason = ""
                item.error = ""
                item.error_code = ""
                item.suggestions = []
                item.notes = []
                item.base_hash = ""
                item.score_before = None
                item.score_after_estimate = None
                item.estimated_gain = 0
                item.schema_status = ""
                item.schema_note = ""
                item.started_at = None
                item.finished_at = None
                reset_count += 1
        if reset_count == 0:
            raise enrichment_service.EnrichmentError(
                "没有可重试的失败/跳过/中断项", status_code=400, code="nothing_to_retry"
            )
        now = _now()
        job.status = "pending"
        job.finished_at = None
        job.updated_at = now
        session.flush()
        snapshot = _public_job(session, job)
    spawn_job_thread(key)
    return snapshot


def reset_registry_for_tests() -> None:
    """仅测试使用：清空进程内活动任务标记（任务数据保存在测试隔离库中）。"""
    with _LOCK:
        _ACTIVE_IDS.clear()
