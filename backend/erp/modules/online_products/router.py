"""在线商品 API。

迁移自旧 online_product_routes.py。同步/改价/库存均通过共享 ozon_client；
反向编辑（edit-data）读写走 reverse.py，提交复用 publish 模块的 payload
builder，保证与发布引擎同一套组装逻辑。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.database import get_session
from ...shared import ozon_client
from ...shared.ozon_client import OzonAPIError
from ..content_optimizer.listing_status import list_statuses
from ..store import service as store_service
from . import attribute_edits, promotions, reverse, service

router = APIRouter(prefix="/api/online-products", tags=["online-products"])


class SyncRequest(BaseModel):
    storeId: str | int | None = None
    statusFilter: str | None = None
    limit: int | None = Field(default=None, ge=1, le=10000)


class ProductUpdate(BaseModel):
    group: str | None = None
    rating: str | None = None
    status: str | None = None
    price: float | None = None
    originalPrice: float | None = None
    stock: int | None = None
    note: str | None = None
    publisher: str | None = None
    category: str | None = None


class PriceUpdate(BaseModel):
    price: float
    oldPrice: float | None = None
    originalPrice: float | None = None


class StockWarehouseUpdate(BaseModel):
    warehouseId: str
    stock: int = Field(ge=0)


class StockUpdate(BaseModel):
    stock: int | None = Field(default=None, ge=0)
    warehouseId: str | None = None
    stocks: list[StockWarehouseUpdate] | None = None


class BatchUpdate(BaseModel):
    ids: list[int]
    updates: dict[str, Any]


class BatchDelete(BaseModel):
    ids: list[int]


def _ozon_error(exc: OzonAPIError, prefix: str = "Ozon 调用失败") -> HTTPException:
    return HTTPException(status_code=exc.status_code or 502, detail=f"{prefix}: {exc.message}")


# 同步/仓库辅助逻辑与单店同步 helper 已下沉到 service，保留别名避免改动既有调用点。
_warehouse_rows = service.warehouse_rows
_warehouse_name = service.warehouse_name
_warehouse_lookup = service.warehouse_lookup
_warehouse_mode = service.warehouse_mode
_stocks_by_type = service.stocks_by_type
_sync_price_details = service.sync_price_details


@router.get("", summary="在线商品列表")
def list_online_products(
    page: int = Query(default=1, ge=1),
    # 老前端一次拉 1000 条（online-products.js:117）；上限放宽到 5000 以兼容大店
    pageSize: int = Query(default=50, le=5000),
    status: str = "",
    group: str = "",
    rating: str = "",
    store: str = "",
    storeId: str = "",
    keyword: str = "",
    # 排序白名单（方案 v2 M8）：stock/content_score/listed_at(+别名)，非法值 422；
    # 不传时仍按 updated_at desc，向后兼容。
    sortBy: str = Query(default="", pattern=r"^(stock|total_stock|total_fbs_stock|content_score|content_rating|score|listed_at|created_at|time|updated_at)?$"),
    sortDir: str = Query(default="", pattern=r"^(asc|desc)?$"),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        items, total = service.find_all(
            session,
            filters={"status": status, "group": group, "rating": rating, "store": store, "storeId": storeId},
            page=page,
            page_size=pageSize,
            keyword=keyword,
            sort_by=sortBy or None,
            sort_dir=sortDir or None,
        )
    except service.OnlineProductError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    optimization = list_statuses(session, items)
    for item in items:
        item["optimizationStatus"] = optimization[item["id"]]
    return {"list": items, "total": total, "page": page, "pageSize": pageSize}


@router.get("/stats", summary="在线商品状态统计")
def stats(session: Session = Depends(get_session)) -> dict[str, Any]:
    return service.get_stats(session)


@router.get("/count-by-filter", summary="按当前筛选的状态页签计数")
def count_by_filter(
    keyword: str = "",
    group: str = "",
    store: str = "",
    storeId: str = "",
    rating: str = "",
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """页签徽标计数：除 status 外筛选全生效（含 keyword）。不传筛选时与 /stats 等价。"""
    try:
        return service.get_count_by_filter(
            session, keyword=keyword, group=group, store=store, store_id=storeId, rating=rating,
        )
    except service.OnlineProductError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/overview", summary="在线商品概览统计")
def overview(session: Session = Depends(get_session)) -> dict[str, Any]:
    """{onsale, lowScore, lowScoreThreshold, pendingOptimize, addedThisMonth}（见 service.get_overview）。"""
    return service.get_overview(session)


@router.get("/store-options", summary="在线商品店铺筛选选项（店铺表全量 + 商品计数）")
def store_options(response: Response, session: Session = Depends(get_session)) -> dict[str, Any]:
    """必须在 GET /{item_id} 之前注册；实时查库，禁止缓存。"""
    response.headers["Cache-Control"] = "no-store"
    return service.list_store_options(session)


def _attribute_edit_http_error(exc: attribute_edits.AttributeEditError | OzonAPIError) -> HTTPException:
    if isinstance(exc, OzonAPIError):
        return HTTPException(status_code=exc.status_code if exc.status_code in {401, 403, 429} else 502,
                             detail=exc.message)
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get("/attribute-edits", summary="在线商品属性修改记录")
def list_attribute_edits(session: Session = Depends(get_session)) -> dict[str, Any]:
    return {"items": attribute_edits.recent(session)}


@router.post("/attribute-edits/preview", summary="预览同店同类目属性与线上值")
def preview_attribute_edits(body: attribute_edits.PreviewRequest,
                            session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return attribute_edits.preview(session, body.ids)
    except (attribute_edits.AttributeEditError, OzonAPIError) as exc:
        raise _attribute_edit_http_error(exc) from exc


@router.get("/{item_id}/attribute-values/{attribute_id}", summary="读取在线商品适用的字典值")
def get_online_attribute_values(item_id: int, attribute_id: int, q: str = Query("", max_length=120),
                                session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return {"items": attribute_edits.candidates(session, item_id, attribute_id, q.strip())}
    except (attribute_edits.AttributeEditError, OzonAPIError) as exc:
        raise _attribute_edit_http_error(exc) from exc


@router.post("/attribute-edits", summary="提交在线商品属性修改")
def submit_attribute_edits(body: attribute_edits.EditRequest,
                           session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return attribute_edits.submit(session, body)
    except (attribute_edits.AttributeEditError, OzonAPIError) as exc:
        raise _attribute_edit_http_error(exc) from exc


@router.post("/attribute-edits/{request_id}/refresh", summary="刷新任务并回读线上属性")
def refresh_attribute_edit(request_id: UUID, session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        return attribute_edits.refresh(session, str(request_id))
    except (attribute_edits.AttributeEditError, OzonAPIError) as exc:
        raise _attribute_edit_http_error(exc) from exc


# ===== 促销活动详情与退出（Ozon Promos 有效接口） =====


@router.get("/{item_id}/promotions", summary="商品促销活动详情")
def get_online_product_promotions(
    item_id: int,
    refresh: bool = Query(default=False),
    session: Session = Depends(get_session),
):
    try:
        return promotions.get_promotion_detail(session, item_id, refresh=refresh)
    except promotions.PromotionError as exc:
        return promotions.error_response(exc)
    except OzonAPIError as exc:
        error = promotions._promotion_error_from_read(exc, "获取促销信息失败")
        return promotions.error_response(error)


@router.post("/{item_id}/promotions/exit", summary="退出商品促销活动")
def exit_online_product_promotion(
    item_id: int,
    body: promotions.ExitPromotionRequest,
    session: Session = Depends(get_session),
):
    try:
        return promotions.exit_promotion(session, item_id, body, operator="system")
    except promotions.PromotionError as exc:
        return promotions.error_response(exc)
    except OzonAPIError as exc:
        error = promotions._promotion_error_from_read(exc, "退出促销失败")
        return promotions.error_response(error)


@router.get("/{item_id}/promotions/exits/{request_id}", summary="查询促销退出请求状态")
def get_online_product_promotion_exit_status(
    item_id: int,
    request_id: str,
    session: Session = Depends(get_session),
):
    try:
        return promotions.get_exit_status(session, item_id, request_id)
    except promotions.PromotionError as exc:
        return promotions.error_response(exc)


@router.get("/{item_id}", summary="在线商品详情")
def get_online_product(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    return item


@router.post("/sync", summary="同步店铺商品（传入 storeId 单店，否则遍历全部可同步店铺）")
def sync_online_products(body: SyncRequest, session: Session = Depends(get_session)) -> dict[str, Any]:
    """有 storeId 维持单店兼容响应；无 storeId 逐店同步。

    limit 在多店遍历时按「每店上限」生效，避免前面的店铺截断后面的店铺数据。
    """
    if body.storeId not in (None, ""):
        client_id, api_key, store_name, store_pk = service.get_store_info(session, body.storeId)
        if not client_id:
            raise HTTPException(
                status_code=401,
                detail="未找到可用店铺凭证：请确认已在店铺管理添加店铺并填写 Client ID 与 API Key",
            )
        try:
            result = service.sync_store_products(
                session,
                client_id=client_id,
                api_key=api_key,
                store_name=store_name,
                store_pk=store_pk,
                status_filter=body.statusFilter,
                limit=body.limit,
            )
        except OzonAPIError as exc:
            raise _ozon_error(exc, "拉取商品列表失败") from exc
        return {
            **result,
            "storeId": body.storeId,
            "storeName": store_name,
        }

    stores = store_service.find_all(session)
    ck_statuses = store_service.ck_status_by_client_ids(
        session, [store.client_id or store.store_id or "" for store in stores]
    )
    store_results: list[dict[str, Any]] = []
    skipped_stores: list[dict[str, Any]] = []
    aggregate = {"total": 0, "synced": 0, "inserted": 0, "updated": 0, "failed": 0, "orphanDeleted": 0}

    for store in stores:
        alias = store.alias or store.store_id or ""
        ck = ck_statuses.get((store.client_id or "").strip(), "已失效")
        credential_status, reason = store_service.store_credential_status(session, store, ck_status=ck)
        if credential_status != "ok":
            skipped_stores.append({
                "storeId": store.id,
                "ozonStoreId": store.store_id,
                "alias": alias,
                "credentialStatus": credential_status,
                "reason": reason,
            })
            continue
        store_pk = store.id
        ozon_store_id = store.store_id
        client_id = str(store.client_id or store.store_id or "").strip()
        api_key = service._decrypt(store.api_key)
        try:
            result = service.sync_store_products(
                session,
                client_id=client_id,
                api_key=api_key or "",
                store_name=alias,
                store_pk=store_pk,
                status_filter=body.statusFilter,
                limit=body.limit,
            )
            # 逐店提交：保证已成功店铺落库，同时让下一店失败回滚不影响前面结果。
            session.commit()
            store_results.append({
                "storeId": store_pk,
                "ozonStoreId": ozon_store_id,
                "alias": alias,
                "ok": True,
                **result,
                "error": "",
            })
            for key in aggregate:
                aggregate[key] += int(result.get(key) or 0)
        except Exception as exc:  # noqa: BLE001 - 单店失败隔离，不阻断其它店铺
            session.rollback()
            if isinstance(exc, OzonAPIError):
                status_part = f"Ozon 返回 {exc.status_code} " if exc.status_code else ""
                message = f"同步失败：{status_part}{exc.message}".strip()
            else:
                message = f"同步失败：{exc}"
            store_results.append({
                "storeId": store_pk,
                "ozonStoreId": ozon_store_id,
                "alias": alias,
                "ok": False,
                "total": 0,
                "synced": 0,
                "inserted": 0,
                "updated": 0,
                "failed": 0,
                "orphanDeleted": 0,
                "error": message[:300],
            })

    return {
        **aggregate,
        "storeId": None,
        "storeName": "",
        "storeResults": store_results,
        "skippedStores": skipped_stores,
    }


@router.post("/{item_id}/sync", summary="同步单个在线商品")
def sync_single_online_product(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    product_id = item.get("ozonProductId") or item.get("productId")
    if not product_id:
        raise HTTPException(status_code=400, detail="该商品无 Ozon 商品 ID，无法同步")

    client_id, api_key, store_name, store_pk = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        raise HTTPException(status_code=401, detail="未配置 Ozon API 凭证")

    try:
        ozon_info = ozon_client.get_product_info(product_id=product_id, client_id=client_id, api_key=api_key)
    except OzonAPIError as exc:
        raise _ozon_error(exc, "同步失败") from exc
    if not ozon_info:
        raise HTTPException(status_code=404, detail="Ozon 未返回商品信息")

    try:
        sku = ozon_info.get("sku")
        rows = ozon_client.get_product_content_ratings([sku] if sku else [], client_id=client_id, api_key=api_key)
        if rows:
            ozon_info["content_rating"] = rows[0].get("rating", rows[0].get("score"))
    except OzonAPIError as exc:
        print(f"[在线商品同步] 单品内容评分拉取失败（不影响同步）: {exc.message}")

    _sync_price_details(session, client_id, api_key, [ozon_info])
    _sbt = _stocks_by_type(session, client_id, api_key, [ozon_info])
    if _sbt.get(str(ozon_info.get("id") or "")):
        ozon_info = dict(ozon_info)
        ozon_info["stocks"] = {"stocks": _sbt[str(ozon_info.get("id") or "")]}
    if ozon_info.get("sku") not in (None, "") and not item.get("skuId"):
        pass  # sku_id 由 from_ozon_info 回填，不覆盖本地编辑字段循环

    local_data = service.from_ozon_info(
        ozon_info,
        store_name=store_name or item.get("store", ""),
        store_id=store_pk or item.get("storeId"),
        session=session,
    )
    # 保留本地用户编辑字段
    for key in ["publisher", "note", "group", "rating", "sourceId", "sourceLink", "sourceName", "mergeNo", "platformSku"]:
        if item.get(key):
            local_data[key] = item[key]
    return service.upsert(session, local_data)


@router.put("/{item_id}", summary="更新本地商品字段")
def update_online_product(item_id: int, body: ProductUpdate, session: Session = Depends(get_session)) -> dict[str, Any]:
    updated = service.update_local(session, item_id, body.model_dump(exclude_none=True))
    if not updated:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    return updated


@router.put("/{item_id}/price", summary="更新价格并推送 Ozon")
def update_online_product_price(item_id: int, body: PriceUpdate, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    offer_id = item.get("ozonOfferId") or item.get("sku")
    if not offer_id:
        raise HTTPException(status_code=400, detail="该商品无 Ozon offer_id，无法更新价格")

    client_id, api_key, _, _ = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        raise HTTPException(status_code=401, detail="未配置 Ozon API 凭证")

    old_price = body.oldPrice if body.oldPrice is not None else body.originalPrice
    price_item: dict[str, Any] = {"offer_id": str(offer_id), "price": {"price": f"{body.price:.2f}"}}
    if old_price and old_price > 0:
        price_item["price"]["old_price"] = f"{old_price:.2f}"
    try:
        ozon_client.update_prices([price_item], client_id=client_id, api_key=api_key)
    except OzonAPIError as exc:
        raise _ozon_error(exc, "推送到 Ozon 失败") from exc

    updates: dict[str, Any] = {"price": body.price, "originalPrice": old_price or 0}
    detail = dict(item.get("priceDetail") or {})
    if detail:
        detail["salePrice"] = body.price
        detail["promoPrice"] = body.price
        if old_price:
            detail["oldPrice"] = old_price
        detail["syncedAt"] = datetime.now(timezone.utc).isoformat()
        updates["priceDetail"] = detail
    updated = service.update_local(session, item_id, updates)
    return updated or {}


@router.put("/{item_id}/stock", summary="更新库存并推送 Ozon")
def update_online_product_stock(item_id: int, body: StockUpdate, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    offer_id = item.get("ozonOfferId") or item.get("sku")
    if not offer_id:
        raise HTTPException(status_code=400, detail="该商品无 Ozon offer_id，无法更新库存")

    client_id, api_key, _, _ = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        raise HTTPException(status_code=401, detail="未配置 Ozon API 凭证")

    updates: dict[str, Any] = {}
    push_items: list[dict[str, Any]] = []
    if body.stocks:
        for wh in body.stocks:
            push_items.append({"offer_id": str(offer_id), "stock": wh.stock, "warehouse_id": wh.warehouseId})
        merged = {str(s.get("warehouseId") or ""): dict(s) for s in (item.get("stocks") or []) if isinstance(s, dict)}
        for wh in body.stocks:
            key = str(wh.warehouseId)
            if key in merged:
                merged[key]["stock"] = wh.stock
            else:
                merged[key] = {"warehouseId": key, "name": key, "mode": "", "stock": wh.stock}
        stocks_list = list(merged.values())
        updates["stocks"] = stocks_list
        updates["stock"] = sum(int(s.get("stock") or 0) for s in stocks_list)
    elif body.warehouseId and body.stock is not None:
        push_items.append({"offer_id": str(offer_id), "stock": body.stock, "warehouse_id": body.warehouseId})
        stocks_list = []
        for s in item.get("stocks") or []:
            if isinstance(s, dict):
                row = dict(s)
                if str(row.get("warehouseId") or "") == str(body.warehouseId):
                    row["stock"] = body.stock
                stocks_list.append(row)
        if stocks_list:
            updates["stocks"] = stocks_list
            updates["stock"] = sum(int(s.get("stock") or 0) for s in stocks_list)
        else:
            updates["stock"] = body.stock
    elif body.stock is not None:
        push_items.append({"offer_id": str(offer_id), "stock": body.stock})
        updates["stock"] = body.stock
    else:
        raise HTTPException(status_code=400, detail="必须提供 stock、warehouseId 或 stocks 数组")

    try:
        ozon_client.update_stocks(push_items, client_id=client_id, api_key=api_key)
    except OzonAPIError as exc:
        raise _ozon_error(exc, "推送到 Ozon 失败") from exc

    updated = service.update_local(session, item_id, updates)
    return updated or {}


@router.get("/{item_id}/warehouses", summary="商品分仓库存（BCS 修改库存弹窗）")
def get_online_product_warehouses(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    local_stocks = [s for s in (item.get("stocks") or []) if isinstance(s, dict)]
    client_id, api_key, store_name, _ = service.get_store_info(session, item.get("storeId"))
    warehouses: list[dict[str, Any]] = []
    if client_id:
        try:
            rows = _warehouse_rows(ozon_client.list_warehouses(client_id=client_id, api_key=api_key))
            for wh in rows:
                warehouses.append({
                    "warehouseId": str(wh.get("warehouse_id")),
                    "name": _warehouse_name(wh),
                    "status": str(wh.get("status") or ""),
                    "isRfbs": bool(wh.get("is_rfbs")),
                    "mode": _warehouse_mode(wh),
                    "stock": 0,
                })
        except OzonAPIError:
            warehouses = []
    by_id = {str(s.get("warehouseId") or ""): s for s in local_stocks}
    seen: set[str] = set()
    for wh in warehouses:
        wid = str(wh["warehouseId"])
        seen.add(wid)
        local = by_id.get(wid)
        if local:
            wh["stock"] = int(local.get("stock") or 0)
            if local.get("name"):
                wh["name"] = local["name"]
            if local.get("mode"):
                wh["mode"] = local["mode"]
    for s in local_stocks:
        wid = str(s.get("warehouseId") or "")
        if wid and wid not in seen:
            warehouses.append({
                "warehouseId": wid,
                "name": s.get("name") or wid,
                "mode": s.get("mode") or "",
                "stock": int(s.get("stock") or 0),
                "status": "",
                "isRfbs": (s.get("mode") or "") == "rFBS",
            })
    # 本地分仓为空或全 0 且总量>0 时，实时调 /v4/product/info/stocks 按类型聚合回填并落库
    _local_present = sum(int(s.get("stock") or 0) for s in warehouses)
    if client_id and _local_present == 0 and int(item.get("stock") or 0) > 0:
        try:
            _pid = str(item.get("ozonProductId") or item.get("productId") or "")
            _offer = str(item.get("ozonOfferId") or item.get("sku") or "")
            _fake = [{"id": _pid, "offer_id": _offer}]
            _sbt = _stocks_by_type(session, client_id, client_id and api_key, _fake)
            _agg = _sbt.get(_pid) or _sbt.get(_offer) or []
            if _agg:
                _by_wid = {str(x.get("warehouseId") or ""): x for x in _agg if isinstance(x, dict)}
                for wh in warehouses:
                    _a = _by_wid.get(str(wh["warehouseId"]))
                    if _a is not None:
                        wh["stock"] = int(_a.get("stock") or 0)
                        if _a.get("mode"):
                            wh["mode"] = _a["mode"]
                        if _a.get("name"):
                            wh["name"] = _a["name"]
                service.upsert(session, {"ozon_product_id": _pid, "stocks": _agg})
        except Exception:
            pass
    return {
        "warehouses": warehouses,
        "totalStock": int(item.get("stock") or 0),
        "store": store_name or item.get("store") or "",
    }


@router.post("/batch/update", summary="批量更新本地字段")
def batch_update(body: BatchUpdate, session: Session = Depends(get_session)) -> dict[str, int]:
    if not body.ids:
        raise HTTPException(status_code=400, detail="ids 必须是非空数组")
    if not body.updates:
        raise HTTPException(status_code=400, detail="updates 不能为空")
    return {"affected": service.batch_update(session, body.ids, body.updates)}


@router.post("/batch/delete", summary="批量删除本地商品")
def batch_delete(body: BatchDelete, session: Session = Depends(get_session)) -> dict[str, int]:
    if not body.ids:
        raise HTTPException(status_code=400, detail="ids 必须是非空数组")
    return {"deleted": service.batch_delete(session, body.ids)}


@router.delete("/{item_id}", summary="删除本地商品")
def delete_online_product(item_id: int, session: Session = Depends(get_session)) -> dict[str, str]:
    if not service.delete_one(session, item_id):
        raise HTTPException(status_code=404, detail="在线商品不存在")
    return {"message": "商品已删除"}


@router.post("/sync-content-scores", summary="同步内容评分")
def sync_content_scores(session: Session = Depends(get_session)) -> dict[str, int]:
    products, _ = service.find_all(session, page=1, page_size=100000)
    by_store: dict[Any, list[dict[str, Any]]] = {}
    for product in products:
        by_store.setdefault(product.get("storeId"), []).append(product)

    updated = unrated = failed = 0
    for store_id, store_products in by_store.items():
        client_id, api_key, _, _ = service.get_store_info(session, store_id)
        if not client_id:
            failed += len(store_products)
            continue
        for start in range(0, len(store_products), 100):
            batch = store_products[start : start + 100]
            try:
                info_rows = ozon_client.get_product_info_list(
                    [p.get("ozonProductId") or p.get("productId") for p in batch],
                    client_id=client_id,
                    api_key=api_key,
                )
                sku_to_product = {str(row.get("sku")): None for row in info_rows if row.get("sku")}
                ratings = ozon_client.get_product_content_ratings(list(sku_to_product), client_id=client_id, api_key=api_key)
                rating_by_sku = {str(row.get("sku")): row for row in ratings}
                info_by_id = {str(row.get("id")): row for row in info_rows if row.get("id")}
                for product in batch:
                    info = info_by_id.get(str(product.get("ozonProductId") or product.get("productId"))) or {}
                    rating_row = rating_by_sku.get(str(info.get("sku")))
                    score = (rating_row or {}).get("rating")
                    if score is None:
                        unrated += 1
                        continue
                    payload = service.content_rating_payload(
                        info.get("sku"), score, (rating_row or {}).get("groups")
                    )
                    service.apply_official_rating(
                        session,
                        store_id=product.get("storeId"),
                        ozon_product_id=product.get("ozonProductId") or product.get("productId"),
                        offer_id=product.get("ozonOfferId"),
                        sku=info.get("sku"),
                        rating_payload=payload,
                    )
                    # Settle the latest pending projection for this product so list/ring and
                    # official cache never diverge after a global score sync.
                    from ..content_optimizer import score_sync
                    score_sync.settle_latest_with_payload(
                        session,
                        store_id=product.get("storeId"),
                        ozon_product_id=product.get("ozonProductId") or product.get("productId"),
                        offer_id=product.get("ozonOfferId"),
                        rating_payload=payload,
                        official=float(payload["rating"]),
                        manual=True,
                    )
                    updated += 1
            except (OzonAPIError, ValueError, TypeError) as exc:
                print(f"[内容评分同步] 批次失败: {exc}")
                failed += len(batch)
    return {"total": len(products), "updated": updated, "unrated": unrated, "failed": failed}


@router.get("/{item_id}/content-rating", summary="商品内容评级明细（三模块 + 推荐项）")
def get_content_rating(
    item_id: int,
    refresh: bool = Query(default=False),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    cached = item.get("contentGroups")
    if cached and not refresh:
        return cached

    client_id, api_key, _, _ = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        if cached:
            return cached
        raise HTTPException(
            status_code=401,
            detail="未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key",
        )

    try:
        sku = ozon_client.resolve_primary_sku(
            product_id=item.get("ozonProductId") or item.get("productId"),
            offer_id=item.get("ozonOfferId") or item.get("sku"),
            client_id=client_id,
            api_key=api_key,
        )
        if not sku:
            sku = ozon_client.resolve_primary_sku(
                offer_id=item.get("ozonOfferId") or item.get("sku"),
                client_id=client_id,
                api_key=api_key,
            )
        if not sku:
            raise ValueError("未能解析 Ozon 主 SKU（rating-by-sku 只接受数字 SKU）")
        rows = ozon_client.get_product_content_ratings([sku], client_id=client_id, api_key=api_key)
        if not rows:
            raise ValueError("Ozon 未返回内容评级")
        row = rows[0] or {}
        payload = service.content_rating_payload(sku, row.get("rating"), row.get("groups"))
        service.apply_official_rating(
            session,
            store_id=item.get("storeId"),
            ozon_product_id=item.get("ozonProductId") or item.get("productId"),
            offer_id=item.get("ozonOfferId"),
            sku=sku,
            rating_payload=payload,
        )
        if refresh:
            from ..content_optimizer import listing_status, score_sync
            from ..content_optimizer import rating as rating_module
            official = rating_module.score(row)
            record = score_sync.settle_latest_with_payload(
                session,
                store_id=item.get("storeId"),
                ozon_product_id=item.get("ozonProductId") or item.get("productId"),
                offer_id=item.get("ozonOfferId"),
                rating_payload=payload,
                official=round(float(official), 1) if official is not None else None,
                manual=True,
            )
            latest = record or score_sync.latest_record_for_identity(
                session,
                store_id=item.get("storeId"),
                ozon_product_id=item.get("ozonProductId") or item.get("productId"),
                offer_id=item.get("ozonOfferId"),
            )
            if latest is not None:
                payload["optimizationStatus"] = listing_status.record_status(latest)
        return payload
    except OzonAPIError as exc:
        raise _ozon_error(exc, "Ozon 内容评级读取失败") from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=502, detail=f"内容评级读取失败: {exc}") from exc


@router.get("/{item_id}/price-detail", summary="商品价格明细（卖家后台式）")
def get_price_detail(
    item_id: int,
    refresh: bool = Query(default=False),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    cached = item.get("priceDetail")
    if cached and not refresh:
        return cached

    client_id, api_key, _, _ = service.get_store_info(session, item.get("storeId"))
    if not client_id:
        if cached:
            return cached
        raise HTTPException(
            status_code=401,
            detail="未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key",
        )

    offer_id = item.get("ozonOfferId") or item.get("sku")
    product_id = item.get("ozonProductId") or item.get("productId")
    try:
        items = ozon_client.get_product_prices(
            offer_ids=[offer_id] if offer_id else None,
            product_ids=[product_id] if product_id and not offer_id else None,
            client_id=client_id,
            api_key=api_key,
        )
        if not items:
            if cached:
                return cached
            raise ValueError("Ozon 未返回该商品价格信息")

        sale_schema = ""
        try:
            info_rows = ozon_client.get_product_info_list([product_id], client_id=client_id, api_key=api_key)
            commissions = (info_rows[0] or {}).get("commissions") or []
            if commissions:
                sale_schema = str(commissions[0].get("sale_schema") or "")
        except (OzonAPIError, ValueError, TypeError):
            sale_schema = ""

        payload = service.price_detail_payload(items[0] or {}, sale_schema)
        service.upsert(
            session,
            {
                "ozon_product_id": product_id,
                "price_detail": payload,
            },
        )
        return payload
    except OzonAPIError as exc:
        raise _ozon_error(exc, "Ozon 价格明细读取失败") from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=502, detail=f"价格明细读取失败: {exc}") from exc


@router.get("/{item_id}/edit-data", summary="在线商品反向编辑数据")
def get_edit_data(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    try:
        return reverse.load_edit_data(session, item)
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except (OzonAPIError, ValueError) as exc:
        message = exc.message if isinstance(exc, OzonAPIError) else str(exc)
        status = getattr(exc, "status_code", None) or 502
        raise HTTPException(status_code=status, detail=f"Ozon 商品反向读取失败: {message}") from exc


@router.put("/{item_id}/edit-data", summary="提交在线商品反向编辑")
def save_edit_data(
    item_id: int,
    body: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")
    if (body or {}).get("_offlineDraft"):
        raise HTTPException(
            status_code=409,
            detail="当前是本地只读草稿，未从 Ozon 读取到完整数据；请恢复网络后重新打开再更新",
        )
    try:
        result = reverse.submit_edit_data(session, item, dict(body or {}))
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except (OzonAPIError, ValueError) as exc:
        message = exc.message if isinstance(exc, OzonAPIError) else str(exc)
        status = getattr(exc, "status_code", None) or 502
        raise HTTPException(status_code=status, detail=f"Ozon 更新失败: {message}") from exc
    return {**result, "message": "已提交 Ozon 更新"}


# ===== 操作列新增动作：归档 / 复制 / 监控 =====


class ArchiveRequest(BaseModel):
    archived: bool = True


def _resolve_ozon_product_id(item: dict[str, Any]) -> str:
    return str(item.get("ozonProductId") or item.get("productId") or "").strip()


@router.post("/{item_id}/archive", summary="归档 / 取消归档在线商品")
def archive_online_product(
    item_id: int,
    body: ArchiveRequest | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """调用 Ozon /v1/product/archive|unarchive，成功后同步本地状态。

    Ozon 归档只接受数字 product_id（不接受 offer_id），因此这里先解析并校验，
    再决定是否发起请求，避免把 Ozon 的 400 透传成 502。
    """
    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    archived = True if body is None else bool(body.archived)
    product_id = _resolve_ozon_product_id(item)
    if not product_id:
        raise HTTPException(status_code=400, detail="该商品无 Ozon 商品 ID，无法归档")

    client_id, api_key, _store_name, _store_pk = service.get_store_info(session, item.get("storeId"))
    if not client_id or not api_key:
        raise HTTPException(status_code=401, detail="未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key")

    try:
        if archived:
            result = ozon_client.archive_products([product_id], client_id=client_id, api_key=api_key)
        else:
            result = ozon_client.unarchive_products([product_id], client_id=client_id, api_key=api_key)
    except OzonAPIError as exc:
        raise _ozon_error(exc, "Ozon 归档失败" if archived else "Ozon 取消归档失败") from exc

    # Ozon 该接口有两种返回形态：`{"result": true}`（单条/整批成功），
    # 以及逐条模式 `{"result": [{"updated": true}, {"updated": false, "errors": [...]}]}`。
    # 两种都要处理，否则 bool 会被当列表迭代抛 TypeError。
    raw_result = (result or {}).get("result") if isinstance(result, dict) else result
    if raw_result is False:
        raise HTTPException(
            status_code=502,
            detail=f"Ozon 拒绝{'归档' if archived else '取消归档'}：{result}",
        )
    if isinstance(raw_result, list):
        failed = [r for r in raw_result if isinstance(r, dict) and r.get("updated") is False]
        if failed:
            reasons = "; ".join(str(r.get("errors") or r) for r in failed)
            raise HTTPException(
                status_code=502,
                detail=f"Ozon 拒绝{'归档' if archived else '取消归档'}: {reasons}",
            )

    updated = service.update_local(
        session,
        item_id,
        {"status": "archived" if archived else "onsale"},
    )
    return {
        "item": updated,
        "archived": archived,
        "message": "已归档并从 Ozon 确认" if archived else "已取消归档并从 Ozon 确认",
    }


@router.post("/{item_id}/duplicate", summary="复制在线商品为采集箱草稿")
def duplicate_online_product(
    item_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """把在线商品复制成采集箱里的一条本地草稿（不调用 Ozon 上品接口）。

    复用 catalog.collect_product 的去重/落库语义，但必须清掉 originalUrl、sku、
    skuList 这三个去重键，否则会命中自身而走「合并已有」分支，复制不出新行。
    """
    from ..catalog import service as catalog_service  # 延迟导入，避免模块级循环依赖

    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    title = str(item.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="该商品标题为空，无法复制")

    price = float(item.get("price") or 0)
    old_price = float(item.get("originalPrice") or 0)
    image = str(item.get("image") or "").strip()

    payload: dict[str, Any] = {
        "title": f"{title} - 副本",
        "platform": "ozon",
        "status": "unpublished",
        "price": price,
        "oldPrice": old_price or None,
        "currency": "CNY",
        "currencyCode": "CNY",
        "category": str(item.get("category") or ""),
        "brand": "",
        "group": str(item.get("group") or "未分组"),
        "store": str(item.get("store") or ""),
        "storeId": item.get("storeId"),
        "note": str(item.get("note") or ""),
        "images": [image] if image else [],
        "detailImages": [],
        "attributes": [],
        # 去重键全部清空：复制出的是新草稿，不应命中自身
        "originalUrl": "",
        "sku": "",
        "skuList": [],
        "sourceName": str(item.get("sourceName") or ""),
        "sourceLink": str(item.get("sourceLink") or ""),
        "sourceId": str(item.get("sourceId") or ""),
        "productId": "",
        "ozonProductId": None,
    }

    try:
        product, existed = catalog_service.collect_product(session, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"复制失败: {exc}") from exc

    return {
        "product": product,
        "existed": existed,
        "message": "已生成采集箱草稿" if not existed else "已合并到已有草稿",
    }


@router.post("/{item_id}/monitor", summary="加入选品监控")
def monitor_online_product(
    item_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """把在线商品写入选品资产库（selection_assets），供监控/比价使用。

    唯一键是 (platform, competitor_sku)，重复加入走更新而不是插入。价格只在店铺
    币种为 RUB 时写入 current_price_rub，其余币种保留原始值到 competitor_dimensions，
    不把 CNY 数值伪装成卢布。
    """
    from ..selection.models import SelectionAsset  # 延迟导入，避免模块级循环依赖

    item = service.find_by_id(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="在线商品不存在")

    competitor_sku = _resolve_ozon_product_id(item) or str(item.get("sku") or "").strip()
    if not competitor_sku:
        raise HTTPException(status_code=400, detail="该商品缺少 Ozon 商品 ID 与 SKU，无法加入监控")

    title = str(item.get("title") or "").strip() or competitor_sku
    price = float(item.get("price") or 0)
    currency = "CNY"
    detail = item.get("priceDetail") or {}
    if isinstance(detail, dict) and detail.get("currency"):
        currency = str(detail.get("currency")).upper()

    product_url = f"https://www.ozon.ru/product/{competitor_sku}/" if competitor_sku.isdigit() else ""

    row = session.scalars(
        select(SelectionAsset).where(
            SelectionAsset.platform == "ozon",
            SelectionAsset.competitor_sku == competitor_sku,
        )
    ).first()

    created = row is None
    if row is None:
        row = SelectionAsset(
            id=uuid4().hex,
            platform="ozon",
            competitor_sku=competitor_sku,
            title=title,
            observed_at=datetime.now(timezone.utc),
            version=1,
            task_name="在线商品监控",
        )
        session.add(row)
    else:
        row.version = int(row.version or 0) + 1
        row.observed_at = datetime.now(timezone.utc)

    row.title = title
    row.category = str(item.get("category") or "")
    row.image_url = str(item.get("image") or "")
    if product_url:
        row.product_url = product_url
    if currency == "RUB":
        row.current_price_rub = price or None
    row.competitor_dimensions = {
        "source": "online_products",
        "onlineProductId": item.get("id"),
        "currency": currency,
        "price": price,
        "originalPrice": float(item.get("originalPrice") or 0),
        "stock": int(item.get("stock") or 0),
    }
    session.flush()

    return {
        "assetId": row.id,
        "created": created,
        "competitorSku": competitor_sku,
        "message": "已加入选品监控" if created else "监控记录已更新",
    }
