"""商品池 API：采集箱、收藏、选品规则。

新接口使用 /api/products、/api/selection/*，保持旧前端字段名；
发布专用动作待 publish 模块迁入后接通，避免重复实现发布逻辑。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ...core.database import get_session
from . import (
    category_sync_jobs,
    content_score,
    enrichment_jobs,
    enrichment_service,
    enrichment_templates,
    score_optimize,
    service,
)

router = APIRouter(tags=["catalog"])


class CollectRequest(BaseModel):
    data: dict[str, Any]


class ProductUpdate(BaseModel):
    data: dict[str, Any]


class ProductBatchUpdate(BaseModel):
    ids: list[str]
    updates: dict[str, Any]


class ProductBatchDelete(BaseModel):
    ids: list[str]


class FavoriteToggle(BaseModel):
    sku: str
    productInfo: dict[str, Any] = Field(default_factory=dict)
    status: bool | None = None


class RuleCreate(BaseModel):
    name: str
    label: str = ""
    priority: int = 0
    cardColor: str = ""
    isAutoFavorite: bool = False
    isOpen: bool = False
    conditions: list[Any] | dict[str, Any] = Field(default_factory=list)


class ContentScoresRequest(BaseModel):
    productIds: list[str] = Field(default_factory=list)


class EnrichmentJobCreate(BaseModel):
    productIds: list[str] = Field(default_factory=list)
    options: dict[str, Any] = Field(default_factory=dict)


class ScoreOptimizeRequest(BaseModel):
    productIds: list[str] = Field(default_factory=list)
    modules: list[str] = Field(default_factory=list)
    dryRun: bool = True
    options: dict[str, Any] = Field(default_factory=dict)


class EnrichmentRecheckRequest(BaseModel):
    before: Any = None


class EnrichmentRetryRequest(BaseModel):
    includeSkipped: bool = False


class EnrichmentSelection(BaseModel):
    key: str
    value: Any = None


class EnrichmentApplyItem(BaseModel):
    productId: str
    baseHash: str = ""
    selections: list[EnrichmentSelection] = Field(default_factory=list)
    allowReplaceRichContent: bool = False


class EnrichmentApplyRequest(BaseModel):
    items: list[EnrichmentApplyItem] = Field(default_factory=list)


class CategorySyncEnsureRequest(BaseModel):
    productIds: list[str] = Field(default_factory=list)
    trigger: str = "collect_page"


class CategorySyncRematchRequest(BaseModel):
    productIds: list[str] = Field(default_factory=list)
    scope: str = "failed"


@router.get("/api/products", summary="商品池列表")
def list_products(
    page: int = Query(default=1, ge=1),
    # 采集页一次拉 200 条（collect.js:245），放宽上限避免大商品池被 422 截断
    pageSize: int = Query(default=50, le=5000),
    status: str = "",
    group: str = "",
    keyword: str = "",
    attributeStatus: str = "",
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    items, total = service.list_products(
        session,
        status=status,
        group=group,
        keyword=keyword,
        attribute_status=attributeStatus,
        page=page,
        page_size=pageSize,
    )
    return {"list": items, "total": total, "page": page, "pageSize": pageSize}


@router.get("/api/products/stats", summary="商品发布状态统计")
def product_stats(session: Session = Depends(get_session)) -> dict[str, Any]:
    stats = service.product_stats(session)
    return {"stats": stats, "total": sum(stats.values())}


@router.post("/api/products/collect", summary="接收采集商品并去重入库")
def collect_product(body: dict[str, Any], session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        product, existed = service.collect_product(session, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    service.attach_category_display(session, product)
    product["_isExisting"] = existed
    product["_wasPublished"] = bool(product.get("ozonProductId") or product.get("status") == "published")
    try:
        session.commit()
        category_sync_jobs.spawn_active_pending()
    except Exception:  # noqa: BLE001 - 后台同步启动失败不影响采集响应
        pass
    return product


# 静态收藏路径必须定义在 /api/products/{product_id} 之前，否则 FastAPI 会把
# "favorites" 当作 product_id 匹配，导致收藏列表永远到不了自己的处理器。
@router.post("/api/products/favorite/toggle", summary="收藏或取消收藏")
def toggle_favorite_early(body: FavoriteToggle, session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return service.toggle_favorite(session, body.sku, body.productInfo, body.status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/products/favorite/skus", summary="收藏 SKU 列表")
def favorite_skus_early(session: Session = Depends(get_session)) -> dict[str, Any]:
    skus = service.favorite_skus(session)
    return {"skus": skus, "total": len(skus)}


@router.get("/api/products/favorites", summary="收藏列表")
def favorites_early(
    page: int = Query(default=1, ge=1), pageSize: int = Query(default=10, le=100),
    keyword: str = "", autoFavorite: str = "", session: Session = Depends(get_session)
) -> dict[str, Any]:
    items, total = service.list_favorites(session, keyword=keyword, auto_favorite=autoFavorite, page=page, page_size=pageSize)
    return {"list": items, "total": total, "page": page, "pageSize": pageSize}


@router.delete("/api/products/favorites/{sku}", summary="取消收藏")
def delete_favorite_early(sku: str, session: Session = Depends(get_session)) -> dict[str, str]:
    if not service.delete_favorite(session, sku.strip()):
        raise HTTPException(status_code=404, detail="商品未收藏")
    return {"message": f"已取消收藏 SKU {sku}"}


@router.get("/api/products/{product_id}", summary="商品详情")
def get_product(product_id: str, session: Session = Depends(get_session)) -> dict[str, Any]:
    product = service.get_product_detail(session, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="商品不存在")
    return product


@router.put("/api/products/{product_id}", summary="更新商品")
def update_product(product_id: str, body: dict[str, Any], session: Session = Depends(get_session)) -> dict[str, Any]:
    if not body:
        raise HTTPException(status_code=400, detail="请求体不能为空")
    try:
        product = service.update_product(session, product_id, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not product:
        raise HTTPException(status_code=404, detail="商品不存在")
    service.attach_category_display(session, product)
    return product


@router.delete("/api/products/{product_id}", summary="删除商品")
def delete_product(product_id: str, session: Session = Depends(get_session)) -> dict[str, str]:
    if not service.delete_product(session, product_id):
        raise HTTPException(status_code=404, detail="商品不存在")
    return {"message": "删除成功"}


@router.post("/api/products/batch/delete", summary="批量删除商品")
def batch_delete_products(body: ProductBatchDelete, session: Session = Depends(get_session)) -> dict[str, Any]:
    if not body.ids:
        raise HTTPException(status_code=400, detail="请选择要删除的商品")
    deleted = service.batch_delete_products(session, body.ids)
    return {"deleted": deleted, "message": f"已删除 {deleted} 个商品"}


@router.post("/api/products/batch/update", summary="批量更新商品采集箱字段")
def batch_update_products(body: ProductBatchUpdate, session: Session = Depends(get_session)) -> dict[str, Any]:
    if not body.ids:
        raise HTTPException(status_code=400, detail="请选择要更新的商品")
    if not body.updates:
        raise HTTPException(status_code=400, detail="无更新内容")
    updated = service.batch_update_products(session, body.ids, body.updates)
    return {"updated": updated, "message": f"已更新 {updated} 个商品"}


@router.get("/api/products/{product_id}/publish-status", summary="商品发布状态")
def publish_status(product_id: str, session: Session = Depends(get_session)) -> dict[str, Any]:
    product = service.find_by_id(session, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="商品不存在")
    return {
        "productId": product["id"], "status": product.get("status", "unpublished"),
        "publishStatus": product.get("publishStatus"), "publishTaskId": product.get("publishTaskId"),
        "ozonProductId": product.get("ozonProductId"), "storeId": product.get("storeId"),
        "title": product.get("title", ""), "price": product.get("price", 0),
        "oldPrice": product.get("oldPrice"), "skuList": product.get("skuList") or [], "skus": product.get("skus") or [],
    }


@router.post("/api/products/{product_id}/prefill-attributes", summary="预填类目属性")
def prefill_attributes(product_id: str):
    raise HTTPException(status_code=501, detail="预填属性依赖 publish 属性引擎，publish 模块迁入后启用")


@router.put("/api/products/{product_id}/update-published", summary="更新已发布商品")
def update_published(product_id: str):
    raise HTTPException(status_code=501, detail="已发布商品的价格库存更新依赖 publish 模块，迁入后启用")


# ===== 收藏 =====


@router.post("/api/products/favorite/toggle", summary="收藏或取消收藏")
def toggle_favorite(body: FavoriteToggle, session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return service.toggle_favorite(session, body.sku, body.productInfo, body.status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/products/favorite/skus", summary="收藏 SKU 列表")
def favorite_skus(session: Session = Depends(get_session)) -> dict[str, Any]:
    skus = service.favorite_skus(session)
    return {"skus": skus, "total": len(skus)}


@router.get("/api/products/favorites", summary="收藏列表")
def favorites(
    page: int = Query(default=1, ge=1), pageSize: int = Query(default=10, le=100),
    keyword: str = "", autoFavorite: str = "", session: Session = Depends(get_session)
) -> dict[str, Any]:
    items, total = service.list_favorites(session, keyword=keyword, auto_favorite=autoFavorite, page=page, page_size=pageSize)
    return {"list": items, "total": total, "page": page, "pageSize": pageSize}


@router.delete("/api/products/favorites/{sku}", summary="取消收藏")
def delete_favorite(sku: str, session: Session = Depends(get_session)) -> dict[str, str]:
    if not service.delete_favorite(session, sku.strip()):
        raise HTTPException(status_code=404, detail="商品未收藏")
    return {"message": f"已取消收藏 SKU {sku}"}


# ===== 选品规则 =====


@router.get("/api/selection/rules", summary="选品规则列表")
def list_rules(
    keyword: str = "", isOpen: str = "", autoFavorite: str = "", session: Session = Depends(get_session)
) -> dict[str, Any]:
    items = service.list_rules(session, keyword=keyword, is_open=isOpen, auto_favorite=autoFavorite)
    return {"list": items, "total": len(items)}


@router.post("/api/selection/rules", summary="创建选品规则")
def create_rule(body: RuleCreate, session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return service.create_rule(session, body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/api/selection/rules/{rule_id}", summary="更新选品规则")
def update_rule(rule_id: int, body: dict[str, Any], session: Session = Depends(get_session)) -> dict[str, Any]:
    if not body:
        raise HTTPException(status_code=400, detail="请求体不能为空")
    try:
        rule = service.update_rule(session, rule_id, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not rule:
        raise HTTPException(status_code=404, detail="选品规则不存在")
    return rule


@router.delete("/api/selection/rules/{rule_id}", summary="删除选品规则")
def delete_rule(rule_id: int, session: Session = Depends(get_session)) -> dict[str, str]:
    if not service.delete_rule(session, rule_id):
        raise HTTPException(status_code=404, detail="选品规则不存在")
    return {"message": "删除成功"}


@router.post("/api/selection/rules/{rule_id}/toggle", summary="启用或禁用选品规则")
def toggle_rule(rule_id: int, body: dict[str, Any] | None = None, session: Session = Depends(get_session)) -> dict[str, Any]:
    is_open = (body or {}).get("isOpen") if body else None
    rule = service.toggle_rule(session, rule_id, is_open)
    if not rule:
        raise HTTPException(status_code=404, detail="选品规则不存在")
    return rule


# ===== 采集箱类目自动同步（P1-3 持久化 job + 页面/手动入口） =====


@router.post("/api/catalog/category-sync/ensure", summary="进入采集箱/刷新时确保类目同步任务")
def ensure_category_sync(body: CategorySyncEnsureRequest | None = None) -> dict[str, Any]:
    payload = body or CategorySyncEnsureRequest()
    trigger = str(payload.trigger or "collect_page").strip() or "collect_page"
    if trigger not in ("collect_page", "import", "selection", "manual"):
        trigger = "collect_page"
    return category_sync_jobs.ensure_job(
        trigger=trigger,
        product_ids=list(payload.productIds or []) or None,
        force=False,
        spawn=True,
    )


@router.get("/api/catalog/category-sync/status", summary="采集箱类目同步进度与商品统计")
def category_sync_status() -> dict[str, Any]:
    return category_sync_jobs.status_overview()


@router.get("/api/catalog/category-sync/jobs", summary="类目同步任务列表")
def list_category_sync_jobs(limit: int = Query(default=20, ge=1, le=100), activeOnly: bool = False) -> dict[str, Any]:
    return {
        "list": category_sync_jobs.list_jobs(limit=limit, active_only=activeOnly),
        "status": category_sync_jobs.status_overview(),
    }


@router.get("/api/catalog/category-sync/jobs/{job_id}", summary="类目同步任务详情与逐商品结果")
def get_category_sync_job(job_id: str) -> dict[str, Any]:
    job = category_sync_jobs.get_job(job_id, include_items=True)
    if not job:
        raise HTTPException(status_code=404, detail="类目同步任务不存在")
    return {"job": job, "status": category_sync_jobs.status_overview()}


@router.post("/api/catalog/category-sync/rematch", summary="手动重新匹配类目（单个/失败/待确认）")
def rematch_category_sync(body: CategorySyncRematchRequest | None = None) -> dict[str, Any]:
    payload = body or CategorySyncRematchRequest()
    scope = str(payload.scope or "failed").strip().lower() or "failed"
    if scope not in ("failed", "needs_review", "all", "pending"):
        scope = "failed"
    return category_sync_jobs.retry_scope(
        scope=scope,
        product_ids=list(payload.productIds or []) or None,
        trigger="manual",
    )


# ===== 采集箱内容评分预估（只读） =====


@router.post("/api/catalog/content-scores", summary="批量预估采集箱商品内容评分（只读）")
def content_scores(body: ContentScoresRequest, session: Session = Depends(get_session)) -> dict[str, Any]:
    ids = [str(pid).strip() for pid in body.productIds if str(pid or "").strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="productIds 不能为空")
    if len(ids) > content_score.MAX_PREVIEW_ITEMS:
        raise HTTPException(status_code=400, detail=f"单次最多查询 {content_score.MAX_PREVIEW_ITEMS} 个商品")
    return content_score.preview_products(session, ids)


@router.get("/api/catalog/content-scores/{product_id}", summary="单个采集箱商品内容评分预估（只读）")
def content_score_one(product_id: str, session: Session = Depends(get_session)) -> dict[str, Any]:
    result = content_score.preview_products(session, [product_id])
    if not result["items"]:
        raise HTTPException(status_code=404, detail="商品不存在")
    return result["items"][0]


# ===== 采集箱 AI 丰富信息（生成草稿 + 审核应用） =====


@router.post("/api/catalog/enrichment/jobs", summary="创建 AI 丰富信息后台任务")
def create_enrichment_job(body: EnrichmentJobCreate) -> dict[str, Any]:
    try:
        job = enrichment_jobs.create_job(body.productIds, body.options)
    except enrichment_service.EnrichmentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    enrichment_jobs.spawn_job_thread(job["id"])
    return {"jobId": job["id"], "job": job}


@router.get("/api/catalog/enrichment/jobs", summary="全局任务列表（采集箱 AI 任务摘要）")
def list_enrichment_jobs(
    limit: int = Query(
        default=enrichment_jobs.LIST_DEFAULT_LIMIT,
        ge=1,
        le=enrichment_jobs.LIST_MAX_LIMIT,
    ),
    activeOnly: bool = False,
    status: str = "",
) -> dict[str, Any]:
    try:
        return enrichment_jobs.list_jobs(
            limit=limit, active_only=activeOnly, status=status
        )
    except enrichment_service.EnrichmentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.get("/api/catalog/enrichment/jobs/{job_id}", summary="查询 AI 丰富信息任务进度与建议")
def get_enrichment_job(job_id: str) -> dict[str, Any]:
    job = enrichment_jobs.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在或服务重启后已丢失，请重新发起")
    return job


@router.post("/api/catalog/enrichment/jobs/{job_id}/retry", summary="重试 AI 丰富信息任务失败项")
def retry_enrichment_job(job_id: str, body: EnrichmentRetryRequest | None = None) -> dict[str, Any]:
    try:
        job = enrichment_jobs.retry_job(job_id, include_skipped=bool(body.includeSkipped) if body else False)
    except enrichment_service.EnrichmentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"jobId": job_id, "job": job}


@router.post("/api/catalog/enrichment/jobs/{job_id}/recheck", summary="复核评分缺口优化任务评分")
def recheck_enrichment_job(
    job_id: str,
    body: EnrichmentRecheckRequest | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        return score_optimize.recheck_job(session, job_id, before=body.before if body else None)
    except enrichment_service.EnrichmentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/api/catalog/score-optimize", summary="评分缺口一键优化（dryRun 计划或创建持久化任务）")
def score_optimize_create(
    body: ScoreOptimizeRequest, session: Session = Depends(get_session)
) -> dict[str, Any]:
    try:
        if body.dryRun:
            return score_optimize.plan_products(
                session, body.productIds, modules=body.modules, options=body.options
            )
        result = score_optimize.create_score_optimize_job(
            session, body.productIds, modules=body.modules, options=body.options
        )
    except enrichment_service.EnrichmentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if result.get("started") and result.get("jobId"):
        enrichment_jobs.spawn_job_thread(result["jobId"])
    return result


# ===== 采集箱副内容（richContent）生成模板（内置 + 自定义持久化） =====


def _template_http_error(exc: enrichment_templates.RichTemplateError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.get("/api/catalog/rich-templates", summary="副内容生成模板列表（内置+自定义）")
def list_rich_templates(session: Session = Depends(get_session)) -> dict[str, Any]:
    items = enrichment_templates.list_templates(session)
    return {
        "list": items,
        "total": len(items),
        "defaultId": enrichment_templates.DEFAULT_TEMPLATE_ID,
    }


@router.post("/api/catalog/rich-templates", summary="新建自定义副内容模板")
def create_rich_template(body: dict[str, Any], session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        template = enrichment_templates.create_template(session, body)
    except enrichment_templates.RichTemplateError as exc:
        raise _template_http_error(exc) from exc
    return {"template": template}


@router.post("/api/catalog/rich-templates/reset", summary="恢复默认副内容模板（清除自定义模板）")
def reset_rich_templates(session: Session = Depends(get_session)) -> dict[str, Any]:
    items = enrichment_templates.reset_templates(session)
    return {
        "list": items,
        "total": len(items),
        "defaultId": enrichment_templates.DEFAULT_TEMPLATE_ID,
    }


@router.get("/api/catalog/rich-templates/{template_id}", summary="副内容模板详情")
def get_rich_template(template_id: str, session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        template = enrichment_templates.get_template(session, template_id)
    except enrichment_templates.RichTemplateError as exc:
        raise _template_http_error(exc) from exc
    return {"template": template}


@router.put("/api/catalog/rich-templates/{template_id}", summary="编辑自定义副内容模板")
def update_rich_template(
    template_id: str, body: dict[str, Any], session: Session = Depends(get_session)
) -> dict[str, Any]:
    try:
        template = enrichment_templates.update_template(session, template_id, body)
    except enrichment_templates.RichTemplateError as exc:
        raise _template_http_error(exc) from exc
    return {"template": template}


@router.delete("/api/catalog/rich-templates/{template_id}", summary="删除自定义副内容模板")
def delete_rich_template(template_id: str, session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        enrichment_templates.delete_template(session, template_id)
    except enrichment_templates.RichTemplateError as exc:
        raise _template_http_error(exc) from exc
    return {"ok": True, "id": template_id}


@router.post("/api/catalog/enrichment/apply", summary="审核应用 AI 丰富信息建议到采集箱商品")
def apply_enrichment(body: EnrichmentApplyRequest, session: Session = Depends(get_session)) -> dict[str, Any]:
    if not body.items:
        raise HTTPException(status_code=400, detail="items 不能为空")
    items = [item.model_dump() for item in body.items]
    return enrichment_service.apply_batch(session, items)
