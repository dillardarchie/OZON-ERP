"""Ozon 只读报价读取：在同一 Camoufox 页面批量查询商品价格和跟卖报价。

沿用 ERP 独立浏览器采集链路（``erp.shared.ozon_enricher``）的浏览器启动参数、
挑战清除等待与导航重试逻辑；页面形状未知时拒绝把解析错误当成无人跟卖，
并把「已售罄/下架」与真正「未找到 Ozon 商品」区分开。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

from ...core.config import env_int
from ...shared import ozon_enricher
from ...shared.concurrency import adaptive_backoff, retry_after_seconds
from ...shared.ozon_page_parser import _detect_antibot_challenge
from .models import amount

logger = logging.getLogger("erp.patrol.browser_worker")

# 对外的失败/拦截文案（jobs._record 写入 patrol_snapshots.error / patrol_run_items.error）。
ERR_INVALID_SKU = "缺少有效的 Ozon SKU"
ERR_NOT_FOUND = "未找到 Ozon 商品"
ERR_SOLD_OUT = "商品已售罄/下架"
ERR_PAGE_TIMEOUT = "等待 Ozon 商品页超时"
ERR_ANTIBOT = "Ozon 反爬拦截/验证未通过"
ERR_HUMAN_TIMEOUT = "等待人工验证超时"
ERR_NO_OFFERS = "未取得有效的卖家报价数据，请核对页面结构"
ERR_BROWSER_UNAVAILABLE = "ERP 独立浏览器（Camoufox）不可用"
ERR_NAVIGATION = "Ozon 商品页跳转/导航异常，页面内容读取失败，请稍后重试"
ERR_QUERY_FAILED = "查询 Ozon 报价异常"

HUMAN_VERIFY_MESSAGE = "请在 ERP 独立浏览器（Camoufox）中完成 Ozon 验证"

_SKU_RE = re.compile(r"^[0-9]{5,20}$")
_BATCH_ATTEMPTS = 3
_BATCH_REQUEST_TIMEOUT_MS = 25000
_BATCH_REQUEST_TIMEOUT_MIN_MS = 5000
_BATCH_REQUEST_TIMEOUT_MAX_MS = 60000
_DEFAULT_BATCH_SIZE = 10
_DEFAULT_FETCH_CONCURRENCY = 5
_DEFAULT_PDP_CONCURRENCY = 5
_DEFAULT_OFFERS_CONCURRENCY = 10
_OFFERS_PATH = "/modal/otherOffersFromSellers?product_id=__SKU__&sort=price&page_changed=true"
# Ozon offers modal 空态固定标题：在售但没有任何其他卖家时，modal 只返回该标题、
# 排序组件和分隔条，不返回 webSellerList-*。售罄商品 modal 也具有同样空态，
# 必须结合 PDP 已确认在售且归属本 SKU（有效本店价 own）才能判 0 跟卖。
_EMPTY_OFFERS_TITLE = "Другие предложения от продавцов на Ozon"
# 与 Ozon 页面自身接口请求一致的最小稳定头；不带会随前端发布变化的版本号。
_BATCH_HEADERS = {
    "Accept": "application/json",
    "x-o3-language": "ru",
    "x-o3-app-name": "dweb_client",
}

# 保持页面上下文内同源只读请求，只传回报价组件和可选的本店价格。
_SCRIPT = """(async () => {
    if (location.origin !== 'https://www.ozon.ru') return {http: 403};
    const path = '__OFFERS_PATH__';
    const response = await fetch('/api/entrypoint-api.bx/page/json/v2?url=' + encodeURIComponent(path),
        {method: 'GET', mode: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(15000)});
    if (!response.ok) return {http: response.status};
    const data = await response.json();
    const price = document.querySelector('[id^="state-webPrice-"]');
    const own = JSON.parse(price?.getAttribute('data-state') || '{}');
    return {widgetStates: data.widgetStates, sellers: data.sellers, offers: data.offers,
            own: {cardPrice: own.cardPrice, sprice: own.price, originalPrice: own.originalPrice,
                  isAvailable: own.isAvailable}};
})()""".replace("__OFFERS_PATH__", _OFFERS_PATH)

# 同一健康页面内批量并发查询：phase='pdp' 取该 SKU 自己的 webPrice（本店价），
# phase='offers' 取跟卖报价。一次最多发 concurrency 个同源只读 GET；只有会话级
# 异常（挑战/401/403/429/HTML/结构异常）才停止发起队列里的新请求，由 Python 重开
# 页面重试；单请求超时/网络抖动不阻塞队列，由 Python 只重试该 SKU。
# 绝不把当前打开的页面 DOM 价格套用到整批 SKU。
_BATCH_SCRIPT = r"""async (arg) => {
    const skus = (arg && arg.skus) || [];
    const mode = (arg && arg.mode) || 'pdp';
    const concurrency = Math.max(1, Number((arg && arg.concurrency) || 1));
    const timeoutMs = Number((arg && arg.timeoutMs) || 25000);
    const headers = (arg && arg.headers) || {};
    const challengeRe = /antibot|captcha|challenge|доступ ограничен|verify you are human|access restricted/i;
    if (location.origin !== 'https://www.ozon.ru' || challengeRe.test(document.title || '')) {
        return skus.map(() => ({challenge: true}));
    }
    const results = {};
    let cursor = 0;
    let stop = false;
    const sessionError = (r) => !!(r && (r.challenge || r.html || r.structural ||
        r.http === 401 || r.http === 403 || r.http === 429));
    async function one(sku) {
        const isPdp = mode === 'pdp';
        const target = isPdp
            ? '/product/' + encodeURIComponent(sku) + '/'
            : '/modal/otherOffersFromSellers?product_id=' + encodeURIComponent(sku) + '&sort=price&page_changed=true';
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeoutMs);
        try {
            const response = await fetch('/api/entrypoint-api.bx/page/json/v2?url=' + encodeURIComponent(target), {
                method: 'GET', mode: 'same-origin', redirect: 'manual', headers: headers, signal: controller.signal,
            });
            if (response.type === 'opaqueredirect') return {redirect: true};
            if (!response.ok) {
                return {http: response.status, retryAfter: response.headers.get('Retry-After')};
            }
            const text = await response.text();
            if (text.trimStart().startsWith('<')) {
                return challengeRe.test(text.slice(0, 4096)) ? {challenge: true} : {html: true};
            }
            let data;
            try { data = JSON.parse(text); } catch (e) { return {html: true}; }
            if (!data || typeof data !== 'object' || Array.isArray(data)) return {structural: true};
            if (data.challenge) return {challenge: true};
            if (data.redirect) return {redirect: true};
            const info = data.pageInfo || {};
            const ws = data.widgetStates;
            if (!ws || typeof ws !== 'object' || Array.isArray(ws)) return {structural: true};
            if (!isPdp) {
                if (info.pageType !== 'modal') return {structural: true};
                return {widgetStates: ws, sellers: data.sellers, offers: data.offers};
            }
            let pathname = '';
            try { pathname = new URL(String(info.url || ''), location.origin).pathname; } catch (e) {}
            const match = pathname.match(/\/product\/(?:.*-)?(\d+)\/?$/);
            const returnedId = match ? match[1] : '';
            const analytics = info.analyticsInfo && info.analyticsInfo.sku != null
                ? String(info.analyticsInfo.sku) : '';
            if (info.pageType !== 'pdp' || returnedId !== sku || (analytics && analytics !== sku)) {
                return {fallback: true};
            }
            let price = null;
            for (const key of Object.keys(ws)) {
                if (key.toLowerCase().startsWith('webprice-')) {
                    const value = ws[key];
                    try { price = typeof value === 'string' ? JSON.parse(value) : value; } catch (e) { price = null; }
                    if (price) break;
                }
            }
            if (!price || typeof price !== 'object' || price.isAvailable === false) return {fallback: true};
            return {own: {cardPrice: price.cardPrice, sprice: price.price, originalPrice: price.originalPrice}};
        } catch (error) {
            if (controller.signal.aborted) return {timeout: true};
            return {network: true};
        } finally {
            clearTimeout(timer);
        }
    }
    async function worker() {
        while (!stop && cursor < skus.length) {
            const sku = skus[cursor++];
            let result;
            try { result = await one(sku); } catch (e) { result = {network: true}; }
            results[sku] = result;
            if (sessionError(result)) stop = true;
        }
    }
    const workers = [];
    for (let i = 0; i < Math.min(concurrency, skus.length); i++) workers.push(worker());
    await Promise.all(workers);
    return skus.map((sku) => results[sku] || null);
}"""

# 只读页面状态探测：URL/title/state 节点/售罄与挑战标记；不读 cookie/localStorage，不发网络请求。
_PAGE_PROBE_SCRIPT = r"""(() => {
  const href = location.href || '';
  const title = document.title || '';
  let path = '';
  let productIdQuery = '';
  try {
    const u = new URL(href);
    path = u.pathname || '';
    productIdQuery = u.searchParams.get('product_id') || '';
  } catch (e) {}
  const body = ((document.body && document.body.innerText) || '');
  const nodes = document.querySelectorAll('[id^="state-"]');
  const stateNodeCount = nodes.length;
  let productMarkers = !!document.querySelector('[data-widget="webPrice"],[data-widget="webGallery"],[data-widget="webProductHeading"]');
  if (!productMarkers) {
    for (const el of nodes) {
      if (/^state-(webPrice|webGallery|webProductHeading|webCurrentSeller)/.test(el.id || '')) {
        productMarkers = true;
        break;
      }
    }
  }
  const head = body.trim().slice(0, 500).toLowerCase();
  const challengeMarkers = /(я не робот|подтвердите, что вы не робот|доступ ограничен|access restricted|verify you are human|antibot challenge)/.test(head);
  const soldOut = /(товар закончился|нет в наличии|товар недоступен|распродано|снят с продажи)/i.test(body);
  return JSON.stringify({
    href, title, path, readyState: document.readyState || '',
    stateNodeCount, bodyTextLength: body.trim().length, bodyHead: body.trim().slice(0, 160),
    productMarkers, challengeMarkers, soldOut, productIdQuery
  });
})()"""

_CHALLENGE_TITLE_MARKERS = (
    "antibot", "challenge", "captcha", "доступ ограничен", "access restricted",
    "verify you are human",
)
_CHALLENGE_PATH_MARKERS = ("/antibot", "/challenge", "/captcha")


def _env_float(name: str, default: float) -> float:
    try:
        return float(str(os.getenv(name, "")).strip() or default)
    except (TypeError, ValueError):
        return default


def _resolve_camoufox_executable() -> str | None:
    """与智选独立浏览器采集共用同一套 camoufox.exe 定位逻辑。"""
    return ozon_enricher._resolve_camoufox_executable()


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
    # 空数组是合法的「0 个跟卖」；完全没有卖家列表结构时由 parse 结合明确空态与
    # 已确认本店价判定，无法确认的空结构仍失败。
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


def _confirmed_own(own) -> bool:
    """已确认在售的本店价：PDP JSON 的 webPrice 或商品页 DOM state-webPrice。"""
    if not isinstance(own, dict) or own.get("isAvailable") is False:
        return False
    return amount(own.get("cardPrice")) is not None and amount(own.get("sprice")) is not None


def _is_empty_offers_modal(data) -> bool:
    """识别 Ozon「在售但没有任何其他卖家」时 offers modal 的固定空态结构。

    实测（6523174470 / 6102793210 / 6102794762）HTTP 200、pageType=modal，
    widgetStates 仅有 separator、标题 textBlock（Другие предложения от продавцов
    на Ozon）和排序组件 webSellersSortSwitcher，完全没有 webSellerList-*。
    售罄商品（6523353157）的 modal 也是同样空态，所以调用方必须同时满足
    ``_confirmed_own``（PDP 已确认在售且归属本 SKU）才可判 0 跟卖；
    webSellerList 存在但损坏、或缺少标题/排序组件的未知结构不算空态。
    """
    if not isinstance(data, dict):
        return False
    widgets = data.get("widgetStates")
    if not isinstance(widgets, dict):
        return False
    has_title = False
    has_sort = False
    for key, state in widgets.items():
        if not isinstance(key, str):
            continue
        low = key.lower()
        if low.startswith("websellerlist"):
            return False
        payload = _widget_state(state)
        if payload is None:
            if low.startswith(("textblock", "websellerssortswitcher")):
                return False
            continue
        if low.startswith("textblock"):
            body = payload.get("body")
            text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)
            if _EMPTY_OFFERS_TITLE in re.sub(r"\s+", " ", text):
                has_title = True
        elif low.startswith("websellerssortswitcher"):
            tabs = payload.get("tabs")
            if isinstance(tabs, list) and tabs:
                has_sort = True
    return has_title and has_sort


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
    try:
        rows = _offers(data)
    except ValueError:
        # 在售无其他卖家：offers modal 为固定空态且本店价已确认有效 → 0 跟卖；
        # 其余缺 sellerList 的未知/异常结构保持解析失败。
        if not (_confirmed_own(data.get("own")) and _is_empty_offers_modal(data)):
            raise
        rows = []
    sellers = []
    for row in rows:
        if row.get("isSelf") is True or str(row.get("sku")) == sku:
            continue
        sellers.append(_seller(row, rate))
    own = data.get("own") or {}
    prices = {k: str(own[k]) for k in ("cardPrice", "sprice", "originalPrice") if amount(own.get(k)) is not None}
    return {"status": "success", "sellers": sellers, "own": prices}


def _retry_outcome(status, error, *, code="", scope="item", retry_after=0.0):
    return {
        "_kind": "retry", "status": status, "error": error, "code": code,
        "scope": scope, "retry_after": retry_after,
    }


def _batch_outcome(data, sku, rate, phase, own=None):
    """把页面批量脚本返回的一行映射为最终结果 / fallback / 可重试异常。

    - 挑战、401/403/429、HTML/结构异常属于会话级异常（scope=session）：停止新请求、
      重开页面并重试；
    - 单请求超时/网络抖动（scope=item）：只在健康页面重试该 SKU，不阻断其余结果、
      不触发重开页面；
    - 重定向/404 或 PDP 取不到本店价返回 fallback，交给原有逐页流程判定售罄/未找到；
    - 合法 modal 且为 Ozon 固定空态（标题 textBlock + webSellersSortSwitcher、无
      webSellerList）且 PDP 已确认在售本店价时判成功 0 跟卖；结构异常仍如实失败。
    """
    if data is None or not isinstance(data, dict):
        # 脚本因会话异常停止后，未发出的 SKU 为 null；需要会话恢复后重试用。
        return _retry_outcome("failed", ERR_QUERY_FAILED, scope="session")
    if data.get("challenge"):
        return _retry_outcome("blocked", ERR_ANTIBOT, code="antibot", scope="session")
    if data.get("timeout"):
        return _retry_outcome("failed", ERR_PAGE_TIMEOUT, code="timeout", scope="item")
    if data.get("network"):
        return _retry_outcome("failed", ERR_QUERY_FAILED, scope="item")
    if data.get("html") or data.get("structural"):
        return _retry_outcome("failed", ERR_QUERY_FAILED, scope="session")
    retry_after = retry_after_seconds(data.get("retryAfter")) or 0.0
    http = data.get("http")
    if data.get("redirect") or http == 404:
        return {"_kind": "fallback"}
    if http in (401, 403, 429):
        return _retry_outcome(
            "blocked", "Ozon 拦截了报价查询", code="blocked",
            scope="session", retry_after=retry_after,
        )
    if http not in (None, 200):
        return _retry_outcome(
            "failed", f"Ozon 报价接口返回 HTTP {http}", code="http",
            scope="item", retry_after=retry_after,
        )
    if data.get("fallback"):
        return {"_kind": "fallback"}
    if phase == "pdp":
        source = data.get("own")
        if not isinstance(source, dict):
            return {"_kind": "fallback"}
        if amount(source.get("cardPrice")) is None or amount(source.get("sprice")) is None:
            return {"_kind": "fallback"}
        prices = {
            k: str(source[k]) for k in ("cardPrice", "sprice", "originalPrice")
            if amount(source.get(k)) is not None
        }
        return {"_kind": "final", "status": "own", "own": prices}
    widgets = data.get("widgetStates")
    if not isinstance(widgets, dict):
        return _retry_outcome("failed", ERR_QUERY_FAILED)
    try:
        result = parse({
            "widgetStates": widgets, "sellers": data.get("sellers"),
            "offers": data.get("offers"), "own": own or {},
        }, sku, rate)
    except (TypeError, AttributeError, ValueError):
        return {"_kind": "final", "status": "failed", "error": ERR_NO_OFFERS}
    return {"_kind": "final", **result}


# ---------------------------------------------------------------------------
# 页面状态判定与日志辅助
# ---------------------------------------------------------------------------
def _usable_origin(href) -> bool:
    """售罄/未找到回退落地页仍属于同源 Ozon 页面时，可直接复用来批量查协议。"""
    try:
        parts = urlsplit(str(href or ""))
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "").lower() == "www.ozon.ru"


def _safe_url(url) -> str:
    """日志只保留 scheme://host/path，去掉 query 与 fragment（避免敏感参数落盘）。"""
    try:
        parts = urlsplit(str(url or ""))
        host = parts.hostname or ""
        try:
            port = parts.port
        except ValueError:
            port = None
        if port:
            host = f"{host}:{port}"
        return f"{parts.scheme}://{host}{parts.path}"[:200]
    except Exception:  # noqa: BLE001 - 仅用于日志展示
        return str(url or "")[:200]


def _log_failure(sku, code, error, info=None, exc=None):
    info = info if isinstance(info, dict) else {}
    url = _safe_url(info.get("href") or "")
    title = str(info.get("title") or "").strip()[:80]
    if exc is not None:
        logger.warning(
            "[patrol] SKU %s 报价查询失败 code=%s error=%s url=%s title=%s detail=%s",
            sku, code, error, url or "-", title or "-", type(exc).__name__ if isinstance(exc, Exception) else str(exc)[:200],
        )
    else:
        logger.warning(
            "[patrol] SKU %s 报价查询失败 code=%s error=%s url=%s title=%s",
            sku, code, error, url or "-", title or "-",
        )


def _result_code(result) -> str:
    status = str(result.get("status") or "")
    error = str(result.get("error") or "")
    if status == "blocked":
        if error == ERR_HUMAN_TIMEOUT:
            return "captcha"
        if error == ERR_ANTIBOT:
            return "antibot"
        return "blocked"
    return {
        ERR_SOLD_OUT: "sold_out",
        ERR_NOT_FOUND: "not_found",
        ERR_NO_OFFERS: "parse_error",
        ERR_PAGE_TIMEOUT: "timeout",
        ERR_NAVIGATION: "navigation",
        ERR_INVALID_SKU: "invalid_sku",
        ERR_QUERY_FAILED: "error",
    }.get(error, status or "failed")


def _log_batch_outcome(sku, result):
    status = result.get("status")
    if status == "success":
        logger.info(
            "[patrol] SKU %s 报价查询成功：%d 条跟卖",
            sku, len(result.get("sellers") or []),
        )
    elif status != "skipped":
        _log_failure(sku, _result_code(result), str(result.get("error") or ""))


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _is_timeout_error(exc) -> bool:
    if exc is None:
        return False
    if "timeout" in type(exc).__name__.lower():
        return True
    text = str(exc).lower()
    return "timeout" in text or "timed out" in text


def _cancelled(cancel) -> bool:
    return bool(cancel.is_set()) if cancel is not None else False


def _check_cancel(cancel):
    if _cancelled(cancel):
        raise _Cancelled()


def _backoff(attempt, retry_after, cancel):
    delay = max(retry_after, adaptive_backoff(attempt, jitter=False))
    deadline = time.monotonic() + delay
    while (remaining := deadline - time.monotonic()) > 0:
        _check_cancel(cancel)
        time.sleep(min(remaining, 0.5))


def _notify(notify, value):
    if notify is None:
        return
    try:
        notify(value)
    except Exception as exc:  # noqa: BLE001 - 回调异常不影响采集
        logger.debug("[patrol] notify 回调异常: %s", exc)


def _challenge_reason(info):
    """返回反爬/验证页原因；正常页面返回 None。

    注意：Camoufox 过盾后最终 PDP URL 仍可能保留 ``?__rr=1&abt_att=1`` 参数，
    只要标题/正文已不是验证页，就不能仅凭 URL 里的 ``__rr`` 判为挑战页。
    """
    href = str(info.get("href") or "")
    try:
        path_l = (urlsplit(href).path or "").lower()
    except ValueError:
        path_l = ""
    if any(marker in path_l for marker in _CHALLENGE_PATH_MARKERS):
        return "页面重定向至验证地址"
    title = str(info.get("title") or "")
    title_l = title.lower()
    if any(marker in title_l for marker in _CHALLENGE_TITLE_MARKERS):
        return f"页面标题: {title.strip()[:80] or 'unknown'}"
    if info.get("challengeMarkers"):
        return "页面出现验证标记"
    return None


def _classify_page(info, sku):
    """把页面探测结果归类为 challenge / product / sold_out / not_found / loading。"""
    href = str(info.get("href") or "")
    try:
        path = (urlsplit(href).path or "").lower()
    except ValueError:
        path = ""
    challenge = _challenge_reason(info)
    if challenge:
        return "challenge", challenge
    if "/product/" in path:
        if sku and sku not in href.lower():
            return "not_found", "已跳转到其他商品页"
        state_count = _as_int(info.get("stateNodeCount"))
        body_len = _as_int(info.get("bodyTextLength"))
        product_markers = bool(info.get("productMarkers"))
        ready_state = str(info.get("readyState") or "").lower()
        if product_markers and state_count >= 5 and body_len >= 80:
            return "product", ""
        if state_count >= 10 and body_len >= 80 and ready_state in ("interactive", "complete"):
            return "product", ""
        return "loading", ""
    if "/search" in path or "/category" in path or path.rstrip("/") == "":
        query_sku = str(info.get("productIdQuery") or "").strip()
        # 售罄/下架：Ozon 常把 /product/<sku>/ 重定向到 /search?...&product_id=<sku>，
        # 页面出现「Товар закончился」等不可售标记，或跳转 URL 明确携带该 SKU。
        if info.get("soldOut") or (query_sku and query_sku == sku):
            return "sold_out", ""
        return "not_found", ""
    return "not_found", "页面跳转到非商品页"


class _Cancelled(Exception):
    pass


class _FetchFailure(Exception):
    def __init__(self, status, error, code, info=None, exc=None):
        super().__init__(error)
        self.status = status
        self.error = error
        self.code = code
        self.info = info
        self.exc = exc


class _SessionUnavailable(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.message = message
        self.code = code


# ---------------------------------------------------------------------------
# Camoufox 独立浏览器报价抓取会话（一次巡查 run 复用同一浏览器/页面）
# ---------------------------------------------------------------------------
class PatrolQuoteFetcher:
    """复用同一个 Camoufox 浏览器与页面，在页面内分批查询 Ozon 跟卖报价。

    - 懒启动：首次查询有效 SKU 时才启动浏览器，并在整个会话期间持有
      ``ozon_enricher._LOCK``，避免与智选独立浏览器采集同时抢窗口；
    - 页面协议并发批量查询为主，疑似售罄/未找到/协议异常回退到逐页流程；
    - 单 SKU 失败不阻断后续 SKU（会话被拦截时停止继续请求并按 blocked 记录）；
    - 取消通过 ``cancel.is_set()`` 在等待/人工验证轮询及批次之间响应。
    """

    def __init__(
        self,
        *,
        ready_timeout: float | None = None,
        human_timeout: float | None = None,
        goto_timeout: float | None = None,
        poll_interval: float | None = None,
        batch_size: int | None = None,
        fetch_concurrency: int | None = None,
        pdp_concurrency: int | None = None,
        offers_concurrency: int | None = None,
        request_timeout_ms: int | None = None,
    ):
        self.ready_timeout = float(
            ready_timeout if ready_timeout is not None
            else _env_float("PATROL_CAMOUFOX_READY_TIMEOUT", 30.0)
        )
        self.human_timeout = float(
            human_timeout if human_timeout is not None
            else _env_float("PATROL_CAMOUFOX_HUMAN_TIMEOUT", 120.0)
        )
        self.goto_timeout = float(
            goto_timeout if goto_timeout is not None
            else _env_float("PATROL_CAMOUFOX_GOTO_TIMEOUT", 35.0)
        )
        self.poll_interval = float(
            poll_interval if poll_interval is not None
            else _env_float("PATROL_CAMOUFOX_POLL_INTERVAL", 0.5)
        )
        self.batch_size = (
            env_int("PATROL_BATCH_SIZE", _DEFAULT_BATCH_SIZE, 1, 10)
            if batch_size is None else max(1, min(10, int(batch_size)))
        )
        raw_fetch = str(os.getenv("PATROL_FETCH_CONCURRENCY", "")).strip()
        if fetch_concurrency is not None:
            self.fetch_concurrency = max(1, min(10, int(fetch_concurrency)))
            fetch_explicit = True
        else:
            self.fetch_concurrency = env_int(
                "PATROL_FETCH_CONCURRENCY", _DEFAULT_FETCH_CONCURRENCY, 1, 10,
            )
            fetch_explicit = bool(raw_fetch)
        # 旧的 PATROL_FETCH_CONCURRENCY 仍可作为两阶段共同回退值；未显式设置时
        # 默认 PDP 5 / offers 10（实测 offers 10 并发稳定且更快）。
        pdp_default = self.fetch_concurrency if fetch_explicit else _DEFAULT_PDP_CONCURRENCY
        offers_default = self.fetch_concurrency if fetch_explicit else _DEFAULT_OFFERS_CONCURRENCY
        self.pdp_concurrency = (
            max(1, min(10, int(pdp_concurrency))) if pdp_concurrency is not None
            else env_int("PATROL_PDP_CONCURRENCY", pdp_default, 1, 10)
        )
        self.offers_concurrency = (
            max(1, min(10, int(offers_concurrency))) if offers_concurrency is not None
            else env_int("PATROL_OFFERS_CONCURRENCY", offers_default, 1, 10)
        )
        self.request_timeout_ms = (
            env_int("PATROL_REQUEST_TIMEOUT_MS", _BATCH_REQUEST_TIMEOUT_MS,
                    _BATCH_REQUEST_TIMEOUT_MIN_MS, _BATCH_REQUEST_TIMEOUT_MAX_MS)
            if request_timeout_ms is None
            else max(_BATCH_REQUEST_TIMEOUT_MIN_MS, min(_BATCH_REQUEST_TIMEOUT_MAX_MS, int(request_timeout_ms)))
        )
        self._ready = False
        self._manager = None
        self._browser = None
        self._page = None
        self._lock_held = False
        self._browser_error = ""
        self._browser_error_code = ""
        self._blocked_error = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # ---- 浏览器生命周期 -------------------------------------------------
    def _acquire_browser_lock(self, cancel) -> bool:
        if self._lock_held:
            return True
        while not _cancelled(cancel):
            if ozon_enricher._LOCK.acquire(timeout=0.5):
                self._lock_held = True
                if _cancelled(cancel):
                    self._release_browser_lock()
                    return False
                return True
        return False

    def _release_browser_lock(self) -> None:
        if not self._lock_held:
            return
        self._lock_held = False
        try:
            ozon_enricher._LOCK.release()
        except RuntimeError:
            logger.debug("[patrol] Camoufox 全局锁释放异常（可能已释放）")

    def _ensure_page(self, cancel):
        if self._page is not None:
            return self._page
        if self._browser_error:
            raise _SessionUnavailable(self._browser_error, self._browser_error_code)
        exe = _resolve_camoufox_executable()
        if not exe:
            self._browser_error = f"{ERR_BROWSER_UNAVAILABLE}：未找到执行文件"
            self._browser_error_code = "no_browser"
            raise _SessionUnavailable(self._browser_error, self._browser_error_code)
        if not self._acquire_browser_lock(cancel):
            raise _Cancelled()
        manager = None
        try:
            manager = ozon_enricher._camoufox_launch(exe)
            browser = manager.__enter__()
            page = browser.new_page()
        except Exception as exc:
            if manager is not None:
                try:
                    manager.__exit__(None, None, None)
                except Exception:  # noqa: BLE001 - 清理失败不覆盖启动错误
                    pass
            self._release_browser_lock()
            logger.warning("[patrol] ERP 独立浏览器（Camoufox）启动失败 exe=%s: %s", exe, exc)
            self._browser_error = f"{ERR_BROWSER_UNAVAILABLE}：启动失败"
            self._browser_error_code = "browser_error"
            raise _SessionUnavailable(self._browser_error, self._browser_error_code) from exc
        self._manager, self._browser, self._page = manager, browser, page
        return page

    def close(self) -> None:
        manager = self._manager
        self._ready = False
        self._manager = self._browser = self._page = None
        if manager is not None:
            try:
                manager.__exit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - 关闭失败只记录
                logger.warning("[patrol] 关闭 ERP 独立浏览器（Camoufox）异常: %s", exc)
        self._release_browser_lock()

    # ---- 页面探测与等待 -------------------------------------------------
    def _probe(self, page, sku):
        raw = ozon_enricher._evaluate_with_navigation_retry(page, _PAGE_PROBE_SCRIPT, sku)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return None
        return raw if isinstance(raw, dict) else None

    def _wait_for_human(self, page, sku, url, notify, cancel):
        """遇到需要人工完成的 Ozon 验证：通知前端等待并在有限时间内轮询清除。"""
        _notify(notify, {
            "needHuman": True, "reason": "antibot_challenge", "sku": sku,
            "message": HUMAN_VERIFY_MESSAGE, "tabUrl": url,
        })
        deadline = time.monotonic() + self.human_timeout
        last_info = None
        while True:
            if _cancelled(cancel):
                raise _Cancelled()
            if time.monotonic() >= deadline:
                _notify(notify, None)
                raise _FetchFailure("blocked", ERR_HUMAN_TIMEOUT, "captcha", last_info)
            ozon_enricher._safe_wait(page, max(10, int(self.poll_interval * 1000)))
            try:
                info = self._probe(page, sku)
            except Exception as exc:  # noqa: BLE001 - 导航中的读取失败继续轮询
                if ozon_enricher._is_navigation_error(exc) or _is_timeout_error(exc):
                    continue
                raise
            if info is not None:
                last_info = info
                if not _challenge_reason(info):
                    _notify(notify, None)
                    return info

    def _wait_for_page(self, page, sku, url, notify, cancel):
        """返回 (verdict, info)；verdict 为 product / sold_out / not_found，或抛出 _FetchFailure。"""
        try:
            ozon_enricher._wait_for_challenge_to_clear(page, sku)
        except Exception as exc:  # noqa: BLE001 - 导航/超时异常交由后续探测兜底
            if not (ozon_enricher._is_navigation_error(exc) or _is_timeout_error(exc)):
                raise
        if _cancelled(cancel):
            raise _Cancelled()

        initial = None
        try:
            initial = self._probe(page, sku)
        except Exception as exc:  # noqa: BLE001
            if not (ozon_enricher._is_navigation_error(exc) or _is_timeout_error(exc)):
                raise
        if initial is not None and _challenge_reason(initial):
            self._wait_for_human(page, sku, url, notify, cancel)

        if _cancelled(cancel):
            raise _Cancelled()
        try:
            ozon_enricher._wait_for_state_widgets(page, sku)
        except Exception as exc:  # noqa: BLE001
            if not (ozon_enricher._is_navigation_error(exc) or _is_timeout_error(exc)):
                raise
        ozon_enricher._safe_wait(page, 400)
        if _cancelled(cancel):
            raise _Cancelled()

        deadline = time.monotonic() + self.ready_timeout
        while True:
            info = None
            last_error = None
            try:
                info = self._probe(page, sku)
            except Exception as exc:  # noqa: BLE001
                if ozon_enricher._is_navigation_error(exc) or _is_timeout_error(exc):
                    last_error = exc
                else:
                    raise
            if info is not None:
                verdict, detail = _classify_page(info, sku)
                if verdict == "challenge":
                    self._wait_for_human(page, sku, url, notify, cancel)
                    deadline = time.monotonic() + self.ready_timeout
                    continue
                if verdict in ("product", "sold_out", "not_found"):
                    return verdict, info, detail
            if time.monotonic() >= deadline:
                if last_error is not None and ozon_enricher._is_navigation_error(last_error):
                    raise _FetchFailure("failed", ERR_NAVIGATION, "navigation", info, last_error)
                if info is not None:
                    blocked_reason = _detect_antibot_challenge(
                        str(info.get("href") or ""), str(info.get("title") or ""),
                        _as_int(info.get("stateNodeCount")), _as_int(info.get("bodyTextLength")),
                    )
                    if blocked_reason:
                        raise _FetchFailure(
                            "blocked", ERR_ANTIBOT, "antibot", info, blocked_reason
                        )
                raise _FetchFailure("failed", ERR_PAGE_TIMEOUT, "timeout", info, last_error)
            if _cancelled(cancel):
                raise _Cancelled()
            ozon_enricher._safe_wait(page, max(10, int(self.poll_interval * 1000)))

    def _open_product(self, page, sku, notify, cancel):
        """首次打开、异常恢复和逐页回退共用相同的等待与判定。"""
        self._ready = False
        _check_cancel(cancel)
        url = f"https://www.ozon.ru/product/{sku}/"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=int(self.goto_timeout * 1000))
        except Exception as exc:
            if ozon_enricher._is_navigation_error(exc):
                logger.debug("[patrol] SKU %s goto 遇到导航重定向，继续等待页面稳定", sku)
            elif _is_timeout_error(exc):
                raise _FetchFailure("failed", ERR_PAGE_TIMEOUT, "timeout") from exc
            else:
                raise
        _check_cancel(cancel)
        verdict, info, detail = self._wait_for_page(page, sku, url, notify, cancel)
        _check_cancel(cancel)
        if verdict == "sold_out":
            # 售罄常落在同源 /search 页；该页面仍是健康的 Ozon 会话，可直接供协议批量查询复用，
            # 避免下一批无谓 goto；非 www.ozon.ru 落地页则保持未就绪。
            self._ready = _usable_origin((info or {}).get("href"))
            raise _FetchFailure("failed", ERR_SOLD_OUT, "sold_out", info)
        if verdict == "not_found":
            self._ready = _usable_origin((info or {}).get("href"))
            raise _FetchFailure("failed", ERR_NOT_FOUND, "not_found", info, detail or None)
        self._ready = True
        return info

    def _read_phase(self, phase, skus, rate, notify, cancel, *, prices=None):
        """批量执行一个阶段（pdp=取本店价 / offers=取跟卖）。

        区分两类异常：
        - 会话级（挑战/401/403/429/HTML/结构异常）：页面脚本停止发起新请求，下一次
          尝试退避后重新打开健康商品页（必要时人工验证）再重试受影响的 SKU；
        - 单请求超时/网络抖动：不阻断同批其他结果，也不触发重开页面，只在当前健康
          页面单独重试这些 SKU（最多 ``_BATCH_ATTEMPTS`` 次）。

        返回 ``{sku: outcome}``：outcome 的 ``_kind`` 为 final / fallback / retry，
        retry 仅在重试次数耗尽后落到最终 failed/blocked 结果。
        """
        pending = list(dict.fromkeys(skus))
        results = {}
        last = {}
        concurrency = self.pdp_concurrency if phase == "pdp" else self.offers_concurrency
        for attempt in range(_BATCH_ATTEMPTS):
            if not pending:
                break
            _check_cancel(cancel)
            retry_after = 0.0
            try:
                page = self._ensure_page(cancel)
                # 首次查询或异常恢复：打开商品页并等待挑战清除/人工验证。首件也可能
                # 已售罄/下架，逐一排除；落地页若仍是同源 Ozon 页面则可直接沿用。
                while pending and not self._ready:
                    sku = pending[0]
                    try:
                        self._open_product(page, sku, notify, cancel)
                    except _FetchFailure as exc:
                        if exc.code in ("sold_out", "not_found"):
                            results[sku] = {"status": exc.status, "error": exc.error}
                            pending.pop(0)
                            continue
                        raise
                if not pending:
                    break
                _check_cancel(cancel)
                rows = page.evaluate(_BATCH_SCRIPT, {
                    "skus": pending, "mode": phase,
                    "concurrency": concurrency,
                    "timeoutMs": self.request_timeout_ms,
                    "headers": _BATCH_HEADERS,
                })
                _check_cancel(cancel)
                if not isinstance(rows, list) or len(rows) != len(pending):
                    rows = [None] * len(pending)
                next_pending = []
                session_retry = False
                for sku, data in zip(pending, rows):
                    own = prices.get(sku) if prices is not None else None
                    outcome = _batch_outcome(data, sku, rate, phase, own)
                    kind = outcome.pop("_kind", "final")
                    if kind == "retry":
                        retry_after = max(retry_after, float(outcome.pop("retry_after", 0.0) or 0.0))
                        scope = outcome.pop("scope", "item")
                        last[sku] = outcome
                        next_pending.append(sku)
                        if scope == "session":
                            session_retry = True
                    elif kind == "fallback":
                        results[sku] = {"status": "fallback"}
                    else:
                        results[sku] = outcome
                pending = next_pending
                if pending:
                    if session_retry:
                        self._ready = False
                        logger.warning(
                            "[patrol] %s 批量查询第 %d 次会话异常，已停止发起后续请求，待重开页面重试 %d 个 SKU：%s",
                            phase, attempt + 1, len(pending), last[pending[0]]["error"],
                        )
                    else:
                        logger.warning(
                            "[patrol] %s 批量查询第 %d 次有 %d 个 SKU 超时/网络异常，仅重试这些 SKU：%s",
                            phase, attempt + 1, len(pending), last[pending[0]]["error"],
                        )
            except _Cancelled:
                raise
            except _SessionUnavailable as exc:
                for sku in pending:
                    results[sku] = {"status": "failed", "error": exc.message}
                pending = []
                break
            except _FetchFailure as exc:
                if exc.status == "blocked":  # 人工验证已经完整等待过一次或页面持续反爬
                    self._blocked_error = self._blocked_error or exc.error
                    self._ready = False
                    for sku in pending:
                        results[sku] = {"status": "blocked", "error": exc.error}
                    pending = []
                    break
                for sku in pending:
                    last[sku] = {"status": exc.status, "error": exc.error, "code": exc.code}
                logger.warning(
                    "[patrol] %s 打开商品页失败(code=%s)，第 %d 次，待重试 %d 个 SKU：%s",
                    phase, exc.code, attempt + 1, len(pending), exc.error,
                )
                self._ready = False
            except Exception as exc:
                if ozon_enricher._is_navigation_error(exc):
                    error, code = ERR_NAVIGATION, "navigation"
                    self.close()
                elif _is_timeout_error(exc):
                    error, code = ERR_PAGE_TIMEOUT, "timeout"
                else:
                    error, code = ERR_QUERY_FAILED, "error"
                for sku in pending:
                    last[sku] = {"status": "failed", "error": error, "code": code}
                logger.warning(
                    "[patrol] %s 批量查询第 %d 次异常，待重试 %d 个 SKU：%s（%s）",
                    phase, attempt + 1, len(pending), error, type(exc).__name__,
                )
                self._ready = False
            if pending and attempt + 1 < _BATCH_ATTEMPTS:
                _check_cancel(cancel)
                _backoff(attempt, retry_after, cancel)
        for sku in pending:
            failure = last.get(sku) or {"status": "failed", "error": ERR_QUERY_FAILED}
            result = {"status": failure.get("status") or "failed",
                      "error": failure.get("error") or ERR_QUERY_FAILED}
            results[sku] = result
            if result["status"] == "blocked":
                self._ready = False
                if not self._blocked_error:
                    self._blocked_error = result["error"]
        return results

    def inspect_batch(self, skus, rate, notify=None, cancel=None):
        """按传入顺序返回逐件结果。同批同 SKU 复用报价，落库仍按商品主键。"""
        ordered = [str(s if s is not None else "").strip() for s in skus]
        results = {}
        for sku in ordered:
            if _SKU_RE.fullmatch(sku) or sku in results:
                continue
            results[sku] = {"status": "failed", "error": ERR_INVALID_SKU}
            _log_failure(sku[:32], "invalid_sku", ERR_INVALID_SKU)
        valid = list(dict.fromkeys(s for s in ordered if s not in results))
        try:
            for start in range(0, len(valid), self.batch_size):
                _check_cancel(cancel)
                group = valid[start:start + self.batch_size]
                if self._blocked_error:
                    # 会话已被 Ozon 拦截：剩余 SKU 不再发起任何请求，如实记 blocked。
                    for sku in valid[start:]:
                        outcome = {"status": "blocked", "error": self._blocked_error}
                        results[sku] = outcome
                        _log_batch_outcome(sku, outcome)
                    break
                started = time.monotonic()
                batch = {}
                phased = self._read_phase("pdp", group, rate, notify, cancel)
                own = {}
                for sku in group:
                    outcome = phased.get(sku) or {"status": "failed", "error": ERR_QUERY_FAILED}
                    if outcome.get("status") == "own" and isinstance(outcome.get("own"), dict):
                        own[sku] = outcome["own"]
                    elif outcome.get("status") == "fallback":
                        batch[sku] = {"status": "fallback"}
                    else:
                        batch[sku] = outcome
                if self._blocked_error:
                    # 本阶段已确认会话被拦截：不再为已取到本店价的 SKU 发报价请求。
                    for sku in own:
                        batch[sku] = {"status": "blocked", "error": self._blocked_error}
                    own = {}
                offer_group = [sku for sku in group if sku in own]
                if offer_group:
                    offered = self._read_phase("offers", offer_group, rate, notify, cancel, prices=own)
                    for sku in offer_group:
                        batch[sku] = offered.get(sku) or {"status": "failed", "error": ERR_QUERY_FAILED}
                for sku in group:
                    _check_cancel(cancel)
                    outcome = batch.get(sku) or {"status": "failed", "error": ERR_QUERY_FAILED}
                    if outcome.get("status") == "fallback":
                        if self._blocked_error:
                            # 会话已被拦截时不再逐页重试，避免继续请求 Ozon。
                            outcome = {"status": "blocked", "error": self._blocked_error}
                            _log_batch_outcome(sku, outcome)
                        else:
                            # 重定向/缺价无法区分售罄、未找到和商品页结构差异，走原判定。
                            outcome = self.inspect_sku(sku, rate, notify, cancel)
                    else:
                        _log_batch_outcome(sku, outcome)
                    results[sku] = outcome
                logger.info("[patrol] 批量查询 %d 个 SKU，耗时 %dms", len(group),
                            int((time.monotonic() - started) * 1000))
                if self._blocked_error and any(
                    (results.get(s) or {}).get("status") == "blocked" for s in group
                ):
                    for sku in valid[start + len(group):]:
                        outcome = {"status": "blocked", "error": self._blocked_error}
                        results[sku] = outcome
                        _log_batch_outcome(sku, outcome)
                    break
        except _Cancelled:
            pass
        return [results.get(s, {"status": "skipped"}) for s in ordered]

    # ---- 单 SKU 读取 -----------------------------------------------------
    def inspect_sku(self, sku, rate, notify=None, cancel=None):
        clean_sku = str(sku if sku is not None else "").strip()
        if not _SKU_RE.fullmatch(clean_sku):
            _log_failure(clean_sku[:32], "invalid_sku", ERR_INVALID_SKU)
            return {"status": "failed", "error": ERR_INVALID_SKU}
        if _cancelled(cancel):
            return {"status": "skipped"}
        started = time.monotonic()
        info = None
        try:
            try:
                page = self._ensure_page(cancel)
            except _SessionUnavailable as exc:
                _log_failure(clean_sku, exc.code, exc.message)
                return {"status": "failed", "error": exc.message}
            info = self._open_product(page, clean_sku, notify, cancel)

            # 正常 PDP：页面上下文同源只读 fetch 报价组件（复用 v1.6.1 的 _SCRIPT/parse）。
            script = _SCRIPT.replace("__SKU__", clean_sku)
            try:
                data = ozon_enricher._evaluate_with_navigation_retry(page, script, clean_sku)
            except Exception as exc:  # noqa: BLE001
                if _is_timeout_error(exc):
                    _log_failure(clean_sku, "timeout", ERR_PAGE_TIMEOUT, info, exc)
                    return {"status": "failed", "error": ERR_PAGE_TIMEOUT}
                if ozon_enricher._is_navigation_error(exc):
                    self._ready = False
                    _log_failure(clean_sku, "navigation", ERR_NAVIGATION, info, exc)
                    return {"status": "failed", "error": ERR_NAVIGATION}
                self._ready = False
                raise
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except ValueError:
                    data = None
            try:
                result = parse(data, clean_sku, rate)
            except (TypeError, AttributeError, ValueError):
                if info.get("soldOut") and not info.get("productMarkers"):
                    _log_failure(clean_sku, "sold_out", ERR_SOLD_OUT, info)
                    return {"status": "failed", "error": ERR_SOLD_OUT}
                _log_failure(clean_sku, "parse_error", ERR_NO_OFFERS, info)
                return {"status": "failed", "error": ERR_NO_OFFERS}
            cost_ms = int((time.monotonic() - started) * 1000)
            if result.get("status") == "success":
                logger.info(
                    "[patrol] SKU %s 报价查询成功：%d 条跟卖，耗时 %dms",
                    clean_sku, len(result.get("sellers") or []), cost_ms,
                )
            else:
                _log_failure(
                    clean_sku, str(result.get("status") or "failed"),
                    str(result.get("error") or ""), info,
                )
                if result.get("status") == "blocked":
                    self._ready = False
                    if not self._blocked_error:
                        self._blocked_error = result["error"]
            return result
        except _Cancelled:
            return {"status": "skipped"}
        except _FetchFailure as exc:
            _log_failure(clean_sku, exc.code, exc.error, exc.info or info, exc.exc)
            if exc.status == "blocked":
                self._ready = False
                if not self._blocked_error:
                    self._blocked_error = exc.error
            elif exc.code not in ("sold_out", "not_found"):
                # 售罄/未找到由 _open_product 按落地页 origin 决定是否复用。
                self._ready = False
            return {"status": exc.status, "error": exc.error}
        except Exception as exc:  # noqa: BLE001 - 单条异常不阻断批量
            self._ready = False
            _log_failure(clean_sku, "error", ERR_QUERY_FAILED, info, exc)
            return {"status": "failed", "error": ERR_QUERY_FAILED}


# 测试可替换为 fake fetcher；生产每次巡查 run 通过 open_fetcher 复用同一浏览器会话。
FETCHER_FACTORY = PatrolQuoteFetcher


def open_fetcher() -> PatrolQuoteFetcher:
    return FETCHER_FACTORY()


def inspect_sku(sku, rate, notify=None, cancel=None):
    """单 SKU 兼容入口：独立启动一次 Camoufox，查询后关闭。"""
    fetcher = open_fetcher()
    try:
        return fetcher.inspect_sku(sku, rate, notify, cancel)
    finally:
        fetcher.close()
