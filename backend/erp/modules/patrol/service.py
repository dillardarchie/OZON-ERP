from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import get_args

from fastapi import HTTPException
from pydantic.alias_generators import to_camel
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ...core import config as core_config
from ..online_products.models import OnlineProduct
from ..pricing.models import PricingConfig
from ..store import service as stores
from ..store.models import OzonSellerShop
from . import audit, schemas
from .models import PatrolMonitorTask, PatrolOperationLog, PatrolProduct, PatrolSnapshot

COMMON = "id shop_name product_id sku offer_id name image xh price currency_code patrol_number "          "psd_status psd_error_msg psd_oss_url psd_disk_url"
PRODUCT = COMMON + " color filter care_status patrol_status patrol_staos created_patrol patrol_min "                    "patrol_max card_price sprice original_price old_price min_price"


def fields(row, names):
    result = {}
    for key in names.split():
        value = getattr(row, key)
        if isinstance(value, datetime):
            value = value.strftime("%Y-%m-%d %H:%M:%S")
        elif isinstance(value, Decimal):
            value = float(value)
        result[to_camel(key)] = value
    return result


def page(session, stmt, number, size, serialize):
    total = session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = session.scalars(stmt.offset((number - 1) * size).limit(size))
    return {"items": [serialize(row) for row in rows], "total": total, "page": number, "pageSize": size}


def exchange_rate(session):
    # pricing 读取缺失配置时会创建默认行。此页只投影已有配置。
    if not session.get(PricingConfig, 1):
        return None
    return stores.get_balance_rate_context(session)["rate"]


def _bound(store, identity):
    if identity:
        return identity.ck_status == "active" and bool((identity.cookie_header or "").strip())
    if store.auth_status != "active" or not store.seller_cookies:
        return False
    try:
        data = json.loads(store.seller_cookies)
    except ValueError:
        return False
    if not isinstance(data, list):
        return False
    header = "; ".join(f"{c.get('name')}={c.get('value') or ''}" for c in data if isinstance(c, dict))
    return stores.assess_pasted_ck(header)[0]


def shops(session: Session):
    bound = stores.find_all(session)
    clients = [s.client_id for s in bound if s.client_id]
    identities = {s.client_id: s for s in session.scalars(
        select(OzonSellerShop).where(OzonSellerShop.client_id.in_(clients))
    )}
    options = {s.id: {
        "id": s.id, "keyName": s.alias or s.store_id, "currencyCode": s.currency,
        "shopUsername": s.store_id, "cookieBound": _bound(s, identities.get(s.client_id)),
    } for s in bound}
    # 旧在线商品保留的店铺也能筛选，但绝不借用其他店铺的凭据。
    for sid, name in session.execute(select(OnlineProduct.store_id, func.max(OnlineProduct.store))
                                     .where(OnlineProduct.store_id > 0).group_by(OnlineProduct.store_id)):
        options.setdefault(sid, {"id": sid, "keyName": name or str(sid), "currencyCode": None,
                                 "shopUsername": None, "cookieBound": False})
    return dict(sorted(options.items()))


def product(session, item_id):
    row = session.get(PatrolProduct, item_id)
    if row is None:
        raise HTTPException(404, "巡查商品不存在")
    return row


def product_row(row):
    return fields(row, PRODUCT) | {"shopId": row.store_pk}


def _search(stmt, column, value):
    terms = list(dict.fromkeys(t for t in re.split(r"[\s,，;；]+", value or "") if t))
    if len(terms) > 10000:
        raise HTTPException(422, "批量查询最多 10000 项")
    if len(terms) > 1:
        return stmt.where(column.in_(terms))
    if terms:
        return stmt.where(column.icontains(terms[0], autoescape=True))
    return stmt


def product_query(session, query: schemas.ProductQuery):
    p = PatrolProduct
    stmt = _search(select(p), p.sku, query.skus)
    stmt = _search(stmt, p.offer_id, query.offerId)
    staos = query.patrolStaos or ("2" if query.pas == "0" else None)
    for column, value in ((p.store_pk, query.shopId), (p.patrol_status, query.patrolStatus),
                          (p.patrol_staos, staos), (p.care_status, query.careStatus)):
        if value is not None:
            stmt = stmt.where(column == value)
    if query.status and query.status != "ALL":
        stmt = stmt.where(p.filter == query.status)
    name = " ".join((query.name or "").split())
    if name:
        stmt = stmt.where(p.name.icontains(name, autoescape=True))
    if query.pas in ("1", "2"):
        rate = exchange_rate(session)
        own = func.coalesce(p.card_price_value, case(
            (p.currency_code == "RUB", p.price), (p.currency_code == "CNY", p.price * rate),
        ))
        stmt = stmt.where(own > p.patrol_min_value if query.pas == "1" else own <= p.patrol_min_value)
    if query.sortBy:
        column = p.patrol_min_value if query.sortBy == "patrolMin" else p.patrol_max_value
        order = column.desc() if query.sortDir == "desc" else column.asc()
        stmt = stmt.order_by(order.nulls_last())
    return stmt.order_by(p.id.desc())


def counts(session, shop_id):
    p = PatrolProduct
    stmt = select(p.filter, func.count()).group_by(p.filter)
    if shop_id:
        stmt = stmt.where(p.store_pk == shop_id)
    result = dict.fromkeys(get_args(schemas.Status), 0)
    for status, total in session.execute(stmt):
        if status in result and status != "ALL":
            result[status] = total
        result["ALL"] += total
    return {"counts": result}


def latest(session, item_id):
    return session.scalar(select(PatrolSnapshot).where(PatrolSnapshot.product_id == item_id)
                          .order_by(PatrolSnapshot.checked_at.desc(), PatrolSnapshot.id.desc()).limit(1))


def detail(session, item_id):
    row = product(session, item_id)
    snapshot = latest(session, item_id)
    proof = None
    if row.psd_status is not None or row.psd_disk_url or row.psd_oss_url:
        proof = fields(row, "psd_oss_url psd_disk_url") | {
            "shopId": row.store_pk, "userShopId": row.id, "status": row.psd_status, "errorMsg": row.psd_error_msg,
        }
    return {"product": product_row(row), "proof": proof, "latestSnapshot": snapshot and fields(
        snapshot, "id run_id product_id competitor_count min_price max_price currency hijacked "
                  "sellers status error checked_at",
    )}


def offers(session, item_id):
    product(session, item_id)
    snapshot = latest(session, item_id)
    items = (snapshot.sellers or []) if snapshot else []
    return {"items": items, "total": len(items)}


def care_status(session, ids, value):
    stmt = select(PatrolProduct).where(PatrolProduct.id.in_(ids)).order_by(
        PatrolProduct.store_pk, PatrolProduct.id).with_for_update()
    rows = list(session.scalars(stmt))
    if len(rows) != len(set(ids)):
        raise HTTPException(404, "部分巡查商品不存在，请刷新列表")
    for shop_id, group in groupby(rows, key=lambda row: row.store_pk):
        updated = []
        for row in group:
            row.care_status = value
            updated.append(row.id)
        audit.log(session, "care-status", {"shopId": shop_id, "ids": updated, "careStatus": value},
                  {"updated": len(updated)})
    return {"updated": len(rows)}


def price_info(session, body):
    rows = session.scalars(select(PatrolProduct).where(
        PatrolProduct.store_pk == body.shopId, PatrolProduct.offer_id == body.offerId,
        PatrolProduct.price.is_not(None),
    ))
    items = [fields(p, "offer_id product_id") | {"price": fields(p, "currency_code price old_price min_price")}
             for p in rows]
    if not items:
        raise HTTPException(404, "未获取到本地价格信息，请先加载商品数据")
    return {"items": items}


def _time(value):
    return value.strftime("%Y-%m-%d %H:%M:%S") if isinstance(value, datetime) else value


def parse_task_types(value):
    """兼容 taskTypes=EXPORT_COSELLING,SYNC 与重复 query 参数。"""
    if value is None:
        return []
    raw = [value] if isinstance(value, str) else list(value)
    parts = []
    for item in raw:
        parts.extend(part.strip() for part in str(item).split(","))
    return [part for part in dict.fromkeys(parts) if part]


def monitor_tasks(session, page_num=1, page_size=5, task_types=None, status=None):
    types = parse_task_types(task_types)
    base = select(PatrolMonitorTask)
    if types:
        base = base.where(PatrolMonitorTask.task_type.in_(types))
    counts = {"all": 0, "running": 0, "done": 0, "failed": 0}
    counts_stmt = select(PatrolMonitorTask.status, func.count()).select_from(PatrolMonitorTask)
    if types:
        counts_stmt = counts_stmt.where(PatrolMonitorTask.task_type.in_(types))
    for value, total in session.execute(counts_stmt.group_by(PatrolMonitorTask.status)):
        counts["all"] += total
        if value == 0:
            counts["running"] += total
        elif value == 1:
            counts["done"] += total
        elif value == 3:
            counts["failed"] += total
    stmt = base
    if status is not None:
        stmt = stmt.where(PatrolMonitorTask.status == status)
    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = session.scalars(
        stmt.order_by(PatrolMonitorTask.created_at.desc(), PatrolMonitorTask.id.desc())
        .offset((page_num - 1) * page_size).limit(page_size)
    )
    def serialize(task):
        return {
            "id": task.id, "taskId": task.task_id, "taskType": task.task_type,
            "shopId": task.shop_id, "shopName": task.shop_name, "status": task.status,
            "totalCount": task.total_count, "completedCount": task.completed_count,
            "createTime": _time(task.created_at), "updateTime": _time(task.updated_at),
            "errorMsg": task.error_msg, "outputs": task.outputs or [],
        }
    return {"rows": [serialize(row) for row in rows], "total": total, "counts": counts}


def monitor_running_count(session, task_types=None):
    types = parse_task_types(task_types)
    stmt = select(func.count()).select_from(PatrolMonitorTask).where(PatrolMonitorTask.status == 0)
    if types:
        stmt = stmt.where(PatrolMonitorTask.task_type.in_(types))
    return int(session.scalar(stmt) or 0)


def delete_monitor_task(session, task_id):
    row = session.get(PatrolMonitorTask, task_id)
    if row is None:
        raise HTTPException(404, "任务不存在")
    stored = (row.request or {}).get("storedName") if isinstance(row.request, dict) else None
    session.delete(row)
    if stored:
        path = Path(core_config.PATROL_UPLOAD_DIR) / "exports" / Path(str(stored)).name
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    return {"ok": True}


def operation_logs(session, page, size, action):
    stmt = select(PatrolOperationLog).order_by(PatrolOperationLog.id.desc())
    if action:
        stmt = stmt.where(PatrolOperationLog.action == action)
    def serialize(row):
        return {
            "id": row.id, "action": row.action, "status": row.status, "message": row.message,
            "createdAt": _time(row.created_at), "payload": audit.scrub(row.payload),
            "result": audit.scrub(row.result),
        }
    return page_result(session, stmt, page, size, serialize)


def page_result(session, stmt, number, size, serialize):
    total = int(session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0)
    rows = session.scalars(stmt.offset((number - 1) * size).limit(size))
    return {"items": [serialize(row) for row in rows], "total": total, "page": number, "pageSize": size}
