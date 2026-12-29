"""GeekOzon ERP 新底盘入口：registry 驱动的模块化单体。

与旧 Flask（backend/app.py，端口 5000）并行运行，互不影响。
"""
from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .core.config import APP_VERSION, FRONTEND_DIST_DIR, UPLOAD_DIR
from .core.database import session_scope
from .core.jobs import jobs
from .capabilities.bootstrap import bootstrap_capabilities
from .modules.registry import get_modules

# 能力层（生图 / 文案 / 卖家精灵）显式白名单注册：可在系统状态页查看真实健康探测。
bootstrap_capabilities()

app = FastAPI(title="GeekOzon ERP", version=APP_VERSION)
modules = get_modules()
for module in modules:
    jobs.register_executor(module.key, module.worker_count)
    app.include_router(module.router)

# 独立单线程队列：大批量采集箱导入和买家详情补全不占住 API 请求线程。
jobs.register_executor("selection", max_workers=1)


@app.on_event("startup")
def _reconcile_shared_switch_queue() -> None:
    """核对上一进程遗留的共享账号批量切店队列状态。

    队列状态保存在进程内存里，进程退出即丢失；若不处理，界面会一直显示
    「运行中」并允许点停止，而对一个已经不存在的队列操作。这里在启动时
    把遗留的 pending/switching 项如实标记为中断。
    """
    try:
        from .modules.store.switch_queue import switch_queue

        result = switch_queue.reconcile_after_restart()
        if result.get("changed"):
            print(f"[共享切店队列] ERP 重启核对：{result.get('interrupted', 0)} 家店铺未处理完成")
    except Exception as exc:  # noqa: BLE001 - 启动核对失败不应阻断服务
        print(f"[共享切店队列] 启动核对失败: {exc}")


@app.on_event("startup")
def _reconcile_content_optimizer_batches() -> None:
    """Mark durable optimization work interrupted after a process restart."""
    try:
        from sqlalchemy.orm import sessionmaker
        from .core.database import engine
        from .modules.content_optimizer import batch
        from .shared.concurrency import format_limits

        factory = sessionmaker(bind=engine(), expire_on_commit=False)
        count = batch.mark_interrupted(factory)
        if count:
            print(f"[内容优化] ERP 重启核对：{count} 个商品任务标记为中断")
        try:
            locks = batch.cleanup_product_locks(factory)
            if locks:
                print(f"[内容优化] 已清理遗留商品锁 {locks} 条")
        except Exception as exc:  # noqa: BLE001 - old DBs may not have lock table yet
            print(f"[内容优化] 遗留商品锁清理跳过: {exc}")
        print(f"[内容优化] 批量并行限额：{format_limits()}；部署约束：保持单 API 进程（多进程启动核对会互相中断任务）")
    except Exception as exc:  # noqa: BLE001 - old DBs may not have migration yet
        print(f"[内容优化] 启动核对跳过: {exc}")


@app.on_event("shutdown")
def _shutdown_content_optimizer_runner() -> None:
    try:
        from .modules.content_optimizer.batch_runner import shutdown_batch_runner

        shutdown_batch_runner(wait=True)
    except Exception as exc:  # noqa: BLE001 - shutdown best effort
        print(f"[内容优化] 并行调度器关闭跳过: {exc}")


@app.on_event("startup")
def _start_content_score_sync_poller() -> None:
    """Persistent expected-score readback daemon: catch up after restart, then scan due tasks."""
    import threading
    import time

    def _loop() -> None:
        try:
            from .modules.content_optimizer import score_sync

            with session_scope() as session:
                recovered = score_sync.recover_checking(session)
            if recovered:
                print(f"[评分同步] 启动恢复：{recovered} 条遗留 checking 任务回退 pending")
        except Exception as exc:  # noqa: BLE001 - old DBs may not have the migration yet
            print(f"[评分同步] 启动恢复跳过: {exc}")
        # Short delay so startup still catches due tasks almost immediately.
        time.sleep(3)
        while True:
            try:
                from .modules.content_optimizer import score_sync

                with session_scope() as session:
                    score_sync.run_due(session)
                interval = score_sync.poll_interval_seconds()
            except Exception as exc:  # noqa: BLE001 - daemon thread must survive single failures
                print(f"[评分同步] 本轮扫描失败: {exc}")
                interval = 30
            time.sleep(interval)

    threading.Thread(target=_loop, name="content-score-sync-poller", daemon=True).start()


@app.on_event("startup")
def _reconcile_online_sync_jobs() -> None:
    """Mark durable online sync jobs left active by a process restart as interrupted."""
    try:
        from sqlalchemy.orm import sessionmaker
        from .core.database import engine
        from .modules.online_products import sync_jobs

        factory = sessionmaker(bind=engine(), expire_on_commit=False)
        count = sync_jobs.mark_interrupted(factory)
        if count:
            print(f"[在线商品同步] ERP 重启核对：{count} 个后台同步任务标记为中断")
    except Exception as exc:  # noqa: BLE001 - old DBs may not have migration yet
        print(f"[在线商品同步] 启动核对跳过: {exc}")


@app.on_event("startup")
def _reconcile_store_metrics_jobs() -> None:
    """Mark durable store metrics refresh jobs left active by a restart as interrupted."""
    try:
        from sqlalchemy.orm import sessionmaker
        from .core.database import engine
        from .modules.store import metrics_jobs

        factory = sessionmaker(bind=engine(), expire_on_commit=False)
        count = metrics_jobs.mark_interrupted(factory)
        if count:
            print(f"[店铺指标刷新] ERP 重启核对：{count} 个后台刷新任务标记为中断")
    except Exception as exc:  # noqa: BLE001 - old DBs may not have migration yet
        print(f"[店铺指标刷新] 启动核对跳过: {exc}")


@app.on_event("startup")
def _reconcile_patrol_jobs() -> None:
    try:
        from .core.database import session_factory
        from .modules.patrol import jobs

        count = jobs.mark_interrupted(session_factory())
        if count:
            print(f"[巡查跟卖] ERP 重启核对：{count} 个任务标记为中断")
    except Exception as exc:  # 升级前的数据库可能尚无巡查表
        print(f"[巡查跟卖] 启动核对跳过：{type(exc).__name__}")


@app.on_event("startup")
def _reconcile_catalog_enrichment_jobs() -> None:
    """Mark durable collect-box enrichment jobs left active by a restart as interrupted."""
    try:
        from sqlalchemy.orm import sessionmaker
        from .core.database import engine
        from .modules.catalog import enrichment_jobs

        factory = sessionmaker(bind=engine(), expire_on_commit=False)
        count = enrichment_jobs.mark_interrupted(factory)
        if count:
            print(f"[采集箱丰富信息] ERP 重启核对：{count} 个任务标记为中断，可重试继续")
    except Exception as exc:  # noqa: BLE001 - old DBs may not have migration yet
        print(f"[采集箱丰富信息] 启动核对跳过: {exc}")


@app.on_event("startup")
def _reconcile_catalog_category_sync_jobs() -> None:
    """Mark durable collect-box category sync jobs left active by a restart as interrupted."""
    try:
        from sqlalchemy.orm import sessionmaker
        from .core.database import engine
        from .modules.catalog import category_sync_jobs

        factory = sessionmaker(bind=engine(), expire_on_commit=False)
        count = category_sync_jobs.mark_interrupted(factory)
        if count:
            print(f"[采集箱类目同步] ERP 重启核对：{count} 个任务标记为中断，下次进入采集箱或手动重试继续")
    except Exception as exc:  # noqa: BLE001 - old DBs may not have migration yet
        print(f"[采集箱类目同步] 启动核对跳过: {exc}")


@app.on_event("startup")
def _start_publish_poller() -> None:
    """后台定时轮询处理中的发布任务。

    老版 Flask 有 60 秒轮询线程（app.py:1073），新版此前缺失，导致任务提交后
    若无人点「刷新状态」就永远停在 processing；重启后更是无人认领。这里补回。
    """
    import threading
    import time

    def _loop() -> None:
        # 启动后先等一会，避开冷启动阶段的其它初始化
        time.sleep(30)
        while True:
            try:
                from .modules.publish import service as publish_service

                with session_scope() as session:
                    publish_service.refresh_processing_tasks(session, limit=100)
            except Exception as exc:  # noqa: BLE001 - 轮询线程不能因单次失败退出
                print(f"[发布轮询] 本轮刷新失败: {exc}")
            time.sleep(60)

    threading.Thread(target=_loop, name="publish-poller", daemon=True).start()


@app.on_event("startup")
def _start_ck_keeper_poller() -> None:
    """后台定时静默检查 Ozon 卖家 CK 保活池中到达续约期的店铺（按 75 分钟周期主动续期）。"""
    import threading
    import time

    def _loop() -> None:
        time.sleep(45)
        while True:
            try:
                from .modules.store.keeper import keeper
                keeper.check_due_shops_sync(limit=5)
            except Exception as exc:  # noqa: BLE001
                print(f"[CK保活守护] 本轮扫描失败: {exc}")
            time.sleep(60)

    threading.Thread(target=_loop, name="ozon-ck-keeper", daemon=True).start()

# 浏览器扩展（MV3）与本地开发前端均从不同 origin 直连，沿用旧后端的全放行策略
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 商品图托管目录（发布转存后的图片，Ozon 需可访问）
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

if (FRONTEND_DIST_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST_DIR / "assets"), name="vue-assets")


@app.middleware("http")
async def disable_frontend_cache(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith(("/assets/", "/legacy/")):
        # /legacy/* 是老版采集/编辑器脚本，随前端构建更新；若被浏览器缓存，
        # 重建后用户仍会跑旧逻辑（曾导致编辑弹窗修复不生效），这里统一禁用缓存。
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/modules")
def list_modules() -> dict[str, object]:
    return {"modules": [module.public_info() for module in modules]}


@app.get("/api/v1/capabilities")
def list_api_capabilities(probe: bool = True) -> dict[str, object]:
    """统一能力清单：从 registry 自动发现所有模块及其 API 操作。

    供外部系统 / agent / n8n 等发现能力，无需在入口写任何模块特判。

    ``capabilities`` / ``capability_summary`` 是真实能力与其**实际健康探测
    结果**（架构规划 Phase 1 验收第 1 条：未实现或未配置的能力必须如实标记，
    不能以静态描述推断为运行正常）。外部调用方在编排前应先看 health.state，
    不要假定 ``ready``。

    传 ``?probe=false`` 可跳过健康探测，只取静态元数据（探测会真实调用下游，
    高频轮询时用它避免给外部服务造成压力）。
    """
    from .capabilities.registry import capability_catalog, capability_summary

    catalog = capability_catalog(probe=probe)
    return {
        "api_version": "v1",
        "scope": "local",
        "authentication": "not_configured",
        "modules": [module.api_info() for module in modules],
        "capabilities": catalog,
        "capability_summary": capability_summary(catalog),
    }


@app.get("/api/jobs")
def list_jobs() -> dict[str, object]:
    return {"jobs": jobs.list()}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, object]:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@app.get("/{frontend_path:path}")
def index(frontend_path: str) -> FileResponse:
    index_file = FRONTEND_DIST_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(
            status_code=404, detail="前端未构建：请先在 frontend-vue 目录执行 npm run build"
        )
    candidate = FRONTEND_DIST_DIR / frontend_path
    if frontend_path and candidate.is_file() and candidate.is_relative_to(FRONTEND_DIST_DIR):
        return FileResponse(candidate)
    # 入口 HTML 不缓存：前端重新构建后普通刷新（F5）即可拿到新的 assets 指纹，
    # 否则浏览器会继续用旧 bundle，界面看起来像没更新。
    return FileResponse(index_file, headers={"Cache-Control": "no-store, must-revalidate"})
