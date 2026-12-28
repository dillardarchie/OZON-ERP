"""采集箱 AI 丰富信息后台任务（MVP：进程内任务注册表 + 后台线程）。

持久化取舍（明确记录）
----------------------
* 本模块的 job 状态保存在进程内存 ``_JOBS`` 中，**进程重启/多 worker 时任务与
  生成中的草稿会丢失**；这是 MVP 的有意取舍：建议本身只是待审核草稿，真正的业务
  写入必须经过 ``POST /api/catalog/enrichment/apply`` 持久化到 ``products`` 表并写
  ``extra.enrichmentAudit``，因此重启不会造成已应用数据丢失或状态不一致；
* 后续若需要跨重启/多实例可靠队列，应按架构规划迁移到持久化 job/workflow 表，
  当前不新增 Alembic migration；
* 前端关闭/离开采集箱页面后仍可通过 jobId 轮询 ``GET /api/catalog/enrichment/jobs/{id}``
  获取进度与建议（只要进程未重启）。
"""
from __future__ import annotations

import copy
import threading
import uuid
from datetime import datetime
from typing import Any

from ...core import database as core_database
from . import content_score
from . import enrichment_service
from . import service as catalog_service

MAX_JOBS = 50
MAX_JOB_ITEMS = 200
JOB_TTL_SECONDS = 2 * 60 * 60

_LOCK = threading.RLock()
_JOBS: dict[str, dict[str, Any]] = {}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def normalize_options(options: dict[str, Any] | None) -> dict[str, Any]:
    raw = options if isinstance(options, dict) else {}
    return {
        "allowRewriteTitle": bool(raw.get("allowRewriteTitle", False)),
        "allowRewriteDescription": bool(raw.get("allowRewriteDescription", False)),
        # 富内容默认生成（已有有效富内容不覆盖）；显式 allowRichContent=false 可关闭
        "allowRichContent": bool(raw.get("allowRichContent", True)),
        # allowAi 默认开启；仅用于本地/测试显式关闭 AI 调用（UI 不暴露）
        "allowAi": bool(raw.get("allowAi", True)),
    }


def _summarize(job: dict[str, Any]) -> dict[str, int]:
    summary = {"total": len(job["items"]), "pending": 0, "running": 0, "success": 0, "failed": 0, "skipped": 0}
    for item in job["items"]:
        status = item.get("status") or "pending"
        if status in summary:
            summary[status] += 1
    return summary


def _prune_locked() -> None:
    now = datetime.now().timestamp()
    stale: list[str] = []
    for job_id, job in _JOBS.items():
        if job.get("status") != "completed":
            continue
        finished = job.get("_finishedTs") or job.get("_createdTs") or now
        if now - finished > JOB_TTL_SECONDS:
            stale.append(job_id)
    for job_id in stale:
        _JOBS.pop(job_id, None)
    if len(_JOBS) >= MAX_JOBS:
        completed = sorted(
            (job for job in _JOBS.values() if job.get("status") == "completed"),
            key=lambda job: job.get("_createdTs") or 0,
        )
        excess = len(_JOBS) - MAX_JOBS + 1
        for job in completed[:max(0, excess)]:
            _JOBS.pop(job["id"], None)


def create_job(product_ids: list[str], options: dict[str, Any] | None = None) -> dict[str, Any]:
    ids: list[str] = []
    seen: set[str] = set()
    for raw in product_ids or []:
        pid = str(raw or "").strip()
        if pid and pid not in seen:
            seen.add(pid)
            ids.append(pid)
    if not ids:
        raise enrichment_service.EnrichmentError("请选择至少一个采集箱商品", code="empty_product_ids")
    if len(ids) > MAX_JOB_ITEMS:
        raise enrichment_service.EnrichmentError(
            f"单次最多处理 {MAX_JOB_ITEMS} 个商品，请分批提交", code="too_many_products"
        )
    opts = normalize_options(options)
    job_id = f"enr_{uuid.uuid4().hex[:16]}"
    now = _now_iso()
    job: dict[str, Any] = {
        "id": job_id,
        "createdAt": now,
        "updatedAt": now,
        "startedAt": None,
        "finishedAt": None,
        "status": "pending",
        "options": opts,
        "items": [
            {
                "productId": pid,
                "status": "pending",
                "reason": "",
                "error": "",
                "suggestions": [],
                "notes": [],
                "baseHash": "",
                "scoreBefore": None,
                "scoreAfterEstimate": None,
                "estimatedGain": 0,
            }
            for pid in ids
        ],
        "summary": {"total": len(ids), "pending": len(ids), "running": 0, "success": 0, "failed": 0, "skipped": 0},
        "enrichVersion": enrichment_service.ENRICH_VERSION,
        "previewVersion": content_score.PREVIEW_VERSION,
        "persistence": "memory",
        "note": "任务状态保存在当前进程内存，进程重启会丢失未应用的草稿；已应用内容持久化在采集箱商品及审计日志中",
        "_createdTs": datetime.now().timestamp(),
        "_finishedTs": None,
    }
    with _LOCK:
        _prune_locked()
        _JOBS[job_id] = job
    return get_job(job_id) or copy.deepcopy(job)


def _public_job_locked(job: dict[str, Any]) -> dict[str, Any]:
    public = {key: copy.deepcopy(value) for key, value in job.items() if not key.startswith("_")}
    public["summary"] = _summarize(job)
    return public


def get_job(job_id: str) -> dict[str, Any] | None:
    with _LOCK:
        job = _JOBS.get(str(job_id or ""))
        if not job:
            return None
        return _public_job_locked(job)


def _update_item(job_id: str, index: int, **fields: Any) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job or index < 0 or index >= len(job["items"]):
            return
        job["items"][index].update(fields)
        job["updatedAt"] = _now_iso()
        job["summary"] = _summarize(job)


def _finish_job(job_id: str) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        job["status"] = "completed"
        job["finishedAt"] = _now_iso()
        job["updatedAt"] = job["finishedAt"]
        job["summary"] = _summarize(job)
        job["_finishedTs"] = datetime.now().timestamp()


def run_job(job_id: str) -> None:
    """同步执行一个 job（后台线程入口；测试可同步调用或替换 spawn_job_thread）。"""
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        if job.get("status") == "running":
            return
        job["status"] = "running"
        job["startedAt"] = job.get("startedAt") or _now_iso()
        job["updatedAt"] = job["startedAt"]
        job["finishedAt"] = None
        options = dict(job.get("options") or {})
        job["summary"] = _summarize(job)
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]] = {}
    try:
        while True:
            with _LOCK:
                job = _JOBS.get(job_id)
                if not job:
                    return
                pending_indexes = [
                    index for index, item in enumerate(job["items"])
                    if item.get("status") == "pending"
                ]
            if not pending_indexes:
                break
            for index in pending_indexes:
                with _LOCK:
                    job = _JOBS.get(job_id)
                    if not job or job["items"][index].get("status") != "pending":
                        continue
                    product_id = job["items"][index]["productId"]
                _update_item(job_id, index, status="running", startedAt=_now_iso())
                try:
                    with core_database.session_scope() as session:
                        product = catalog_service.find_by_id(session, product_id)
                        if not product:
                            raise enrichment_service.EnrichmentError(
                                "采集箱商品不存在或已被删除", status_code=404, code="not_found"
                            )
                        outcome = enrichment_service.generate_suggestions(
                            session,
                            product,
                            options=options,
                            schema_cache=schema_cache,
                            allow_ai=bool(options.get("allowAi", True)),
                        )
                    suggestions = outcome.get("suggestions") or []
                    item_status = "success" if suggestions else "skipped"
                    _update_item(
                        job_id,
                        index,
                        status=item_status,
                        reason=outcome.get("reason") or ("" if suggestions else "未发现可安全补全的内容"),
                        error="",
                        title=outcome.get("title") or product.get("title") or "",
                        suggestions=suggestions,
                        notes=outcome.get("notes") or [],
                        baseHash=outcome.get("baseHash") or "",
                        scoreBefore=outcome.get("scoreBefore"),
                        scoreAfterEstimate=outcome.get("scoreAfterEstimate"),
                        estimatedGain=outcome.get("estimatedGain", 0),
                        schemaStatus=outcome.get("schemaStatus"),
                        schemaNote=outcome.get("schemaNote"),
                        enrichVersion=outcome.get("enrichVersion"),
                        finishedAt=_now_iso(),
                    )
                except enrichment_service.EnrichmentError as exc:
                    _update_item(
                        job_id,
                        index,
                        status="failed",
                        reason=exc.message,
                        error=exc.message,
                        errorCode=exc.code,
                        finishedAt=_now_iso(),
                    )
                except Exception as exc:  # noqa: BLE001 - 单商品异常不拖垮整批
                    _update_item(
                        job_id,
                        index,
                        status="failed",
                        reason=f"生成失败：{type(exc).__name__}: {str(exc)[:160]}",
                        error=f"{type(exc).__name__}: {str(exc)[:200]}",
                        errorCode="internal_error",
                        finishedAt=_now_iso(),
                    )
    finally:
        _finish_job(job_id)


def spawn_job_thread(job_id: str) -> threading.Thread:
    thread = threading.Thread(target=run_job, args=(job_id,), name=f"collect-enrich-{job_id}", daemon=True)
    thread.start()
    return thread


def retry_job(job_id: str, include_skipped: bool = False) -> dict[str, Any]:
    """重试失败项（可选包含已跳过项）；已成功项保留。"""
    target_ids = {"failed"}
    if include_skipped:
        target_ids.add("skipped")
    with _LOCK:
        job = _JOBS.get(str(job_id or ""))
        if not job:
            raise enrichment_service.EnrichmentError("任务不存在或进程已重启丢失，请重新发起", status_code=404, code="job_not_found")
        if job.get("status") == "running":
            raise enrichment_service.EnrichmentError("任务正在运行中，无法重试", status_code=409, code="job_running")
        reset_count = 0
        for item in job["items"]:
            if item.get("status") in target_ids:
                item.update({
                    "status": "pending",
                    "reason": "",
                    "error": "",
                    "suggestions": [],
                    "notes": [],
                    "baseHash": "",
                    "scoreBefore": None,
                    "scoreAfterEstimate": None,
                    "estimatedGain": 0,
                })
                reset_count += 1
        if reset_count == 0:
            raise enrichment_service.EnrichmentError("没有可重试的失败/跳过项", status_code=400, code="nothing_to_retry")
        job["status"] = "pending"
        job["finishedAt"] = None
        job["updatedAt"] = _now_iso()
        job["summary"] = _summarize(job)
        snapshot = _public_job_locked(job)
    spawn_job_thread(job_id)
    return snapshot


def reset_registry_for_tests() -> None:
    """仅测试使用：清空内存任务表。"""
    with _LOCK:
        _JOBS.clear()
