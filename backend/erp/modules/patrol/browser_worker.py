"""Ozon 只读报价读取。页面形状未知时拒绝把解析错误当成无人跟卖。"""
from __future__ import annotations

import json
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

from ...shared.browser_tab_bridge import (
    ERR_CANCELLED, ERR_CAPTCHA, ERR_CLI_UNAVAILABLE, ERR_INVALID_SKU, ERR_NOT_FOUND, ERR_TIMEOUT,
    OrcaTabBridge, TabBridgeError, TabState, build_product_url,
)
from .models import amount

# 测试可替换为 fake 桥接；生产保持 Orca 标签页桥接。
BRIDGE_FACTORY = OrcaTabBridge

# 保持页面上下文内同源只读请求，只传回报价组件和可选的本店价格。
_SCRIPT = """(async () => {
    if (location.origin !== 'https://www.ozon.ru') return {http: 403};
    const path = '/modal/otherOffersFromSellers?product_id=__SKU__&sort=price&page_changed=true';
    const response = await fetch('/api/entrypoint-api.bx/page/json/v2?url=' + encodeURIComponent(path),
        {method: 'GET', mode: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(15000)});
    if (!response.ok) return {http: response.status};
    const data = await response.json();
    const price = document.querySelector('[id^="state-webPrice-"]');
    const own = JSON.parse(price?.getAttribute('data-state') || '{}');
    return {widgetStates: data.widgetStates, sellers: data.sellers, offers: data.offers,
            own: {cardPrice: own.cardPrice, sprice: own.price, originalPrice: own.originalPrice}};
})()"""


def _widget_state(state):
    if isinstance(state, str):
        try:
            state = json.loads(state)
        except (TypeError, ValueError):
            return None
    return state if isinstance(state, dict) else None


def _offers(data):
    widgets = data.get("widgetStates")
    if not isinstance(widgets, dict):
        widgets = {}
    # Ozon /modal/otherOffersFromSellers 真实形状：widgetStates["webSellerList-*"] 的 .sellers。
    # 空数组是合法的「0 个跟卖」；完全没有卖家列表结构才失败。
    empty_sellers = None
    for key, state in widgets.items():
        if not (isinstance(key, str) and key.lower().startswith("websellerlist")):
            continue
        payload = _widget_state(state)
        if payload is None or not isinstance(payload.get("sellers"), list):
            continue
        if payload["sellers"]:
            return payload["sellers"]
        if empty_sellers is None:
            empty_sellers = payload["sellers"]
    if empty_sellers is not None:
        return empty_sellers
    for key in ("sellers", "offers"):
        if isinstance(data.get(key), list):
            return data[key]
    for key, state in widgets.items():
        if not (isinstance(key, str) and any(part in key.lower() for part in ("otheroffers", "otherseller", "listofsellers"))):
            continue
        payload = _widget_state(state)
        if payload is None:
            continue
        for field in ("sellers", "offers", "items"):
            if isinstance(payload.get(field), list):
                return payload[field]
    raise ValueError("缺少其他卖家报价组件")


def _link(value, *, image=False):
    if not isinstance(value, str) or not value:
        return None
    url = urlsplit(urljoin("https://www.ozon.ru/", value))
    host = url.hostname or ""
    if url.scheme != "https" or not (host in {"ozon.ru", "www.ozon.ru"} or (image and host.endswith(".ozonusercontent.com"))):
        return None
    return f"https://{host}{url.path}"


def _seller(row, rate):
    seller = row.get("seller") or {}
    raw = row.get("price")
    for _ in range(2):
        if not isinstance(raw, dict):
            break
        raw = next((raw[key] for key in ("cardPrice", "price", "text") if raw.get(key)), None)
    price = amount(raw)
    name = row.get("name") or seller.get("name") or row.get("sellerName")
    sku = str(row.get("sku") or "").strip()
    if not (name or sku) or price is None or price <= 0:
        raise ValueError("报价字段不完整")
    link = row.get("productLink") or row.get("link") or (f"/product/{sku}/" if sku.isdigit() else None)
    return {
        "name": name, "logoImageUrl": _link(row.get("logoImageUrl") or seller.get("logoImageUrl"), image=True),
        "price": str(raw), "priceCny": round(float(price / Decimal(str(rate))), 2) if rate else None,
        "sku": sku or None, "content": row.get("content"), "reviewsCount": row.get("reviewsCount"),
        "totalScore": row.get("totalScore"), "productLink": _link(link),
    }


def parse(data, sku, rate):
    if not isinstance(data, dict):
        raise ValueError("无有效报价数据")
    if data.get("http") in (401, 403, 429):
        return {"status": "blocked", "error": "Ozon 拦截了报价查询"}
    http = data.get("http")
    if http not in (None, 200):
        return {"status": "failed", "error": f"Ozon 报价接口返回 HTTP {http}"}
    sellers = []
    for row in _offers(data):
        if row.get("isSelf") is True or str(row.get("sku")) == sku:
            continue
        sellers.append(_seller(row, rate))
    own = data.get("own") or {}
    prices = {k: str(own[k]) for k in ("cardPrice", "sprice", "originalPrice") if amount(own.get(k)) is not None}
    return {"status": "success", "sellers": sellers, "own": prices}


def inspect_sku(sku, rate, notify, cancel):
    handle = None
    bridge = None
    try:
        url = build_product_url(sku)
        bridge = BRIDGE_FACTORY()

        def on_state(state, snapshot=None):
            if state == TabState.WAITING_HUMAN:
                notify({"needHuman": True, "reason": "antibot_challenge", "sku": sku,
                        "message": "请在浏览器标签页中完成 Ozon 验证", "tabUrl": url})
            elif state == TabState.READY:
                notify(None)

        bridge.on_state = on_state
        handle = bridge.open_product_tab(url=url, focus=True)
        bridge.wait_until_ready(handle.page_id, expected_sku=sku, cancel_event=cancel)
        if cancel.is_set():
            return {"status": "skipped"}
        data = bridge.eval_json(handle.page_id, _SCRIPT.replace("__SKU__", sku))
        return parse(data, sku, rate)
    except TabBridgeError as exc:
        if exc.code == ERR_CANCELLED:
            return {"status": "skipped"}
        if exc.code == ERR_CAPTCHA:
            return {"status": "blocked", "error": "等待人工验证超时"}
        reasons = {ERR_CLI_UNAVAILABLE: "浏览器桥接不可用", ERR_INVALID_SKU: "缺少有效的 Ozon SKU",
                   ERR_NOT_FOUND: "未找到 Ozon 商品", ERR_TIMEOUT: "等待商品页超时"}
        return {"status": "failed", "error": reasons.get(exc.code, "读取 Ozon 标签页失败")}
    except (TypeError, AttributeError, ValueError):
        return {"status": "failed", "error": "未取得有效的卖家报价数据，请核对页面结构"}
    except Exception:
        return {"status": "failed", "error": "查询 Ozon 报价异常"}
    finally:
        if handle is not None and bridge is not None:
            bridge.close_tab(handle.page_id)
