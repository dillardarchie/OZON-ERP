"""显式确认的单次外部操作。先提交幂等占位，再访问平台。"""
from sqlalchemy import update

from ...shared import ozon_client
from ..online_products import service as online
from ..store import service as stores
from . import audit, service
from .models import PatrolKickItem


def dispense(session, item_id, body, key):
    item = service.product(session, item_id)
    entry = audit.reserve(session, "dispense", body, key, id=item_id)
    if entry.result:
        return entry.result
    message = "Ozon 摆脱跟卖通道尚未接入，未提交"
    if not item.product_id or not item.product_id.strip(" 0"):
        message = "平台商品编号为空或为 0，当前商品不可摆脱跟卖"
    return audit.finish(entry, {"ok": False, "message": message})


def _price_error(product, store, body):
    if not product.offer_id:
        return "商品缺少货号"
    if not store or (product.store_id and store.store_id != product.store_id):
        return "店铺关联已失效，请重新加载商品"
    if product.currency_code != body.currencyCode:
        return "商品币种不一致，请重新读取价格"
    if body.oldPrice and body.oldPrice < body.price:
        return "折扣前价格低于售价"
    if body.minPrice and body.minPrice > body.price:
        return "最低价高于售价"
    return None


def _submit_price(product, client_id, api_key, body):
    item = {"offer_id": product.offer_id, "currency_code": body.currencyCode, "price": f"{body.price:.2f}"}
    if body.oldPrice is not None:
        item["old_price"] = f"{body.oldPrice:.2f}"
    if body.minPrice is not None:
        item["min_price"] = f"{body.minPrice:.2f}"
    # update_prices 的兼容层会丢弃 min_price。底层客户端按端点获取写闸门。
    response = ozon_client._call_ozon_api(
        "/v1/product/import/prices", {"prices": [item]}, client_id, api_key, max_attempts=1,
    )
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
        return False
    row = result[0]
    return (row.get("updated") is True and not row.get("errors")
            and row.get("offer_id") == product.offer_id
            and (not row.get("product_id") or str(row["product_id"]) == product.product_id))


def _cache_price(session, product, body):
    product.price = body.price
    if body.oldPrice is not None:
        product.old_price = body.oldPrice
    if body.minPrice is not None:
        product.min_price = body.minPrice
    session.execute(update(PatrolKickItem).where(PatrolKickItem.user_shop_id == product.id).values(price=body.price))
    if product.online_product_id:
        row = online.find_by_id(session, product.online_product_id)
        if row and row["storeId"] == product.store_pk and row["ozonOfferId"] == product.offer_id:
            detail = dict(row.get("priceDetail") or {})
            detail.update(salePrice=float(body.price), oldPrice=float(product.old_price or 0),
                          minPrice=float(product.min_price or 0))
            online.update_local(session, product.online_product_id, {
                "price": detail["salePrice"], "originalPrice": detail["oldPrice"], "priceDetail": detail,
            })


def price(session, item_id, body, key):
    product = service.product(session, item_id)
    entry = audit.reserve(session, "price", body, key, id=item_id)
    if entry.result:
        return entry.result
    store = stores.find_by_id(session, product.store_pk)
    error = _price_error(product, store, body)
    if error:
        return audit.finish(entry, {"ok": False, "message": error})
    client_id, api_key = None, None
    if stores.is_store_syncable(session, store):
        # get_store_credentials 优先匹配平台店铺 ID，避免与本地主键碰撞。
        client_id, api_key = stores.get_store_credentials(session, store.store_id)
    if not client_id or not api_key or client_id != (store.client_id or store.store_id):
        return audit.finish(entry, {"ok": False, "message": "该店铺缺少有效的 Ozon API 凭据，未提交"})
    session.commit()
    try:
        accepted = _submit_price(product, client_id, api_key, body)
    except Exception:
        return audit.finish(entry, {"ok": False, "message": "请求 Ozon 改价异常，请在平台核对结果"})
    if not accepted:
        return audit.finish(entry, {"ok": False, "message": "Ozon 未确认该商品改价成功，请在平台核对结果"})
    _cache_price(session, product, body)
    return audit.finish(entry, {"ok": True, "message": "价格修改成功"}, ok=True)
