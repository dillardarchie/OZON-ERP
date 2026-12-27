"""巡查跟卖 API（/api/patrol）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from ...core.database import get_session
from . import exporter, jobs, kick, schemas, service, sync, writes

router = APIRouter(prefix="/api/patrol", tags=["patrol"])


def _idempotency_key(request: Request) -> str | None:
    key = (request.headers.get("idempotency-key") or request.headers.get("x-idempotency-key") or "").strip()
    return key or None


def _failure(status_code: int, message: str) -> JSONResponse:
    """业务失败：非 2xx 且保留可读中文；同时带 ok/message 便于程序消费。"""
    return JSONResponse(status_code=status_code, content={"ok": False, "message": message, "detail": message})


# ------------------------------ 基础数据 ------------------------------


@router.get("/shops", summary="店铺列表与 CK 绑定状态")
def list_shops(session: Session = Depends(get_session)):
    return {"items": list(service.shops(session).values())}


@router.get("/exchange-rate", summary="今日汇率（缺失返回 null）")
def exchange_rate(session: Session = Depends(get_session)):
    rate = service.exchange_rate(session)
    if not rate or float(rate) <= 0:
        return {"rubPerCny": None, "cnyPerRub": None}
    rub_per_cny = float(rate)
    return {"rubPerCny": round(1 / rub_per_cny, 6), "cnyPerRub": rub_per_cny}


# ------------------------------ 主表商品 ------------------------------


@router.get("/products", summary="巡查商品列表")
def list_products(query: schemas.ProductQuery = Depends(), session: Session = Depends(get_session)):
    stmt = service.product_query(session, query)
    result = service.page(session, stmt, query.page, query.pageSize, service.product_row)
    items = result["items"]
    result["lastId"] = items[-1]["id"] if items else None
    return result


@router.get("/products/counts", summary="状态页签计数")
def product_counts(shopId: int | None = Query(None, ge=1), session: Session = Depends(get_session)):
    return service.counts(session, shopId)


@router.get("/products/{item_id}", summary="巡查商品详情")
def product_detail(item_id: int, session: Session = Depends(get_session)):
    return service.detail(session, item_id)


@router.get("/products/{item_id}/offers", summary="当前跟卖报价明细")
def product_offers(item_id: int, session: Session = Depends(get_session)):
    return service.offers(session, item_id)


@router.put("/products/{item_id}/care-status", summary="单行小黑盒")
def set_care_status(item_id: int, body: schemas.Care, session: Session = Depends(get_session)):
    service.care_status(session, [item_id], body.careStatus)
    return {"ok": True, "careStatus": body.careStatus}


@router.post("/products/batch-care-status", summary="批量小黑盒")
def batch_care_status(body: schemas.BatchCare, session: Session = Depends(get_session)):
    return service.care_status(session, body.ids, body.careStatus)


@router.post("/products/price-info", summary="读取商品价格信息（只读）")
def price_info(body: schemas.PriceInfo, session: Session = Depends(get_session)):
    return service.price_info(session, body)


@router.post("/products/{item_id}/price", summary="修改商品价格")
def update_price(item_id: int, body: schemas.Price, request: Request,
                 session: Session = Depends(get_session)):
    result = writes.price(session, item_id, body, _idempotency_key(request))
    if not result.get("ok"):
        return _failure(400, result.get("message") or "价格修改失败")
    return {"ok": True, "message": result.get("message") or "价格修改成功"}


@router.post("/products/{item_id}/dispense", summary="摆脱跟卖")
def dispense(item_id: int, body: schemas.Write, request: Request,
             session: Session = Depends(get_session)):
    result = writes.dispense(session, item_id, body, _idempotency_key(request))
    if not result.get("ok"):
        return _failure(400, result.get("message") or "摆脱跟卖失败")
    return {"ok": True, "message": result.get("message") or "摆脱跟卖已提交"}


@router.post("/products/export", summary="导出被跟商品（CSV/xlsx）")
def export_products(body: schemas.Export, session: Session = Depends(get_session)):
    content, filename, media_type, _fmt = exporter.export(session, body)
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


# ------------------------------ 巡查任务 ------------------------------


@router.post("/runs", status_code=202, summary="创建巡查任务（ERP 独立浏览器查询）")
def create_run(body: schemas.Run, session: Session = Depends(get_session)):
    run_id = jobs.create_run(session, body)
    return {"runId": run_id, "jobId": run_id}


@router.get("/runs/{run_id}", summary="巡查任务进度")
def run_progress(run_id: str, session: Session = Depends(get_session)):
    return jobs.progress(session, run_id)


@router.post("/runs/{run_id}/cancel", summary="协作取消巡查任务")
def cancel_run(run_id: str, session: Session = Depends(get_session)):
    return jobs.cancel(session, run_id)


# ------------------------------ 加载数据 ------------------------------


@router.post("/products/load", status_code=202, summary="加载/同步本地在线商品")
def load_products(body: schemas.Load, session: Session = Depends(get_session)):
    return {"jobId": sync.start(session, body)}


@router.get("/load/{job_id}", summary="加载任务进度")
def load_progress(job_id: str, session: Session = Depends(get_session)):
    return sync.progress(session, job_id)


# ------------------------------ 踢跟卖 ------------------------------


@router.get("/kick/list", summary="踢跟卖清单")
def kick_list(page: int = Query(1, ge=1), pageSize: int = Query(10, ge=1, le=5000),
              shopId: int | None = Query(None, ge=1), session: Session = Depends(get_session)):
    return kick.list_items(session, page, pageSize, shopId)


@router.post("/kick/batch-add", summary="加入踢跟卖清单")
def kick_batch_add(body: schemas.KickAdd, session: Session = Depends(get_session)):
    return kick.add(session, body.productIds)


@router.post("/kick/batch-delete", summary="批量删除踢跟卖清单")
def kick_batch_delete(body: schemas.KickDelete, session: Session = Depends(get_session)):
    return kick.remove(session, body.ids)


@router.post("/kick/refresh-counts", summary="刷新跟卖数量")
def kick_refresh_counts(body: schemas.KickIds, session: Session = Depends(get_session)):
    return kick.refresh(session, body.ids)


@router.post("/kick/upload-psd", summary="上传 PSD 证明文件")
async def kick_upload_psd(
    file: list[UploadFile] = File(...),
    shopId: int = Form(..., gt=0),
    userShopId: int = Form(..., gt=0),
    productId: str | None = Form(None),
    session: Session = Depends(get_session),
):
    upload = file[0] if file else None
    if upload is None:
        raise HTTPException(400, "请选择要上传的 PSD 文件")
    filename = upload.filename or ""
    if not filename.lower().endswith(".psd"):
        raise HTTPException(400, "仅支持 .psd 文件")
    chunks = bytearray()
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > kick.PSD_MAX_BYTES:
            raise HTTPException(400, "文件超过 100MB，请压缩后再上传")
    return kick.upload_psd(
        session, filename=filename, content=bytes(chunks),
        mime=upload.content_type or "application/octet-stream",
        shop_id=shopId, user_shop_id=userShopId, product_id=productId,
    )


@router.get("/kick/config", summary="踢跟卖任务配置")
def kick_get_config(session: Session = Depends(get_session)):
    return {"config": kick.get_config(session)}


@router.put("/kick/config", summary="保存踢跟卖任务配置")
def kick_put_config(body: schemas.KickConfigBody, session: Session = Depends(get_session)):
    return kick.save_config(session, body.config)


@router.post("/kick/execute", summary="执行踢跟卖任务")
def kick_execute(body: schemas.Execute, request: Request, session: Session = Depends(get_session)):
    return kick.execute(session, body, _idempotency_key(request))


@router.get("/kick/execute/progress", summary="踢跟卖执行进度")
def kick_progress(since: int = Query(0, ge=0), session: Session = Depends(get_session)):
    return kick.progress(session, since)


@router.get("/kick/records", summary="踢跟卖历史记录")
def kick_records(page: int = Query(1, ge=1), pageSize: int = Query(10, ge=1, le=5000),
                 shopId: int | None = Query(None, ge=1), mySku: str | None = None,
                 competitorSku: str | None = None, session: Session = Depends(get_session)):
    return kick.records(session, page, pageSize, shopId, mySku, competitorSku)


@router.delete("/kick/{kick_id}", summary="删除踢跟卖清单记录")
def kick_delete(kick_id: int, session: Session = Depends(get_session)):
    return kick.remove(session, [kick_id], single=True)


@router.get("/files/{file_id}/download", summary="受控下载 PSD 文件")
def download_psd(file_id: str, session: Session = Depends(get_session)):
    path, filename, mime = kick.get_file(session, file_id)
    return FileResponse(path, filename=filename, media_type=mime or "application/octet-stream")


# ------------------------------ 任务监控 ------------------------------


@router.get("/monitor/tasks", summary="任务监控列表")
def monitor_tasks(
    pageNum: int = Query(1, ge=1),
    pageSize: int = Query(5, ge=1, le=100),
    taskTypes: list[str] | None = Query(None),
    status: str | None = Query(None),
    session: Session = Depends(get_session),
):
    status_value = None
    if status not in (None, ""):
        try:
            status_value = int(status)
        except ValueError:
            raise HTTPException(422, "status 必须为 0、1 或 3") from None
        if status_value not in (0, 1, 3):
            raise HTTPException(422, "status 必须为 0、1 或 3")
    return service.monitor_tasks(session, pageNum, pageSize, taskTypes, status_value)


@router.get("/monitor/running/count", summary="运行中任务数量")
def monitor_running_count(taskTypes: list[str] | None = Query(None), session: Session = Depends(get_session)):
    return {"count": service.monitor_running_count(session, taskTypes)}


@router.get("/monitor/tasks/{task_id}/download", summary="下载导出任务文件")
def monitor_download(task_id: int, session: Session = Depends(get_session)):
    path, filename, media_type = exporter.export_file(session, task_id)
    return FileResponse(path, filename=filename, media_type=media_type)


@router.delete("/monitor/tasks/{task_id}", summary="删除监控任务")
def monitor_delete(task_id: int, session: Session = Depends(get_session)):
    return service.delete_monitor_task(session, task_id)


# ------------------------------ 操作日志 ------------------------------


@router.get("/operation-logs", summary="操作日志（脱敏）")
def operation_logs(page: int = Query(1, ge=1), pageSize: int = Query(10, ge=1, le=500),
                   action: str | None = None, session: Session = Depends(get_session)):
    return service.operation_logs(session, page, pageSize, action)
