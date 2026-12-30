"""Ozon Seller API 共享客户端。

自旧 services/ozon_api.py 平移，作为全系统唯一的 Ozon HTTP 封装：
类目/属性/字典值（category 模块）、商品发布与在线商品（publish/online_products
模块）共用。与旧版的差异：
- 移除未使用的 Flask 依赖；
- 凭据不直接读店铺模型：通过 register_credentials_provider 注册（store 模块
  迁入时注册 DB 版），未注册时回退环境变量 OZON_CLIENT_ID / OZON_API_KEY；
- 文件缓存目录为 backend/data/cache（沿用旧 TTL 策略）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable

import requests

from ..core.config import BACKEND_DIR
from . import concurrency as _concurrency

OZON_API_BASE = "https://api-seller.ozon.ru"

# 只读接口前缀：仅这些请求在 429 时按 Retry-After 有限重试（最多 2 次）；
# 写调用（改价/库存/导入/归档等）不在列表内，永不自动重试 429。
_READ_ONLY_ENDPOINTS = (
    "/v3/product/info/list",
    "/v3/product/list",
    "/v4/product/info/stocks",
    "/v5/product/info/prices",
    "/v1/product/rating-by-sku",
    "/v1/product/info/description",
    "/v1/product/info/attributes",
    "/v1/roles",
    "/v2/warehouse/list",
    "/v2/category/",
    "/v1/description-category/",
)

# 最近一次响应头 Ratelimit-Remaining（仅观测，不用于业务判断）。
LAST_RATE_LIMIT_REMAINING: str | None = None
MAX_429_RETRIES = 2
MAX_429_WAIT_SECONDS = 10.0

CACHE_DIR = BACKEND_DIR / "data" / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

_memory_cache: dict[str, dict[str, Any]] = {}
_memory_cache_lock = threading.RLock()

# Endpoint side-effect classification: unknown endpoints default to a single
# attempt so a newly added write can never be auto-retried accidentally.
_WRITE_ENDPOINTS = {
    "/v3/product/import",
    "/v1/product/attributes/update",
    "/v1/product/archive",
    "/v1/product/unarchive",
    "/v1/product/import/prices",
    "/v2/products/stocks",
    "/v4/posting/fbs/ship",
    "/v2/posting/fbs/cancel",
    "/v2/actions/products/deactivate",
    "/v1/actions/products/update",
}
_READ_ENDPOINTS = {
    "/v1/description-category/tree",
    "/v1/description-category/attribute",
    "/v1/description-category/attribute/values",
    "/v1/description-category/attribute/values/search",
    "/v1/product/import/info",
    "/v3/product/info/list",
    "/v4/product/info/attributes",
    "/v1/product/info/description",
    "/v1/product/rating-by-sku",
    "/v5/product/info/prices",
    "/v4/product/info/stocks",
    "/v4/product/info/limit",
    "/v3/product/list",
    "/v2/warehouse/list",
    "/v1/roles",
    "/v1/finance/cash-flow-statement/list",
    "/v1/finance/balance",
    "/v3/posting/fbs/list",
    "/v3/posting/fbs/get",
    "/v1/actions",
    "/v2/actions/products",
    "/v2/actions/candidates",
}
_READ_RETRY_STATUSES = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524}


def endpoint_mode(endpoint: str) -> str:
    path = str(endpoint or "").split("?", 1)[0].rstrip("/")
    if path in _WRITE_ENDPOINTS:
        return "write"
    if path in _READ_ENDPOINTS:
        return "read"
    return "unknown"


CACHE_TTL = {
    "category_tree": 3600 * 24,
    "attributes": 3600 * 6,
    "attribute_values": 3600 * 24,
}

# 凭据提供函数：fn(store_id) -> (client_id, api_key)
_credentials_provider: Callable[[str | None], tuple[str | None, str | None]] | None = None


def register_credentials_provider(provider: Callable[[str | None], tuple[str | None, str | None]]) -> None:
    global _credentials_provider
    _credentials_provider = provider


class OzonAPIError(Exception):
    """Ozon API 调用异常"""

    def __init__(self, message: str, status_code: int | None = None):
        self.message = message
        self.status_code = status_code
        super().__init__(self.message)


def _get_store_credentials(store_id: str | None = None) -> tuple[str | None, str | None]:
    if _credentials_provider is not None:
        client_id, api_key = _credentials_provider(store_id)
        if client_id and api_key:
            return str(client_id), api_key

    # 环境变量兜底（store 模块迁入前的过渡方式）
    env_client = os.getenv("OZON_CLIENT_ID", "").strip()
    env_key = os.getenv("OZON_API_KEY", "").strip()
    if env_client and env_key:
        return env_client, env_key
    return None, None


def _is_read_only_endpoint(endpoint: str, readonly: bool | None = None) -> bool:
    if readonly is not None:
        return bool(readonly)
    path = str(endpoint or "").split("?", 1)[0]
    return any(path == prefix or path.startswith(prefix) for prefix in _READ_ONLY_ENDPOINTS)


def _retry_after_seconds(resp: Any) -> float:
    headers = getattr(resp, "headers", None) or {}
    raw = None
    try:
        raw = headers.get("Retry-After") or headers.get("retry-after")
    except Exception:
        raw = None
    try:
        value = float(str(raw).strip()) if raw not in (None, "") else 1.0
    except (TypeError, ValueError):
        value = 1.0
    if value < 0:
        value = 0.0
    return min(value, MAX_429_WAIT_SECONDS)


def _call_ozon_api(
    endpoint: str,
    body: dict[str, Any] | None = None,
    client_id=None,
    api_key=None,
    *,
    timeout: float = 45,
    max_attempts: int = 3,
    method: str = "POST",
    readonly: bool | None = None,
) -> dict[str, Any]:
    global LAST_RATE_LIMIT_REMAINING

    if not client_id or not api_key:
        client_id, api_key = _get_store_credentials()

    if not client_id or not api_key:
        raise OzonAPIError("未配置 Ozon API 凭证（店铺管理或 OZON_CLIENT_ID/OZON_API_KEY）", 401)

    headers = {
        "Client-Id": str(client_id),
        "Api-Key": str(api_key),
        "Content-Type": "application/json",
    }

    url = f"{OZON_API_BASE}{endpoint}"
    http_method = str(method or "POST").upper()
    mode = endpoint_mode(endpoint)
    # 显式只读标记（p28 状态回读）纳入只读重试语义；已判定为写接口的绝不重试。
    can_retry = mode == "read" or (readonly is True and mode != "write")
    last_error: str | None = None
    # Writes and unknown endpoints are sent exactly once; only read endpoints
    # use the caller's retry budget for 429/5xx backoff.
    attempts = max(1, int(max_attempts)) if can_retry else 1
    limits = _concurrency.limits()
    store_key = str(client_id or "default")
    slots: list[tuple[str, Any | None, int]] = [
        ("ozon_global", None, int(limits["ozonGlobal"])),
    ]
    if mode == "read":
        slots.append(("ozon_read", store_key, int(limits["ozonStoreRead"])))
    elif mode == "write":
        slots.append(("ozon_write", store_key, int(limits["ozonStoreWrite"])))

    def _send():
        # 显式禁用环境代理（HTTP_PROXY/HTTPS_PROXY）。本机 Clash 的 7897
        # 端口能连 Google，但对 api-seller.ozon.ru 会在 TLS 握手阶段被断开；
        # 直连 Ozon 反而正常。Ozon OpenAPI 必须走直连，不能继承系统代理。
        if http_method == "GET":
            # GET 请求不发送 body（Ozon /v1/actions 等只读接口）。
            return requests.get(
                url,
                headers=headers,
                timeout=timeout,
                proxies={"http": None, "https": None},
            )
        return requests.post(
            url,
            json=body if body is not None else {},
            headers=headers,
            timeout=timeout,
            proxies={"http": None, "https": None},
        )

    try:
        with _concurrency.multi_slots(slots):
            attempt = 0
            rate_limit_retries = 0
            while attempt < attempts:
                try:
                    resp = _send()
                    try:
                        LAST_RATE_LIMIT_REMAINING = (
                            resp.headers.get("Ratelimit-Remaining") if getattr(resp, "headers", None) else None
                        )
                    except Exception:
                        LAST_RATE_LIMIT_REMAINING = None
                    if resp.status_code != 200:
                        # 只读请求遇到 429：按 Retry-After 有限重试（最多 2 次，单次等待上限 10s）。
                        if can_retry and resp.status_code == 429 and rate_limit_retries < MAX_429_RETRIES:
                            rate_limit_retries += 1
                            time.sleep(_retry_after_seconds(resp))
                            continue
                        if (
                            can_retry
                            and resp.status_code != 429
                            and resp.status_code in _READ_RETRY_STATUSES
                            and attempt < attempts - 1
                        ):
                            time.sleep(_concurrency.adaptive_backoff(attempt, None, base=1.0, cap=8.0))
                            attempt += 1
                            continue
                        try:
                            data = resp.json()
                        except ValueError:
                            data = {}
                        message = data.get("message", resp.text) if isinstance(data, dict) else resp.text
                        if resp.status_code == 429:
                            raise OzonAPIError(f"Ozon API 请求过于频繁（HTTP 429）：{message}", 429)
                        raise OzonAPIError(f"Ozon API 错误: {message}", resp.status_code)
                    try:
                        data = resp.json()
                    except ValueError:
                        # 响应不是 JSON（网关错误页/空响应/被中间层改写）：保留原始文本便于定位，
                        # 并给出可读错误，避免笼统的“请求异常: Extra data ...”。
                        snippet = (resp.text or "")[:300]
                        raise OzonAPIError(
                            f"Ozon 返回非 JSON 响应（HTTP {resp.status_code}）：{snippet}", resp.status_code or 502
                        ) from None
                    return data
                except requests.exceptions.Timeout:
                    last_error = "Ozon API 请求超时"
                except requests.exceptions.ConnectionError:
                    last_error = "无法连接 Ozon API 服务器"
                except OzonAPIError:
                    raise
                except requests.exceptions.RequestException as exc:
                    raise OzonAPIError(f"请求异常: {exc}") from None
                if attempt < attempts - 1:
                    time.sleep(_concurrency.adaptive_backoff(attempt, None, base=1.0, cap=8.0))
                    attempt += 1
                    continue
                break
            if attempts == 1:
                raise OzonAPIError(f"{last_error}（未自动重试）") from None
            raise OzonAPIError(f"{last_error}（已重试 {attempts} 次）") from None
    except _concurrency.GateTimeoutError as exc:
        raise OzonAPIError(f"Ozon 并发闸门等待超时：{exc}", 503) from exc


# ========== 内存 + 文件双级缓存 ==========


def _cache_get(key: str, ttl: int | None = None) -> Any | None:
    with _memory_cache_lock:
        entry = _memory_cache.get(key)
        if entry:
            if entry["expire_at"] > time.time():
                return entry["data"]
            _memory_cache.pop(key, None)

    path = CACHE_DIR / f"{key}.json"
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and "expire_at" in loaded:
                if loaded["expire_at"] > time.time():
                    with _memory_cache_lock:
                        _memory_cache[key] = loaded
                    return loaded["data"]
                path.unlink(missing_ok=True)
                return None
            with _memory_cache_lock:
                _memory_cache[key] = {"data": loaded, "expire_at": time.time() + (ttl or 3600)}
            return loaded
        except (json.JSONDecodeError, KeyError, OSError):
            return None
    return None


def _cache_set(key: str, data: Any, ttl: int | None = None) -> None:
    entry = {"data": data, "expire_at": time.time() + (ttl or 3600)}
    with _memory_cache_lock:
        _memory_cache[key] = entry
    path = CACHE_DIR / f"{key}.json"
    tmp_path = CACHE_DIR / f".{key}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp_path.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        # 文件写入失败不影响功能


def _cache_get_with_language_alias(cache_key: str, language: str, ttl: int | None = None) -> Any | None:
    cached = _cache_get(cache_key, ttl=ttl)
    if cached is not None:
        return cached
    aliases = {"RU": "DEFAULT", "DEFAULT": "RU"}
    alias = aliases.get(str(language or "").upper())
    if not alias:
        return None
    token = f"_{language}"
    if cache_key.endswith(token):
        alias_key = cache_key[: -len(token)] + f"_{alias}"
    else:
        alias_key = cache_key.replace(f"_{language}_", f"_{alias}_", 1)
    cached = _cache_get(alias_key, ttl=ttl)
    if cached is not None:
        _cache_set(cache_key, cached, ttl=ttl)
    return cached


def clear_memory_cache() -> None:
    with _memory_cache_lock:
        _memory_cache.clear()


# ========== 类目 / 属性 / 字典值 ==========


def get_category_tree(language: str = "ZH_HANS", client_id=None, api_key=None, use_cache: bool = True):
    cache_key = f"category_tree_{language}"
    ttl = CACHE_TTL["category_tree"]
    if use_cache:
        cached = _cache_get(cache_key, ttl=ttl)
        if cached:
            return cached

    result = _call_ozon_api("/v1/description-category/tree", {"language": language}, client_id, api_key)
    if result:
        _cache_set(cache_key, result, ttl=ttl)
    return result


def get_category_attributes(
    description_category_id, type_id, language: str = "ZH_HANS",
    client_id=None, api_key=None, refresh: bool = False,
):
    cache_key = f"attrs_{description_category_id}_{type_id}_{language}"
    ttl = CACHE_TTL["attributes"]
    if not refresh:
        cached = _cache_get_with_language_alias(cache_key, language, ttl=ttl)
        if cached:
            return cached

    result = _call_ozon_api(
        "/v1/description-category/attribute",
        {
            "description_category_id": description_category_id,
            "type_id": type_id,
            "language": language,
        },
        client_id,
        api_key,
    )
    if result:
        _cache_set(cache_key, result, ttl=ttl)
    return result


def get_attribute_values(
    description_category_id, type_id, attribute_id,
    language: str = "ZH_HANS", last_value_id: int = 0, limit: int = 100,
    client_id=None, api_key=None,
):
    cache_key = f"attr_vals_{description_category_id}_{type_id}_{attribute_id}_{language}"
    ttl = CACHE_TTL["attribute_values"]
    if last_value_id == 0:
        cached = _cache_get_with_language_alias(cache_key, language, ttl=ttl)
        if cached:
            return cached

    result = _call_ozon_api(
        "/v1/description-category/attribute/values",
        {
            "description_category_id": description_category_id,
            "type_id": type_id,
            "attribute_id": attribute_id,
            "language": language,
            "last_value_id": last_value_id,
            "limit": limit,
        },
        client_id,
        api_key,
    )
    if result and last_value_id == 0:
        _cache_set(cache_key, result, ttl=ttl)
    return result


def search_attribute_values(
    description_category_id, type_id, attribute_id, query: str,
    language: str = "ZH_HANS", limit: int = 50, client_id=None, api_key=None,
):
    cache_key = f"attr_vals_search_{description_category_id}_{type_id}_{attribute_id}_{language}_{query}"
    cached = _cache_get_with_language_alias(cache_key, language, ttl=3600)
    if cached:
        return cached

    result = _call_ozon_api(
        "/v1/description-category/attribute/values/search",
        {
            "description_category_id": description_category_id,
            "type_id": type_id,
            "attribute_id": attribute_id,
            "language": language,
            "value": query,
            "limit": limit,
        },
        client_id,
        api_key,
    )
    _cache_set(cache_key, result, ttl=3600)
    return result


def get_attribute_values_full(
    description_category_id, type_id, attribute_id,
    language: str = "ZH_HANS", client_id=None, api_key=None,
):
    """全量字典值（自动翻页，带缓存）。"""
    cache_key = f"attr_vals_full_{description_category_id}_{type_id}_{attribute_id}_{language}"
    ttl = CACHE_TTL["attribute_values"]
    cached = _cache_get_with_language_alias(cache_key, language, ttl=ttl)
    if cached:
        return cached

    all_values: list[dict[str, Any]] = []
    last_value_id = 0
    limit = 2000
    while True:
        result = _call_ozon_api(
            "/v1/description-category/attribute/values",
            {
                "description_category_id": description_category_id,
                "type_id": type_id,
                "attribute_id": attribute_id,
                "language": language,
                "last_value_id": last_value_id,
                "limit": limit,
            },
            client_id,
            api_key,
        )
        values = result.get("result", [])
        all_values.extend(values)
        if not values or not result.get("has_next"):
            break
        last_value_id = values[-1]["id"]

    full_result = {"result": all_values, "has_next": False, "total": len(all_values)}
    _cache_set(cache_key, full_result, ttl=ttl)
    return full_result


# ========== 商品发布 / 在线商品（publish、online_products 模块将使用） ==========


def import_products(items, client_id=None, api_key=None, *, timeout: float = 45, max_attempts: int = 1):
    """Whole-card import is a paid/non-idempotent write: never auto-retry."""
    return _call_ozon_api("/v3/product/import", {"items": items}, client_id, api_key,
                          timeout=timeout, max_attempts=1)


def update_product_attributes(items, client_id=None, api_key=None, *, timeout: float = 45, max_attempts: int = 1):
    """Set existing/new attribute values only. Ozon does not support deletion here.

    Writes are sent exactly once; an ambiguous timeout is returned as an error so the
    caller persists an unknown/pending state instead of silently re-sending.
    """
    return _call_ozon_api("/v1/product/attributes/update", {"items": items}, client_id, api_key,
                          timeout=timeout, max_attempts=1)


def get_import_info(task_id, client_id=None, api_key=None):
    return _call_ozon_api("/v1/product/import/info", {"task_id": task_id}, client_id, api_key)


def archive_products(product_ids, client_id=None, api_key=None):
    """归档商品：`/v1/product/archive`（body `{"product_id": [int, ...]}`）。

    Ozon 归档后商品在卖家后台进入「归档」分区，可随时取消归档恢复。
    """
    ids = []
    for raw in product_ids or []:
        try:
            ids.append(int(str(raw).strip()))
        except (TypeError, ValueError):
            continue
    if not ids:
        raise OzonAPIError("归档失败：商品 ID 必须为 Ozon 数字 product_id", 400)
    return _call_ozon_api("/v1/product/archive", {"product_id": ids}, client_id, api_key)


def unarchive_products(product_ids, client_id=None, api_key=None):
    """取消归档：`/v1/product/unarchive`（body 与归档一致）。"""
    ids = []
    for raw in product_ids or []:
        try:
            ids.append(int(str(raw).strip()))
        except (TypeError, ValueError):
            continue
    if not ids:
        raise OzonAPIError("取消归档失败：商品 ID 必须为 Ozon 数字 product_id", 400)
    return _call_ozon_api("/v1/product/unarchive", {"product_id": ids}, client_id, api_key)


def get_key_expiry(client_id=None, api_key=None):
    """/v1/roles 的 expires_at（只到天）。对应 BCS 店铺管理的“密钥过期时间”。"""
    return _call_ozon_api("/v1/roles", {}, client_id, api_key)


def get_product_limit(client_id=None, api_key=None):
    """/v4/product/info/limit 商品创建额度（每日/总 limit 与 usage）。"""
    return _call_ozon_api("/v4/product/info/limit", {}, client_id, api_key)


def list_warehouses(client_id=None, api_key=None, limit: int = 100, cursor: str = ""):
    """/v2/warehouse/list 仓库列表（游标翻页）。"""
    body: dict[str, Any] = {"limit": min(max(int(limit), 1), 100)}
    if cursor:
        body["cursor"] = cursor
    return _call_ozon_api("/v2/warehouse/list", body, client_id, api_key)


def list_cash_flow(date_from: str, date_to: str, client_id=None, api_key=None):
    """/v1/finance/cash-flow-statement/list 现金流（取期初/期末余额）。"""
    body = {"date": {"from": date_from, "to": date_to}, "with_details": True, "page": 1, "page_size": 1}
    return _call_ozon_api("/v1/finance/cash-flow-statement/list", body, client_id, api_key)


def get_finance_balance(date_from: str, date_to: str, client_id=None, api_key=None):
    """/v1/finance/balance 余额（date_from/date_to 为 YYYY-MM-DD，窗口 <= 30 天）。

    保留给后续从已废弃的 cash-flow-statement 接口迁移/容错使用；当前余额同步
    仍走 list_cash_flow，以便沿用已实测确认的 currency_code/end_balance_amount 结构。
    """
    body = {"date_from": date_from, "date_to": date_to}
    return _call_ozon_api("/v1/finance/balance", body, client_id, api_key)


def update_prices(prices_items, client_id=None, api_key=None):
    """通过官方端点更新价格。若 /v1/product/import/prices 可用则优先使用，回退兼容。"""
    normalized_prices = []
    for it in prices_items or []:
        if not isinstance(it, dict):
            continue
        # 支持 {'offer_id': ..., 'price': '10.00', 'old_price': '15.00', 'currency_code': 'CNY'}
        offer = str(it.get('offer_id') or '')
        p = it.get('price')
        if isinstance(p, dict):
            p_val = str(p.get('price') or '')
            op_val = str(p.get('old_price') or '')
            curr = str(p.get('currency_code') or it.get('currency_code') or 'CNY')
        else:
            p_val = str(it.get('price') or '')
            op_val = str(it.get('old_price') or '')
            curr = str(it.get('currency_code') or 'CNY')
        item_entry = {'offer_id': offer, 'price': p_val, 'currency_code': curr}
        if op_val:
            item_entry['old_price'] = op_val
        min_price = it.get('min_price')
        if min_price is None and isinstance(p, dict):
            min_price = p.get('min_price')
        if min_price not in (None, ''):
            item_entry['min_price'] = str(min_price)
        normalized_prices.append(item_entry)
    return _call_ozon_api("/v1/product/import/prices", {"prices": normalized_prices}, client_id, api_key)


def update_stocks(stocks_items, client_id=None, api_key=None):
    """更新库存：`/v2/products/stocks`（实测确认；`/v3/products/update-stocks` 已 404）。

    请求体：`{"stocks": [{"offer_id": ..., "stock": 100, "warehouse_id": ...}]}`
    —— `stock` 是整数，必须带 `warehouse_id`。兼容旧式 `{present, reserved}` 对象。
    """
    normalized = []
    need_wh = any(not _stock_item_warehouse(it) for it in stocks_items or [])
    default_wh = ""
    if need_wh:
        default_wh = _first_warehouse_id(client_id, api_key)
    for it in stocks_items or []:
        if not isinstance(it, dict):
            continue
        stock_val = it.get("stock")
        if isinstance(stock_val, dict):
            stock_val = stock_val.get("present", 0)
        try:
            stock_int = int(stock_val or 0)
        except (TypeError, ValueError):
            stock_int = 0
        item = {"offer_id": str(it.get("offer_id") or ""), "stock": stock_int}
        if it.get("product_id"):
            item["product_id"] = it["product_id"]
        wh = _stock_item_warehouse(it) or default_wh
        if wh:
            item["warehouse_id"] = wh
        normalized.append(item)
    return _call_ozon_api("/v2/products/stocks", {"stocks": normalized}, client_id, api_key)


def _stock_item_warehouse(item):
    if not isinstance(item, dict):
        return ""
    for key in ("warehouse_id", "warehouseId"):
        value = item.get(key)
        if value not in (None, "", 0, "0"):
            return value
    stock = item.get("stock")
    if isinstance(stock, dict):
        return stock.get("warehouse_id") or stock.get("warehouseId") or ""
    return ""


def _first_warehouse_id(client_id=None, api_key=None):
    try:
        data = _call_ozon_api("/v2/warehouse/list", {"limit": 100}, client_id, api_key)
    except Exception:
        return ""
    warehouses = data.get("warehouses") if isinstance(data, dict) else None
    if isinstance(warehouses, list):
        for wh in warehouses:
            if isinstance(wh, dict) and wh.get("warehouse_id"):
                return wh["warehouse_id"]
    return ""


VISIBILITY_FILTERS = {
    "ALL", "VISIBLE", "INVISIBLE", "EMPTY_STOCK", "NOT_MODERATED", "MODERATED",
    "DISABLED", "STATE_FAILED", "READY_TO_SUPPLY", "VALIDATION_STATE_PENDING",
    "VALIDATION_STATE_FAIL", "VALIDATION_STATE_SUCCESS", "TO_SUPPLY", "IN_SALE",
    "REMOVED_FROM_SALE", "OVERPRICED", "CRITICALLY_OVERPRICED", "EMPTY_BARCODE",
    "BARCODE_EXISTS", "QUARANTINE", "ARCHIVED", "OVERPRICED_WITH_STOCK",
    "PARTIAL_APPROVED", "AUTO_ARCHIVED", "MANUAL_ARCHIVED",
    "SEASONAL_AUTO_ARCHIVED", "VISIBLE_WITH_FBO_STOCK", "SHOWCASE_SELECT_ACTIVE",
}

# 旧 statusFilter 参数兼容映射：不再发送 Ozon 已不接受的 filter.status。
LEGACY_STATUS_FILTER_VISIBILITY = {
    "active": "VISIBLE",
    "onsale": "VISIBLE",
    "visible": "VISIBLE",
    "in_sale": "IN_SALE",
    "invisible": "INVISIBLE",
    "offline": "INVISIBLE",
    "disabled": "DISABLED",
    "failed": "STATE_FAILED",
    "rejected": "STATE_FAILED",
    "pending": "NOT_MODERATED",
    "reviewing": "NOT_MODERATED",
    "moderation": "MODERATED",
    "moderated": "MODERATED",
    "archived": "ARCHIVED",
    "not_moderated": "NOT_MODERATED",
    "empty_stock": "EMPTY_STOCK",
    "quarantine": "QUARANTINE",
    "ready": "READY_TO_SUPPLY",
}


def resolve_visibility_filter(status_filter=None, visibility=None) -> str:
    if visibility not in (None, ""):
        value = str(visibility).strip().upper()
        return value if value in VISIBILITY_FILTERS else "ALL"
    if status_filter not in (None, ""):
        raw = str(status_filter).strip()
        upper = raw.upper()
        if upper in VISIBILITY_FILTERS:
            return upper
        return LEGACY_STATUS_FILTER_VISIBILITY.get(raw.lower(), "ALL")
    return "ALL"


def list_products(status_filter=None, last_id: str = "", limit: int = 100, client_id=None, api_key=None, visibility=None):
    body: dict[str, Any] = {
        "limit": min(max(int(limit), 1), 1000),
        "last_id": last_id or "",
        "filter": {"visibility": resolve_visibility_filter(status_filter, visibility)},
    }
    return _call_ozon_api("/v3/product/list", body, client_id, api_key)


def list_all_products(client_id=None, api_key=None, status_filter=None, page_size: int = 1000, visibility=None):
    all_items: list[dict[str, Any]] = []
    last_id = ""
    while True:
        result = list_products(
            status_filter=status_filter, last_id=last_id, limit=page_size,
            client_id=client_id, api_key=api_key, visibility=visibility,
        )
        payload = result.get("result", {}) or {}
        items = payload.get("items", []) or []
        all_items.extend(items)
        last_id = payload.get("last_id", "") or ""
        if not last_id or not items:
            break
    return all_items


def get_product_info_list(
    product_ids,
    client_id=None,
    api_key=None,
    *,
    timeout: float = 45,
    max_attempts: int = 3,
    max_ids: int = 100,
    offer_ids=None,
):
    """POST /v3/product/info/list。

    ``max_ids`` 默认 100 保持旧调用兼容；批量状态同步传 500/1000。
    当 ``product_ids`` 为空且传入 ``offer_ids`` 时按 offer_id 查询（同一请求只传一种 id）。
    """
    limit_ids = max(1, int(max_ids or 100))
    ids: list[int] = []
    seen: set[int] = set()
    for pid in product_ids or []:
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            continue
        if pid_int not in seen:
            seen.add(pid_int)
            ids.append(pid_int)
        if len(ids) >= limit_ids:
            break

    if ids:
        body: dict[str, Any] = {"product_id": ids}
    else:
        offers: list[str] = []
        seen_offers: set[str] = set()
        for offer in offer_ids or []:
            text = str(offer or "").strip()
            if not text or text in seen_offers:
                continue
            seen_offers.add(text)
            offers.append(text)
            if len(offers) >= limit_ids:
                break
        if not offers:
            return []
        body = {"offer_id": offers}

    result = _call_ozon_api(
        "/v3/product/info/list",
        body,
        client_id,
        api_key,
        timeout=timeout,
        max_attempts=max_attempts,
        readonly=True,
    )
    return result.get("items") or result.get("result") or []


def get_product_info(
    product_id=None,
    offer_id=None,
    client_id=None,
    api_key=None,
    *,
    timeout: float = 45,
    max_attempts: int = 3,
):
    body: dict[str, Any] = {}
    if product_id:
        try:
            body["product_id"] = int(product_id)
        except (TypeError, ValueError):
            pass
    if offer_id:
        body["offer_id"] = str(offer_id)
    if not body:
        raise OzonAPIError("必须提供 product_id 或 offer_id 之一")

    if body.get("product_id"):
        rows = get_product_info_list(
            [body["product_id"]], client_id, api_key, timeout=timeout, max_attempts=max_attempts
        )
        return rows[0] if rows else {}
    result = _call_ozon_api(
        "/v3/product/info/list",
        {"offer_id": [body["offer_id"]]},
        client_id,
        api_key,
        timeout=timeout,
        max_attempts=max_attempts,
    )
    rows = result.get("items") or []
    return rows[0] if rows else {}


def get_product_attributes(
    product_id,
    client_id=None,
    api_key=None,
    *,
    timeout: float = 45,
    max_attempts: int = 3,
):
    return get_products_attributes(
        [product_id],
        client_id=client_id,
        api_key=api_key,
        timeout=timeout,
        max_attempts=max_attempts,
    )


def get_products_attributes(
    product_ids,
    client_id=None,
    api_key=None,
    *,
    timeout: float = 45,
    max_attempts: int = 3,
):
    result = _call_ozon_api(
        "/v4/product/info/attributes",
        {"filter": {"product_id": [str(product_id) for product_id in product_ids]}, "limit": 100, "last_id": ""},
        client_id,
        api_key,
        timeout=timeout,
        max_attempts=max_attempts,
    )
    rows = result.get("result") or result.get("items") or []
    if isinstance(rows, dict):
        return rows.get("items", []) or []
    return rows if isinstance(rows, list) else []


def get_product_description(
    product_id,
    client_id=None,
    api_key=None,
    *,
    timeout: float = 45,
    max_attempts: int = 3,
):
    result = _call_ozon_api(
        "/v1/product/info/description",
        {"product_id": int(product_id)},
        client_id,
        api_key,
        timeout=timeout,
        max_attempts=max_attempts,
    )
    return result.get("result", {}) or {}


def extract_positive_skus(value) -> list[int]:
    """把 SKU 字段（单值/列表/字符串/数字）归一为去重后的正整数 SKU 列表。

    Ozon ``/v1/product/rating-by-sku`` 要求 ``skus`` 为正整数；``sku=0`` 占位
    （未发布/错误商品）或负数会让整批请求直接 400，必须在此过滤。
    """
    found: list[int] = []

    def walk(raw) -> None:
        if raw is None or isinstance(raw, bool):
            return
        if isinstance(raw, (list, tuple, set, frozenset)):
            for item in raw:
                walk(item)
            return
        if isinstance(raw, int):
            if raw > 0:
                found.append(raw)
            return
        if isinstance(raw, float):
            if raw.is_integer() and raw > 0:
                found.append(int(raw))
            return
        text = str(raw).strip()
        if text.isdigit():
            number = int(text)
            if number > 0:
                found.append(number)

    walk(value)
    result: list[int] = []
    seen: set[int] = set()
    for sku in found:
        if sku not in seen:
            seen.add(sku)
            result.append(sku)
    return result


_RATING_BY_SKU_LIMIT = 100


def get_product_content_ratings(skus, client_id=None, api_key=None):
    """读取官方内容评级；过滤非法 SKU，并按 Ozon 上限 100 个/批自动分批，绝不静默截断。"""
    normalized = extract_positive_skus(skus)
    if not normalized:
        return []
    rows: list[Any] = []
    for offset in range(0, len(normalized), _RATING_BY_SKU_LIMIT):
        chunk = normalized[offset : offset + _RATING_BY_SKU_LIMIT]
        data = _call_ozon_api("/v1/product/rating-by-sku", {"skus": chunk}, client_id, api_key)
        result = data.get("result", data)
        if isinstance(result, dict):
            part = result.get("products") or result.get("items") or result.get("ratings") or []
        else:
            part = result if isinstance(result, list) else []
        if isinstance(part, list):
            rows.extend(part)
    return rows


def get_product_prices(offer_ids=None, product_ids=None, client_id=None, api_key=None, limit: int = 1000):
    """读取商品价格明细（v5；v4/v1 同路径已 404）。

    返回 items[]，每项含 price{price,old_price,marketing_seller_price,min_price,...}
    与 commissions{...}、price_indexes{...}、marketing_actions{...}。
    """
    filter_body: dict[str, Any] = {"visibility": "ALL"}
    if offer_ids:
        offers = [str(x) for x in offer_ids if x][:1000]
        if offers:
            filter_body["offer_id"] = offers
    if product_ids:
        pids: list[int] = []
        for pid in product_ids:
            try:
                pids.append(int(pid))
            except (TypeError, ValueError):
                continue
        if pids:
            filter_body["product_id"] = pids[:1000]
    if "offer_id" not in filter_body and "product_id" not in filter_body:
        return []

    result = _call_ozon_api(
        "/v5/product/info/prices",
        {"filter": filter_body, "limit": min(max(int(limit), 1), 1000), "cursor": ""},
        client_id,
        api_key,
    )
    if not isinstance(result, dict):
        return []
    return result.get("items") or (result.get("result") or {}).get("items") or []


# ========== Ozon Promos 促销活动 ==========
# 有效接口：GET /v1/actions、POST /v2/actions/products、POST /v2/actions/candidates、
# POST /v2/actions/products/deactivate、POST /v1/actions/products/update。
# 旧 v1/actions/products|deactivate|candidates 已 deprecated（2026-10-13），不再调用。


def _promo_action_id(action_id: Any) -> int:
    if isinstance(action_id, bool):
        raise OzonAPIError("无效的促销活动 ID", 400)
    if isinstance(action_id, int):
        if action_id > 0:
            return action_id
        raise OzonAPIError("无效的促销活动 ID", 400)
    text = str(action_id or "").strip()
    if not text.isdigit() or int(text) <= 0:
        raise OzonAPIError("无效的促销活动 ID", 400)
    return int(text)


def list_promos(client_id=None, api_key=None, *, max_attempts: int = 3) -> list[dict[str, Any]]:
    """GET /v1/actions：当前店铺可参与的促销活动列表（返回 result[]）。"""
    data = _call_ozon_api(
        "/v1/actions",
        None,
        client_id,
        api_key,
        max_attempts=max_attempts,
        method="GET",
    )
    if not isinstance(data, dict):
        return []
    result = data.get("result")
    if isinstance(result, list):
        return [item for item in result if isinstance(item, dict)]
    actions = data.get("actions")
    if isinstance(actions, list):
        return [item for item in actions if isinstance(item, dict)]
    return []


def get_promo_products(
    action_id,
    limit: int = 100,
    last_id: str = "",
    client_id=None,
    api_key=None,
    *,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """POST /v2/actions/products：某活动已参加商品分页（limit<=100）。"""
    body: dict[str, Any] = {
        "action_id": _promo_action_id(action_id),
        "limit": min(max(int(limit or 100), 1), 100),
    }
    if last_id:
        body["last_id"] = str(last_id)
    data = _call_ozon_api(
        "/v2/actions/products",
        body,
        client_id,
        api_key,
        max_attempts=max_attempts,
    )
    if not isinstance(data, dict):
        return {"products": [], "total": None, "last_id": ""}
    payload = data.get("result") if isinstance(data.get("result"), dict) else data
    products = payload.get("products")
    if not isinstance(products, list):
        products = []
    return {
        "products": [p for p in products if isinstance(p, dict)],
        "total": payload.get("total"),
        "last_id": str(payload.get("last_id") or ""),
    }


def get_promo_candidates(
    action_id,
    limit: int = 100,
    last_id: str = "",
    client_id=None,
    api_key=None,
    *,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """POST /v2/actions/candidates：某活动可参加商品分页（可选能力）。"""
    body: dict[str, Any] = {
        "action_id": _promo_action_id(action_id),
        "limit": min(max(int(limit or 100), 1), 100),
    }
    if last_id:
        body["last_id"] = str(last_id)
    data = _call_ozon_api(
        "/v2/actions/candidates",
        body,
        client_id,
        api_key,
        max_attempts=max_attempts,
    )
    if not isinstance(data, dict):
        return {"products": [], "total": None, "last_id": ""}
    payload = data.get("result") if isinstance(data.get("result"), dict) else data
    products = payload.get("products")
    if not isinstance(products, list):
        products = []
    return {
        "products": [p for p in products if isinstance(p, dict)],
        "total": payload.get("total"),
        "last_id": str(payload.get("last_id") or ""),
    }


def deactivate_promo_products(
    action_id,
    product_ids,
    client_id=None,
    api_key=None,
    *,
    max_attempts: int = 1,
) -> dict[str, Any]:
    """POST /v2/actions/products/deactivate：退出优惠码等活动（写操作默认单次不重试）。"""
    ids = [str(pid).strip() for pid in (product_ids or []) if str(pid).strip()]
    if not ids:
        raise OzonAPIError("缺少要退出的商品 ID", 400)
    body = {"action_id": _promo_action_id(action_id), "product_ids": ids[:1000]}
    return _call_ozon_api(
        "/v2/actions/products/deactivate",
        body,
        client_id,
        api_key,
        max_attempts=max(1, int(max_attempts or 1)),
    )


def update_promo_products(
    action_id,
    products,
    client_id=None,
    api_key=None,
    *,
    max_attempts: int = 1,
) -> dict[str, Any]:
    """POST /v1/actions/products/update：更新活动商品价格（boosting 调价退出）；单次不重试。"""
    normalized: list[dict[str, Any]] = []
    for item in products or []:
        if not isinstance(item, dict):
            continue
        try:
            pid = _promo_action_id(item.get("product_id"))
        except OzonAPIError:
            continue
        action_price = item.get("action_price")
        if isinstance(action_price, dict):
            amount = action_price.get("amount")
            currency = action_price.get("currency")
        else:
            amount = action_price
            currency = None
        text = str(amount if amount is not None else "").strip()
        if not text:
            continue
        currency_text = str(currency or "").strip().upper()
        entry: dict[str, Any] = {
            "product_id": pid,
            "action_price": {"amount": text, "currency": currency_text},
        }
        if item.get("stock") is not None:
            try:
                entry["stock"] = int(item["stock"])
            except (TypeError, ValueError):
                pass
        normalized.append(entry)
    if not normalized:
        raise OzonAPIError("缺少要更新的活动商品", 400)
    body = {"action_id": _promo_action_id(action_id), "products": normalized[:1000]}
    return _call_ozon_api(
        "/v1/actions/products/update",
        body,
        client_id,
        api_key,
        max_attempts=max(1, int(max_attempts or 1)),
    )


def get_product_stocks(product_ids=None, offer_ids=None, client_id=None, api_key=None, limit: int = 1000):
    """/v4/product/info/stocks 按商品分仓/类型库存。

    返回 items[]，每项 stocks[]={type,present,reserved,sku,shipment_type,warehouse_ids}。
    warehouse_ids 常为空，需按 type 与仓库列表 warehouse_type 对应映射。
    """
    filter_body: dict[str, Any] = {}
    if product_ids:
        pids: list[int] = []
        for pid in product_ids:
            try:
                pids.append(int(pid))
            except (TypeError, ValueError):
                continue
        if pids:
            filter_body["product_id"] = pids[:1000]
    if offer_ids:
        offers = [str(x) for x in offer_ids if x not in (None, "")][:1000]
        if offers:
            filter_body["offer_id"] = offers
    if not filter_body:
        return []
    result = _call_ozon_api(
        "/v4/product/info/stocks",
        {"filter": filter_body, "limit": min(max(int(limit), 1), 1000)},
        client_id,
        api_key,
    )
    if not isinstance(result, dict):
        return []
    items = result.get("items") or (result.get("result") or {}).get("items") or []
    return items if isinstance(items, list) else []


def list_all_prices(client_id=None, api_key=None, page_size: int = 1000):
    """游标分页拉全店价格明细。"""
    all_items: list[dict[str, Any]] = []
    cursor = ""
    while True:
        result = _call_ozon_api(
            "/v5/product/info/prices",
            {
                "filter": {"visibility": "ALL"},
                "limit": min(max(int(page_size), 1), 1000),
                "cursor": cursor,
            },
            client_id,
            api_key,
        )
        payload = result.get("result", {}) or {}
        items = result.get("items") or payload.get("items") or []
        all_items.extend(items)
        cursor = result.get("cursor") or payload.get("cursor") or ""
        if not cursor or not items:
            break
    return all_items


def resolve_primary_sku(product_id=None, offer_id=None, client_id=None, api_key=None) -> int | None:
    """把 product_id / offer_id 解析成 Ozon 数字主 SKU（rating-by-sku 只认数字 SKU）。"""
    info: dict[str, Any] = {}
    if product_id:
        rows = get_product_info_list([product_id], client_id, api_key)
        info = rows[0] if rows else {}
    elif offer_id:
        result = _call_ozon_api("/v3/product/info/list", {"offer_id": [str(offer_id)]}, client_id, api_key)
        rows = result.get("items") or result.get("result") or []
        info = rows[0] if rows else {}
    if not info:
        return None
    for key in ("sku", "fbo_sku", "fbs_sku"):
        candidates = extract_positive_skus(info.get(key))
        if candidates:
            return candidates[0]
    for source in info.get("sources") or []:
        if not isinstance(source, dict):
            continue
        candidates = extract_positive_skus(source.get("sku"))
        if candidates:
            return candidates[0]
    return None


OZON_STATUS_TO_FRONTEND = {
    "pending": "reviewing",
    "validation": "reviewing",
    "imported": "ready",
    "processing": "reviewing",
    "active": "onsale",
    "not_processed": "ready",
    "failed": "rejected",
    "rejected": "rejected",
    "visible": "onsale",
    "in_sale": "onsale",
    "ready_to_supply": "ready",
    "to_supply": "ready",
    "moderated": "ready",
    "not_moderated": "reviewing",
    "validation_state_pending": "reviewing",
    "validation_state_fail": "rejected",
    "state_failed": "rejected",
    "moderation_block": "rejected",
    "disabled": "offline",
    "invisible": "offline",
    "empty_stock": "offline",
    "removed_from_sale": "offline",
    "banned": "offline",
    "quarantine": "offline",
    "archived": "archived",
}


def map_ozon_status_to_frontend(ozon_status) -> str:
    if not ozon_status:
        return "reviewing"
    return OZON_STATUS_TO_FRONTEND.get(str(ozon_status).strip().lower(), "reviewing")


# ========== FBS 订单（posting）==========

# Ozon v3 posting 状态 -> 中文标签（列表筛选口径）
OZON_ORDER_STATUS_LABELS: dict[str, str] = {
    "awaiting_packaging": "等待备货",
    "awaiting_deliver": "等待发货",
    "delivering": "运输中",
    "delivered": "已签收",
    "cancelled": "已取消",
    "not_accepted": "未受理",
    "arbitration": "仲裁中",
    "client_arbitration": "买家仲裁",
    "sent_by_seller": "已发运",
    "awaiting_registration": "等待登记",
    "acceptance_in_progress": "验收中",
}


def map_order_status_label(status) -> str:
    return OZON_ORDER_STATUS_LABELS.get(str(status or "").strip().lower(), str(status or ""))


def list_postings(
    *,
    status: str | None = None,
    since: str | None = None,
    to: str | None = None,
    limit: int = 100,
    offset: int = 0,
    client_id=None,
    api_key=None,
) -> list[dict[str, Any]]:
    """拉取一批 FBS 订单（posting）。返回 Ozon 原始 result 列表。"""
    flt: dict[str, Any] = {}
    if status:
        flt["status"] = status
    if since:
        flt["since"] = since
    if to:
        flt["to"] = to
    body = {"dir": "DESC", "filter": flt, "limit": min(max(int(limit or 100), 1), 1000), "offset": max(int(offset or 0), 0)}
    data = _call_ozon_api("/v3/posting/fbs/list", body, client_id, api_key)
    result = data.get("result")
    if isinstance(result, dict):
        return result.get("postings") or []
    return result if isinstance(result, list) else []


def list_all_postings(
    *,
    since: str | None = None,
    to: str | None = None,
    statuses: list[str] | None = None,
    max_items: int = 1000,
    client_id=None,
    api_key=None,
) -> list[dict[str, Any]]:
    """按状态分页拉取全部订单（上限 max_items，防止失控）。"""
    collected: list[dict[str, Any]] = []
    wanted = statuses or [None]
    for status in wanted:
        offset = 0
        while len(collected) < max_items:
            batch = list_postings(
                status=status, since=since, to=to, limit=200, offset=offset,
                client_id=client_id, api_key=api_key,
            )
            if not batch:
                break
            collected.extend(batch)
            if len(batch) < 200:
                break
            offset += 200
        if len(collected) >= max_items:
            break
    return collected[:max_items]


def get_posting(posting_number: str, client_id=None, api_key=None) -> dict[str, Any]:
    data = _call_ozon_api(
        "/v3/posting/fbs/get",
        {"posting_number": str(posting_number), "with": {"analytics_data": True, "financial_data": True}},
        client_id,
        api_key,
    )
    return data.get("result") or {}


def ship_posting(posting_number: str, packages: list[dict[str, Any]] | None = None,
                 client_id=None, api_key=None) -> dict[str, Any]:
    """标记订单发货（打包并交付）。"""
    body = {
        "posting_number": str(posting_number),
        "packages": packages or [],
    }
    data = _call_ozon_api("/v4/posting/fbs/ship", body, client_id, api_key)
    return data.get("result") or data


def cancel_posting(posting_number: str, cancel_reason_id: int = 352,
                   client_id=None, api_key=None) -> dict[str, Any]:
    body = {"posting_number": str(posting_number), "cancel_reason_id": int(cancel_reason_id)}
    data = _call_ozon_api("/v2/posting/fbs/cancel", body, client_id, api_key)
    return data.get("result") or data
