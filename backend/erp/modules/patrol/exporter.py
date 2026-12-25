"""巡查商品导出：CSV（UTF-8 BOM）为主，xlsx 可选且缺依赖回退 CSV。"""
from __future__ import annotations

import csv
import io
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select

from ...core import config as core_config
from . import audit, service
from .models import PatrolMonitorTask, PatrolProduct

STATUS_LABELS = {
    "IN_SALE": "销售中",
    "TO_SUPPLY": "准备销售",
    "VALIDATION_STATE_FAIL": "不出售",
    "PARTIAL_APPROVED": "可修改",
    "REMOVED_FROM_SALE": "商品已下架",
    "ARCHIVED": "档案",
    "MANUAL_ARCHIVED": "自动归档",
}
PATROL_STATUS_LABELS = {"0": "未巡查", "1": "巡查中", "2": "完成"}
PATROL_STAOS_LABELS = {"0": "未知", "1": "未被跟", "2": "被跟"}
CARE_LABELS = {"1": "已加入", "0": "未加入"}
PSD_STATUS_LABELS = {1: "已上传", 2: "生成失败"}

EXPORT_COLUMNS = [
    ("店铺", "shopName"),
    ("商品名称", "name"),
    ("商品图片", "image"),
    ("SKU", "sku"),
    ("货号", "offerId"),
    ("商品ID", "productId"),
    ("型号", "xh"),
    ("颜色", "color"),
    ("商品状态", "filter"),
    ("小黑盒", "careStatus"),
    ("巡查状态", "patrolStatus"),
    ("被跟状态", "patrolStaos"),
    ("跟卖数量", "patrolNumber"),
    ("跟卖最低价", "patrolMin"),
    ("跟卖最高价", "patrolMax"),
    ("会员价", "cardPrice"),
    ("售价", "sprice"),
    ("原价", "originalPrice"),
    ("当前售价", "price"),
    ("折扣前价格", "oldPrice"),
    ("最低价", "minPrice"),
    ("币种", "currencyCode"),
    ("PSD OSS 地址", "psdOssUrl"),
    ("PSD 磁盘地址", "psdDiskUrl"),
    ("PSD 状态", "psdStatus"),
    ("PSD 错误", "psdErrorMsg"),
    ("最近巡查时间", "createdPatrol"),
]


def _text(value):
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def _row_values(row, shops):
    shop = shops.get(row.store_pk, {})
    return {
        "shopName": row.shop_name or shop.get("keyName") or _text(row.store_pk),
        "name": row.name,
        "image": row.image,
        "sku": row.sku,
        "offerId": row.offer_id,
        "productId": row.product_id,
        "xh": row.xh,
        "color": row.color,
        "filter": STATUS_LABELS.get(row.filter, row.filter),
        "careStatus": CARE_LABELS.get(row.care_status, row.care_status),
        "patrolStatus": PATROL_STATUS_LABELS.get(row.patrol_status, row.patrol_status),
        "patrolStaos": PATROL_STAOS_LABELS.get(row.patrol_staos, row.patrol_staos),
        "patrolNumber": row.patrol_number,
        "patrolMin": row.patrol_min,
        "patrolMax": row.patrol_max,
        "cardPrice": row.card_price,
        "sprice": row.sprice,
        "originalPrice": row.original_price,
        "price": row.price,
        "oldPrice": row.old_price,
        "minPrice": row.min_price,
        "currencyCode": row.currency_code,
        "psdOssUrl": row.psd_oss_url,
        "psdDiskUrl": row.psd_disk_url,
        "psdStatus": PSD_STATUS_LABELS.get(row.psd_status, row.psd_status),
        "psdErrorMsg": row.psd_error_msg,
        "createdPatrol": row.created_patrol,
    }


def _select_rows(session, body):
    if body.scope == "selected":
        if not body.ids:
            raise HTTPException(422, "请选择要导出的商品")
        stmt = select(PatrolProduct).where(PatrolProduct.id.in_(body.ids)).order_by(PatrolProduct.id)
    elif body.query is not None:
        stmt = service.product_query(session, body.query)
    else:
        stmt = select(PatrolProduct).order_by(PatrolProduct.id.desc())
    return list(session.scalars(stmt))


def _csv_bytes(headers, rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def _xlsx_bytes(headers, rows):
    from openpyxl import Workbook  # 延迟导入，缺依赖时回退 CSV

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "CoSelling"
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def export(session, body):
    """生成导出文件并写入任务监控；返回 (content, filename, media_type, format)。"""
    products = _select_rows(session, body)
    shops = service.shops(session)
    headers = [label for label, _ in EXPORT_COLUMNS]
    values = [_row_values(row, shops) for row in products]
    rows = [[_text(item.get(key)) for _, key in EXPORT_COLUMNS] for item in values]

    fmt = body.format
    content = None
    if fmt == "xlsx":
        try:
            content = _xlsx_bytes(headers, rows)
        except ImportError:
            fmt = "csv"
    if content is None:
        content = _csv_bytes(headers, rows)

    stamp = int(time.time() * 1000)
    filename = f"CoSelling_{stamp}.{'xlsx' if fmt == 'xlsx' else 'csv'}"
    media_type = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if fmt == "xlsx" else "text/csv; charset=utf-8"
    )
    store_ids = {row.store_pk for row in products}
    shop_id = next(iter(store_ids)) if len(store_ids) == 1 else None
    shop_name = shops.get(shop_id, {}).get("keyName") if shop_id is not None else None

    task = PatrolMonitorTask(
        task_type="EXPORT_COSELLING", shop_id=shop_id, shop_name=shop_name, status=1,
        total_count=len(products), completed_count=len(products), outputs=[],
        request={"format": fmt},
    )
    session.add(task)
    session.flush()
    stored_name = None
    url = None
    try:
        directory = Path(core_config.PATROL_UPLOAD_DIR) / "exports"
        directory.mkdir(parents=True, exist_ok=True)
        stored_name = f"{uuid4().hex}.{'xlsx' if fmt == 'xlsx' else 'csv'}"
        (directory / stored_name).write_bytes(content)
        url = f"/api/patrol/monitor/tasks/{task.id}/download"
    except OSError:
        stored_name = None
    task.request = {"format": fmt, "storedName": stored_name}
    task.outputs = [{"name": filename, "url": url, "size": len(content)}]
    query = body.query.model_dump(mode="json", exclude_none=True) if body.query is not None else None
    audit.log(session, "export", {"scope": body.scope, "ids": body.ids, "query": query, "format": fmt}, {
        "taskId": task.task_id, "rows": len(products), "filename": filename, "size": len(content),
    })
    return content, filename, media_type, fmt


def export_file(session, task_id):
    """受控下载监控任务保存的导出文件；返回 (path, filename, media_type)。"""
    task = session.get(PatrolMonitorTask, task_id)
    if task is None or task.task_type != "EXPORT_COSELLING":
        raise HTTPException(404, "导出任务不存在")
    request_data = task.request if isinstance(task.request, dict) else {}
    stored_name = request_data.get("storedName")
    if not stored_name:
        raise HTTPException(404, "导出文件不存在")
    path = Path(core_config.PATROL_UPLOAD_DIR) / "exports" / Path(str(stored_name)).name
    if not path.is_file():
        raise HTTPException(404, "导出文件已失效，请重新导出")
    output = (task.outputs or [{}])[0] if task.outputs else {}
    name = output.get("name") or path.name
    fmt = request_data.get("format") or ("xlsx" if str(name).endswith(".xlsx") else "csv")
    media_type = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if fmt == "xlsx" else "text/csv; charset=utf-8"
    )
    return path, name, media_type
