from decimal import Decimal
import hashlib
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, select

from ...core import config as core_config
from . import audit, jobs, schemas, service
from .models import (
    PatrolKickItem, PatrolKickRecord, PatrolKickRun, PatrolProduct, PatrolPsdFile, PatrolSetting, new_id,
)

PSD_MAX_BYTES = 104857600
KICK_CONFIG_KEY = "kick_config"
DEFAULT_KICK_CONFIG = {
    "cond1": False, "cond2": True, "cond3": True, "appeal": "notMine", "text": "", "psd": True,
}


def _upload_dir(*parts):
    directory = Path(core_config.PATROL_UPLOAD_DIR).joinpath(*parts)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def list_items(session, page, size, shop_id):
    stmt = select(PatrolKickItem).order_by(PatrolKickItem.id.desc())
    if shop_id:
        stmt = stmt.where(PatrolKickItem.shop_id == shop_id)
    def serialize(row):
        data = service.fields(row, service.COMMON)
        data["shopId"] = row.shop_id
        data["userShopId"] = row.user_shop_id
        return data
    return service.page_result(session, stmt, page, size, serialize)


def get_config(session):
    row = session.get(PatrolSetting, KICK_CONFIG_KEY)
    config = dict(DEFAULT_KICK_CONFIG)
    if row and isinstance(row.value, dict):
        for key in config:
            if key in row.value:
                config[key] = row.value[key]
    return config


def save_config(session, config: schemas.KickConfig):
    value = config.model_dump()
    row = session.get(PatrolSetting, KICK_CONFIG_KEY)
    if row is None:
        session.add(PatrolSetting(key=KICK_CONFIG_KEY, value=value))
    else:
        row.value = value
    audit.log(session, "kick-config", value, {"saved": True})
    return {"ok": True, "config": value}


def upload_psd(session, *, filename, content, mime, shop_id, user_shop_id, product_id=None):
    name = Path(str(filename or "")).name.strip()
    if not name.lower().endswith(".psd"):
        raise HTTPException(400, "仅支持 .psd 文件")
    if len(content) > PSD_MAX_BYTES:
        raise HTTPException(400, "文件超过 100MB，请压缩后再上传")
    if not content:
        raise HTTPException(400, "PSD 文件内容为空")
    product = session.get(PatrolProduct, user_shop_id)
    if product is None:
        raise HTTPException(404, "巡查商品不存在，无法上传 PSD")
    if product.store_pk != shop_id:
        raise HTTPException(400, "店铺与商品不匹配，无法上传 PSD")
    file_id = new_id()
    stored_name = f"{uuid4().hex}.psd"
    try:
        (_upload_dir() / stored_name).write_bytes(content)
    except OSError:
        raise HTTPException(500, "PSD 文件保存失败，请稍后重试") from None
    url = f"/api/patrol/files/{file_id}/download"
    session.add(PatrolPsdFile(
        id=file_id, filename=name, stored_name=stored_name,
        mime=mime or "application/octet-stream", size=len(content),
        sha256=hashlib.sha256(content).hexdigest(), shop_id=shop_id,
        user_shop_id=user_shop_id, product_id=product_id or product.product_id, url=url,
    ))
    item = session.scalar(select(PatrolKickItem).where(
        PatrolKickItem.shop_id == shop_id, PatrolKickItem.user_shop_id == user_shop_id,
    ))
    if item is not None:
        item.psd_disk_url, item.psd_status, item.psd_error_msg = url, 1, None
    product.psd_disk_url, product.psd_status, product.psd_error_msg = url, 1, None
    audit.log(session, "upload-psd", {
        "shopId": shop_id, "userShopId": user_shop_id,
        "productId": product_id or product.product_id, "filename": name, "size": len(content),
    }, {"fileId": file_id, "psdDiskUrl": url})
    return {"psdDiskUrl": url, "psdOssUrl": None, "status": 1, "message": "上传成功"}


def get_file(session, file_id):
    row = session.get(PatrolPsdFile, file_id)
    if row is None:
        raise HTTPException(404, "文件不存在")
    path = Path(core_config.PATROL_UPLOAD_DIR) / row.stored_name
    if not path.is_file():
        raise HTTPException(404, "文件已不存在")
    return path, row.filename, row.mime


def add(session, ids):
    products = {p.id: p for p in session.scalars(select(PatrolProduct).where(PatrolProduct.id.in_(ids))
                                                 .order_by(PatrolProduct.id).with_for_update())}
    seen = set(session.scalars(select(PatrolKickItem.user_shop_id).where(PatrolKickItem.user_shop_id.in_(ids))))
    result = {"added": 0, "duplicates": 0, "skipped": 0}
    for pk in ids:
        row = products.get(pk)
        if not row or row.filter != "IN_SALE":
            result["skipped"] += 1
        elif pk in seen:
            result["duplicates"] += 1
        else:
            seen.add(pk)
            copy = {k: getattr(row, k) for k in service.COMMON.split() if k != "id"}
            session.add(PatrolKickItem(**copy, shop_id=row.store_pk, user_shop_id=pk))
            result["added"] += 1
    audit.log(session, "kick-add", {"ids": ids}, result)
    return result


def remove(session, ids, single=False):
    count = session.execute(delete(PatrolKickItem).where(PatrolKickItem.id.in_(ids))).rowcount
    if single and not count:
        raise HTTPException(404, "清单记录不存在")
    result = {"ok": True} if single else {"deleted": count}
    audit.log(session, "kick-delete", {"ids": ids}, result)
    return result


def refresh(session, ids):
    stmt = select(PatrolKickItem, PatrolProduct.patrol_number).join(
        PatrolProduct, PatrolProduct.id == PatrolKickItem.user_shop_id).where(PatrolKickItem.id.in_(ids))
    counts = {}
    for row, number in session.execute(stmt.with_for_update()):
        row.patrol_number = counts[row.id] = number
    result = {"items": [{"id": pk, "ok": pk in counts, "patrolNumber": counts.get(pk)} for pk in ids]}
    audit.log(session, "kick-refresh", {"ids": ids}, result,
              status="success" if all(i["ok"] for i in result["items"]) else "incomplete")
    return result


def _check(row, shops):
    if row.patrol_number is None:
        return True, "跟卖数量为空，请先巡查并刷新统计"
    if not shops.get(row.shop_id, {}).get("cookieBound"):
        return False, "店铺 CK 不可用，请重新绑定"
    if not row.patrol_number:
        return True, "当前跟卖数量为 0，已跳过"
    return False, "Ozon 申诉通道尚未接入，未提交"


def execute(session, body, key):
    entry = audit.reserve(session, "kick-execute", body, key)
    if entry.result:
        return entry.result
    ids = list(dict.fromkeys(body.ids))
    rows = {k.id: k for k in session.scalars(select(PatrolKickItem).where(PatrolKickItem.id.in_(ids)))}
    if len(rows) != len(ids):
        raise HTTPException(404, "所选清单记录已变化，请刷新后再执行")
    shops = service.shops(session)
    rate = service.exchange_rate(session)
    run = PatrolKickRun(status="running", total=len(ids))
    session.add(run)
    session.flush()
    # 当前没有可提交的申诉通道。商品粒度记录实际阻断原因，保留竞品字段为空。
    items = []
    for pk in ids:
        row = rows[pk]
        skipped, message = _check(row, shops)
        items.append({"shopId": row.shop_id, "userShopId": row.user_shop_id, "sku": row.sku,
                      "ok": False, "total": row.patrol_number, "matched": 0, "skipped": skipped,
                      "msg": message, "complaints": []})
        price = row.price if row.currency_code == "RUB" else None
        if row.currency_code == "CNY" and rate and row.price is not None:
            price = row.price * Decimal(str(rate))
        session.add(PatrolKickRecord(
            run_id=run.id, shop_id=row.shop_id, my_sku=row.sku, my_price_rub=price,
            reason_code="price" if body.config.appeal == "price" else "not_my_product",
            task_config=audit.scrub(body.config.model_dump()), reason_message=message,
            psd_url=(row.psd_disk_url or row.psd_oss_url) if body.config.psd else None,
            result="跳过" if skipped else "失败",
        ))
    run.items = items
    run.done = len(items)
    run.other_count = sum(item["skipped"] for item in items)
    run.fail_count = run.done - run.other_count
    run.status = "failed" if run.fail_count else "skipped"
    run.message = "；".join(dict.fromkeys(item["msg"] for item in items))
    run.finished_at = jobs.now()
    return audit.finish(entry, {"accepted": False, "running": False, "stalled": False,
                                "total": run.total, "done": run.done, "msg": run.message})


def progress(session, since):
    run = session.scalar(select(PatrolKickRun).order_by(PatrolKickRun.id.desc()).limit(1))
    status = "NONE"
    if run:
        status = "RUNNING" if run.status in jobs.ACTIVE else "DONE"
    return {
        "status": status, "stalled": False, "done": run.done if run else 0, "total": run.total if run else 0,
        "matchedCount": 0, "okCount": 0, "failCount": run.fail_count if run else 0,
        "otherCount": run.other_count if run else 0, "items": run.items[since:] if run else [],
        "msg": run.message if run else None,
    }


def _task_config_text(value):
    if not isinstance(value, dict):
        return value
    conds = [label for key, label in (("cond1", "比我贵"), ("cond2", "比我便宜"), ("cond3", "相同"))
             if value.get(key)]
    appeal = "价格异常" if value.get("appeal") == "price" else "非我方商品"
    parts = ["条件:" + ("/".join(conds) if conds else "全部竞品"), f"申诉:{appeal}",
             "PSD:" + ("开启" if value.get("psd") else "关闭")]
    return "；".join(parts)


def records(session, page, size, shop_id, mine, competitor):
    k = PatrolKickRecord
    stmt = select(k).order_by(k.id.desc())
    if shop_id:
        stmt = stmt.where(k.shop_id == shop_id)
    if mine:
        stmt = stmt.where(k.my_sku.contains(mine, autoescape=True))
    if competitor:
        stmt = stmt.where(k.competitor_sku.contains(competitor, autoescape=True))
    shop_names = {sid: info["keyName"] for sid, info in service.shops(session).items()}
    columns = ("id shop_id my_sku my_price_rub competitor_sku competitor_url price_rub reason_code "
               "task_config reason_message psd_url create_time result")
    def serialize(row):
        data = service.fields(row, columns)
        data["taskConfig"] = _task_config_text(row.task_config)
        data["shopName"] = shop_names.get(row.shop_id)
        return data
    return service.page_result(session, stmt, page, size, serialize)
