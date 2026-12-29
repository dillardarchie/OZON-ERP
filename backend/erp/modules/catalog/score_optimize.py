"""采集箱评分缺口驱动的一键优化计划（Plan B 阶段2）。

复用 ``content_score`` 的只读评分缺口（gaps/blockers）与
``enrichment_service`` 的草稿生成/模拟评分能力：

* ``plan_products(..., dry_run=True)``：只计算缺口映射、可执行动作与预计增益，
  不调用 AI、不写库；
* ``create_score_optimize_job``：把可执行缺口映射为持久化 enrichment job 的
  逐商品选项（``mode="score_optimize"``），生成后仍需人工审核应用，不自动 apply；
* ``recheck_job``：重新读取商品当前评分与已生成建议的模拟评分，刷新
  ``scoreBefore/scoreAfterEstimate/estimatedGain``（对齐在线 recheck 语义）。

评分口径：全部基于 ``content_score`` 的本地未上架预估（``officialScoring=False``），
非 Ozon 官方评分。媒体类缺口当前仍为阻断项，不进入自动任务。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import (
    content_score,
    enrichment_jobs,
    enrichment_rich,
    enrichment_service,
    enrichment_templates,
)
from . import service as catalog_service
from .models import CatalogEnrichmentJob, Product

SCORING_NOTE = (
    "预计增益按采集箱内容评分规则本地估算（未上架预估，officialScoring=false，"
    "非 Ozon 官方评分（非官方实时评分）；有官方 content_groups 缓存时其他属性取官方评级，"
    "否则取校准估算口径）；生成后需人工审核并确认应用，不自动写回商品、不发布"
)

# 评分缺口 action → 在线 auto-optimize 对齐的动作 kind 与 enrichment 选项开关
GAP_ACTION_MAP: dict[str, dict[str, str]] = {
    "ai_write_description": {
        "kind": "extend_description",
        "option": "optimizeDescription",
    },
    "rich_text_builder": {
        "kind": "add_rich_content",
        "option": "allowRichContent",
    },
    "attribute_suggest": {
        "kind": "fill_attributes",
        "option": "optimizeAttributes",
    },
}

ACTION_ORDER = ("extend_description", "add_rich_content", "fill_attributes")
EXPLICIT_ACTION_ORDER = (
    "rewrite_title",
    "rewrite_description",
    "generate_rich_content",
    "replace_rich_content",
)

_OPTION_ORDER = ("optimizeDescription", "allowRichContent", "optimizeAttributes")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _normalize_ids(product_ids: list[str] | None) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for raw in product_ids or []:
        pid = str(raw or "").strip()
        if pid and pid not in seen:
            seen.add(pid)
            ids.append(pid)
    return ids


def _collector_rich_state_safe(product: dict[str, Any]) -> dict[str, Any]:
    try:
        state = enrichment_rich.collector_rich_state(product)
    except Exception:  # noqa: BLE001 - 状态探测失败按不可生成处理
        return {}
    return state if isinstance(state, dict) else {}


def _rich_platform_reason(product: dict[str, Any]) -> str:
    platform = str(product.get("platform") or "").strip().lower()
    if platform != "ozon":
        return "仅 Ozon 商品支持富内容生成"
    locked = enrichment_rich.collector_content_locked(product)
    if locked:
        return locked
    return ""


def _rich_block_reason(product: dict[str, Any]) -> str:
    platform_reason = _rich_platform_reason(product)
    if platform_reason:
        return platform_reason
    state = _collector_rich_state_safe(product)
    if state.get("valid"):
        return "已有有效富内容，默认保留不覆盖"
    return ""


def _blocked_reason(
    gap: dict[str, Any],
    product: dict[str, Any],
    *,
    module_selected: bool,
) -> str:
    blocked = str(gap.get("blocked") or "").strip()
    if blocked:
        return blocked
    action = str(gap.get("action") or "")
    if action == "rich_text_builder":
        rich_reason = _rich_block_reason(product)
        if rich_reason:
            return rich_reason
    if action == "manual_review":
        return "需人工核对类目/商品属性"
    if action not in GAP_ACTION_MAP:
        return "暂不支持自动优化"
    if not module_selected:
        return "未选择该优化模块"
    if float(gap.get("deltaPoints") or 0.0) <= 0:
        return "预计无增益"
    return "暂不可自动执行"


def _base_item_options(*, allow_ai: bool = True) -> dict[str, Any]:
    return {
        "allowRewriteTitle": False,
        "allowRewriteDescription": False,
        "allowRichContent": False,
        "allowReplaceRichContent": False,
        "allowAi": bool(allow_ai),
        "optimizeTitle": False,
        "optimizeDescription": False,
        "optimizeHashtags": False,
        "optimizeAttributes": False,
    }


def _empty_reason(items: list[dict[str, Any]], missing: list[str]) -> str:
    if not items:
        if missing:
            return "未找到可优化的采集箱商品（商品不存在或已删除）"
        return "未选择采集箱商品"
    if all(item.get("blocked") for item in items):
        return "所选商品暂无可自动优化的评分缺口：缺口均为阻断项或需人工处理"
    if any(item.get("blockers") for item in items):
        return "所选商品已达标或暂无可自动执行的评分缺口（部分商品存在属性状态阻断，需人工处理）"
    return "所选商品已达标或暂无可自动执行的评分缺口"


def _build_plan_item(
    card: dict[str, Any],
    product: dict[str, Any],
    *,
    modules: set[str],
    allow_ai: bool,
    wants_rewrite_title: bool = False,
    wants_rewrite_description: bool = False,
    explicit_rich: bool = False,
    wants_rich: bool = False,
    replace_rich: bool = False,
) -> dict[str, Any]:
    rich_block_reason = _rich_block_reason(product)
    before = float(card.get("score") or 0.0)
    action_rows: list[dict[str, Any]] = []
    blocked_rows: list[dict[str, Any]] = []
    selected_kinds: list[str] = []
    selected_options: set[str] = set()
    planned_gain = 0.0

    for gap in card.get("gaps") or []:
        if not isinstance(gap, dict):
            continue
        module = str(gap.get("module") or "")
        action = str(gap.get("action") or "")
        delta = round(float(gap.get("deltaPoints") or 0.0), 1)
        module_selected = not modules or module in modules
        mapping = GAP_ACTION_MAP.get(action)
        extra_block = ""
        if mapping and mapping["kind"] == "add_rich_content":
            if explicit_rich and not wants_rich:
                extra_block = "已关闭富内容生成（allowRichContent=false）"
            else:
                extra_block = rich_block_reason
        eligible = (
            bool(gap.get("auto"))
            and not gap.get("blocked")
            and not extra_block
            and mapping is not None
            and module_selected
            and delta > 0
        )
        if eligible and mapping is not None:
            kind = mapping["kind"]
            if kind not in selected_kinds:
                selected_kinds.append(kind)
            selected_options.add(mapping["option"])
            planned_gain += delta
            action_rows.append({
                "kind": kind,
                "option": mapping["option"],
                "gapId": str(gap.get("id") or ""),
                "module": module,
                "action": action,
                "label": str(gap.get("label") or ""),
                "deltaPoints": delta,
            })
        else:
            reason = (
                extra_block
                if extra_block and bool(gap.get("auto")) and not gap.get("blocked")
                else _blocked_reason(gap, product, module_selected=module_selected)
            )
            blocked_rows.append({
                "id": str(gap.get("id") or ""),
                "module": module,
                "code": str(gap.get("code") or gap.get("id") or ""),
                "action": action,
                "label": str(gap.get("label") or ""),
                "deltaPoints": delta,
                "auto": bool(gap.get("auto")),
                "reason": reason,
            })

    # 用户显式勾选的选项（改写/富内容/替换）不受“无评分缺口”跳过限制。
    explicit_rows: list[dict[str, Any]] = []
    explicit_kinds: list[str] = []

    def _add_explicit(kind: str, option: str, label: str) -> None:
        if kind in explicit_kinds:
            return
        explicit_kinds.append(kind)
        explicit_rows.append({
            "kind": kind,
            "option": option,
            "gapId": "",
            "module": "",
            "action": "explicit_option",
            "label": label,
            "deltaPoints": 0.0,
            "explicit": True,
        })

    if wants_rewrite_title:
        _add_explicit("rewrite_title", "optimizeTitle", "改写已有标题")
    if wants_rewrite_description:
        _add_explicit("rewrite_description", "optimizeDescription", "改写已有描述")
    if explicit_rich and wants_rich:
        rich_platform_reason = _rich_platform_reason(product)
        rich_state = _collector_rich_state_safe(product) if not rich_platform_reason else {}
        valid_rich = bool(rich_state.get("valid"))
        if rich_platform_reason:
            blocked_rows.append({
                "id": "richContent.generate",
                "module": "text",
                "code": "richContent.generate",
                "action": "rich_text_builder",
                "label": "富内容（图文描述）",
                "deltaPoints": 0.0,
                "auto": True,
                "reason": rich_platform_reason,
            })
        elif valid_rich and not replace_rich:
            blocked_rows.append({
                "id": "richContent.replace",
                "module": "text",
                "code": "richContent.replace",
                "action": "rich_text_builder",
                "label": "已有有效富内容",
                "deltaPoints": 0.0,
                "auto": True,
                "reason": "已有有效富内容，默认保留不覆盖（如需替换请勾选“已有副内容也替换”）",
            })
        elif valid_rich and replace_rich:
            _add_explicit("replace_rich_content", "allowRichContent", "替换已有副内容")
        elif "add_rich_content" not in selected_kinds:
            _add_explicit("generate_rich_content", "allowRichContent", "生成富内容")

    ordered_kinds = [kind for kind in ACTION_ORDER if kind in selected_kinds]
    ordered_kinds += [kind for kind in selected_kinds if kind not in ACTION_ORDER]
    ordered_kinds += [kind for kind in EXPLICIT_ACTION_ORDER if kind in explicit_kinds]
    action_rows.sort(
        key=lambda row: (
            ordered_kinds.index(row["kind"]) if row["kind"] in ordered_kinds else 99,
            row["gapId"],
        )
    )
    action_rows.extend(explicit_rows)
    planned_gain = round(planned_gain, 1)
    after_estimate = round(min(100.0, before + planned_gain), 1)
    blockers = [str(row) for row in (card.get("blockers") or []) if str(row or "").strip()]
    skipped = not ordered_kinds
    reason = ""
    if skipped:
        if card.get("error"):
            reason = str(card.get("error"))
        elif blockers:
            reason = f"属性状态阻断：{'；'.join(blockers[:2])}"
        elif blocked_rows:
            reason = "暂无可自动执行的评分缺口：" + "；".join(
                dict.fromkeys(row["reason"] for row in blocked_rows if row["reason"])
            )[:180]
        else:
            reason = "评分已达标或无可自动执行的评分缺口"

    item_options: dict[str, Any] | None = None
    if not skipped:
        item_options = _base_item_options(allow_ai=allow_ai)
        for option in _OPTION_ORDER:
            if option in selected_options:
                item_options[option] = True
        if wants_rewrite_title:
            item_options["optimizeTitle"] = True
            item_options["allowRewriteTitle"] = True
        if wants_rewrite_description:
            item_options["optimizeDescription"] = True
            item_options["allowRewriteDescription"] = True
        if {"add_rich_content", "generate_rich_content", "replace_rich_content"} & set(ordered_kinds):
            item_options["allowRichContent"] = True
        if "replace_rich_content" in ordered_kinds:
            item_options["allowReplaceRichContent"] = True

    return {
        "productId": str(card.get("productId") or product.get("id") or ""),
        "title": str(product.get("title") or ""),
        "scoreBefore": before,
        "plannedGain": planned_gain,
        "scoreAfterEstimate": after_estimate,
        "estimatedGain": planned_gain,
        "actions": ordered_kinds,
        "actionDetails": action_rows,
        "blocked": blocked_rows,
        "blockers": blockers,
        "skipped": skipped,
        "reason": reason,
        "itemOptions": item_options,
        "grade": card.get("grade"),
        "previewVersion": card.get("previewVersion") or content_score.PREVIEW_VERSION,
        # P0-2/P0-3 附加字段（向后兼容，只增不减）：评分来源、是否估算、可选/信息完善属性。
        "scoringSource": card.get("scoringSource") or "calibrated_estimate",
        "officialGroupsUsed": bool(card.get("officialGroupsUsed")),
        "estimated": bool((card.get("attributes") or {}).get("estimated")),
        "scoringBasis": card.get("scoringBasis") or {},
        "optionalAttributes": card.get("optionalAttributes") or [],
    }


def plan_products(
    session: Session,
    product_ids: list[str],
    *,
    modules: list[str] | None = None,
    allow_ai: bool = True,
    include_status: bool = True,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure read-only planning: map score gaps to optimization actions and gains."""
    opts = options if isinstance(options, dict) else {}
    try:
        rich_templates = enrichment_templates.list_templates(session)
        selected_template = enrichment_templates.snapshot_for_job(
            session, opts.get("richTemplateId")
        )
    except enrichment_templates.RichTemplateError as exc:
        raise enrichment_service.EnrichmentError(
            exc.message, status_code=exc.status_code, code=exc.code
        ) from exc
    ids = _normalize_ids(product_ids)
    if not ids:
        raise enrichment_service.EnrichmentError(
            "请选择至少一个采集箱商品", status_code=400, code="empty_product_ids"
        )
    if len(ids) > enrichment_jobs.MAX_JOB_ITEMS:
        raise enrichment_service.EnrichmentError(
            f"单次最多处理 {enrichment_jobs.MAX_JOB_ITEMS} 个商品，请分批提交",
            status_code=400,
            code="too_many_products",
        )
    module_set = {
        str(module or "").strip() for module in (modules or []) if str(module or "").strip()
    }
    # 统一弹窗显式选项：richContent 相关开关仅在显式传入时生效，未传入保持旧评分缺口口径。
    explicit_rich = "allowRichContent" in opts
    wants_rich = bool(opts.get("allowRichContent", False)) if explicit_rich else False
    replace_rich = bool(opts.get("allowReplaceRichContent", False)) and explicit_rich and wants_rich
    wants_rewrite_title = bool(opts.get("allowRewriteTitle", False))
    wants_rewrite_description = bool(opts.get("allowRewriteDescription", False))
    preview = content_score.preview_products(session, ids, include_status=include_status)
    cards = list(preview.get("items") or [])
    missing = [str(pid) for pid in (preview.get("missingIds") or [])]
    card_ids = [str(card.get("productId") or "") for card in cards]
    products_by_id: dict[str, dict[str, Any]] = {}
    if card_ids:
        rows = session.scalars(select(Product).where(Product.id.in_(card_ids))).all()
        products_by_id = {row.id: catalog_service._product_to_dict(row) for row in rows}

    items: list[dict[str, Any]] = []
    missing_after_fetch: list[str] = []
    for card in cards:
        pid = str(card.get("productId") or "")
        product = products_by_id.get(pid)
        if product is None:
            missing_after_fetch.append(pid)
            continue
        items.append(
            _build_plan_item(
                card,
                product,
                modules=module_set,
                allow_ai=allow_ai,
                wants_rewrite_title=wants_rewrite_title,
                wants_rewrite_description=wants_rewrite_description,
                explicit_rich=explicit_rich,
                wants_rich=wants_rich,
                replace_rich=replace_rich,
            )
        )
    missing.extend(pid for pid in missing_after_fetch if pid not in missing)

    runnable_items = [item for item in items if not item["skipped"]]
    expected_gain = round(sum(float(item["plannedGain"] or 0.0) for item in runnable_items), 1)
    reason = "" if runnable_items else _empty_reason(items, missing)
    return {
        "dryRun": True,
        "started": False,
        "jobId": None,
        "job": None,
        "reason": reason,
        "total": len(items),
        "runnable": len(runnable_items),
        "skippedCount": len(items) - len(runnable_items),
        "blockedCount": sum(len(item["blocked"]) for item in items),
        "optionalAttributeCount": sum(len(item.get("optionalAttributes") or []) for item in items),
        "expectedGain": expected_gain,
        "officialScoring": False,
        "note": SCORING_NOTE,
        "modules": sorted(module_set),
        "items": items,
        "missingIds": missing,
        "previewVersion": preview.get("previewVersion") or content_score.PREVIEW_VERSION,
        "richTemplates": rich_templates,
        "selectedRichTemplate": selected_template,
        "recheck": None,
    }


def create_score_optimize_job(
    session: Session,
    product_ids: list[str],
    *,
    modules: list[str] | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a durable score-optimize job for runnable products; never auto-applies."""
    opts = options if isinstance(options, dict) else {}
    allow_ai = bool(opts.get("allowAi", True))
    plan = plan_products(
        session, product_ids, modules=modules, allow_ai=allow_ai, include_status=True, options=opts
    )
    if plan["runnable"] == 0:
        return {
            **plan,
            "dryRun": False,
            "started": False,
            "reason": plan["reason"] or _empty_reason(plan["items"], plan["missingIds"]),
        }
    valid_ids = [item["productId"] for item in plan["items"] if item["productId"]]
    selected_template = plan.get("selectedRichTemplate") or enrichment_templates.default_snapshot()
    base_options = {
        "allowRewriteTitle": bool(opts.get("allowRewriteTitle", False)),
        "allowRewriteDescription": bool(opts.get("allowRewriteDescription", False)),
        "allowRichContent": bool(opts.get("allowRichContent", False)),
        "allowReplaceRichContent": bool(opts.get("allowReplaceRichContent", False))
        and bool(opts.get("allowRichContent", False)),
        "richTemplateId": selected_template.get("id") or enrichment_templates.DEFAULT_TEMPLATE_ID,
        "richTemplate": selected_template,
        "allowAi": allow_ai,
        "optimizeTitle": False,
        "optimizeDescription": False,
        "optimizeHashtags": False,
        "optimizeAttributes": False,
    }
    job = enrichment_jobs.create_job(
        valid_ids,
        base_options,
        mode="score_optimize",
        item_plans=plan["items"],
        expected_gain=plan["expectedGain"],
        note=SCORING_NOTE,
    )
    return {
        **plan,
        "dryRun": False,
        "started": True,
        "jobId": job["id"],
        "job": job,
        "reason": "",
        "recheck": {
            "endpoint": f"/api/catalog/enrichment/jobs/{job['id']}/recheck",
            "productIds": [item["productId"] for item in plan["items"] if not item["skipped"]],
        },
    }


def _before_lookup(before: Any, product_id: str) -> float | None:
    if before is None:
        return None
    if isinstance(before, dict):
        value = before.get(product_id)
        if value is None:
            value = before.get(str(product_id))
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None
    if isinstance(before, list):
        for row in before:
            if not isinstance(row, dict):
                continue
            if str(row.get("productId") or row.get("id") or "") != str(product_id):
                continue
            value = row.get("before", row.get("scoreBefore", row.get("score")))
            if value is not None:
                try:
                    return float(value)
                except (TypeError, ValueError):
                    return None
    return None


def _suggestion_module(suggestion: dict[str, Any]) -> str:
    key = str(suggestion.get("key") or "")
    if key.startswith("attribute:"):
        return "other_attributes"
    return "text"


def _by_module(
    session: Session,
    product: dict[str, Any],
    suggestions: list[dict[str, Any]],
    *,
    fresh_before: float,
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]],
) -> dict[str, float]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for suggestion in suggestions:
        if not isinstance(suggestion, dict) or not suggestion.get("key"):
            continue
        grouped.setdefault(_suggestion_module(suggestion), []).append(suggestion)
    result: dict[str, float] = {}
    for module, rows in grouped.items():
        sim = enrichment_service.simulate_applied_score(
            session, product, rows, schema_cache=schema_cache
        )
        result[module] = round(float(sim["scoreAfterEstimate"]) - fresh_before, 1)
    return result


def recheck_job(
    session: Session,
    job_id: str,
    *,
    before: Any = None,
) -> dict[str, Any]:
    """Recompute current/projected score for a completed/interrupted job's items."""
    key = str(job_id or "")
    job = session.get(CatalogEnrichmentJob, key)
    if not job:
        raise enrichment_service.EnrichmentError(
            "任务不存在", status_code=404, code="job_not_found"
        )
    if job.status in enrichment_jobs.ACTIVE_STATUSES:
        if enrichment_jobs.is_job_active(key):
            raise enrichment_service.EnrichmentError(
                "任务尚未完成，无法复核评分", status_code=409, code="job_running"
            )
        # 服务重启后遗留的活动状态：先如实核对为中断，再允许复核
        enrichment_jobs._mark_interrupted_row(session, job)
        session.flush()
    items = enrichment_jobs._load_items(session, key)
    schema_cache: dict[tuple[int, int], list[dict[str, Any]]] = {}
    results: list[dict[str, Any]] = []
    for item in items:
        pid = str(item.product_id)
        override = _before_lookup(before, pid)
        product = catalog_service.find_by_id(session, pid)
        if product is None:
            results.append({
                "productId": pid,
                "status": "missing",
                "before": override if override is not None else item.score_before,
                "current": None,
                "after": None,
                "delta": 0.0,
                "changed": False,
                "byModule": {},
                "scoreBefore": override if override is not None else item.score_before,
                "scoreAfterEstimate": None,
                "estimatedGain": 0.0,
                "reason": "商品不存在或已被删除",
            })
            continue
        suggestions = [
            row for row in (item.suggestions or [])
            if isinstance(row, dict) and row.get("key") and "value" in row
        ]
        fresh = enrichment_service.simulate_applied_score(
            session, product, suggestions, schema_cache=schema_cache
        )
        fresh_before = float(fresh["scoreBefore"])
        after = float(fresh["scoreAfterEstimate"])
        baseline = (
            override
            if override is not None
            else float(item.score_before)
            if item.score_before is not None
            else fresh_before
        )
        delta = round(after - baseline, 1)
        changed = round(abs(fresh_before - baseline), 1) > 0
        gain = round(max(0.0, delta), 1)
        item.score_before = baseline
        item.score_after_estimate = after
        item.estimated_gain = gain
        results.append({
            "productId": pid,
            "status": item.status,
            "before": baseline,
            "current": fresh_before,
            "after": after,
            "delta": delta,
            "changed": changed,
            "byModule": _by_module(
                session,
                product,
                suggestions,
                fresh_before=fresh_before,
                schema_cache=schema_cache,
            ),
            "scoreBefore": baseline,
            "scoreAfterEstimate": after,
            "estimatedGain": gain,
        })
    session.flush()
    return {
        "jobId": key,
        "items": results,
        "officialScoring": False,
        "note": SCORING_NOTE,
        "recheckedAt": _now_iso(),
    }
