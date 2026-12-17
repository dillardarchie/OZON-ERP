"""在线商品促销活动详情与退出编排。

外部接口（Ozon Promos 有效版本）：
- GET  /v1/actions                         活动列表
- POST /v2/actions/products                活动已参加商品（分页 limit<=100）
- POST /v2/actions/candidates              活动可参加商品（分页，可选）
- POST /v2/actions/products/deactivate     退出优惠码/普通折扣（写，单次不重试）
- POST /v1/actions/products/update         boosting 调价到 >= 限价退出（写，单次不重试）

设计约束：
- 所有写操作 ``max_attempts=1``，不自动重试；超时落库 ``unknown`` 并返回 504。
- 写前实时核验活动与商品归属；写后回读刷新 ``price_detail``。
- 审计/幂等记录存 ``online_promotion_exits``（主键 = requestId）。
- 店铺级短缓存 300s 仅作加速，不替代最终核验；退出成功后主动失效。
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import threading
import time
from typing import Any
from uuid import UUID

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...shared import ozon_client
from ...shared.ozon_client import OzonAPIError
from . import service
from .models import OnlinePromotionExit

STORE_CACHE_TTL = 300
MAX_ACTIONS_PER_PRODUCT = 20
MAX_PRODUCTS_PAGES = 10
PAGE_LIMIT = 100

FORBIDDEN_DETAIL = "当前店铺 API 密钥无促销管理权限，请在 Ozon 卖家后台操作或更换密钥"
RATE_LIMITED_DETAIL = "Ozon 请求过于频繁，请稍后重试"
CREDENTIALS_MISSING_DETAIL = "未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key"
UNRESOLVED_ACTION_REASON = "活动归属暂未解析，请稍后刷新"
INSTALLMENT_ACTION_UNSUPPORTED_REASON = (
    "该活动为 Ozon 平台分期（Рассрочка）促销，Seller API 未提供退出入口，"
    "不支持在 ERP 退出，请到 Ozon 卖家后台操作"
)
PLATFORM_ACTION_UNSUPPORTED_REASON = (
    "该活动不在 Ozon Seller API 可管理的促销活动列表中（可能为平台分期/卡价或平台联合促销），"
    "不支持在 ERP 退出，请到 Ozon 卖家后台操作"
)


class PromotionError(Exception):
    """促销业务错误；router 层映射为 HTTP 状态 + 中文 detail + code。"""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        code: str = "",
        *,
        extra: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.detail = message
        self.status_code = int(status_code)
        self.code = code
        self.extra = extra or {}
        self.headers = headers or {}


def error_response(exc: PromotionError) -> JSONResponse:
    """统一的错误响应体：{"detail": 中文文案, "code": 错误码, ...extra}。"""
    content: dict[str, Any] = {"detail": exc.message, "code": exc.code}
    for key, value in exc.extra.items():
        if key not in content:
            content[key] = value
    headers = dict(exc.headers or {})
    if exc.status_code == 429 and "Retry-After" not in headers:
        headers["Retry-After"] = "30"
    return JSONResponse(status_code=exc.status_code, content=content, headers=headers)


class ExitPromotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requestId: UUID
    actionId: str | int
    expectProductId: str = Field(min_length=1, max_length=64)
    expectActionTitle: str = Field(min_length=1, max_length=255)
    confirmed: bool = False

    @field_validator("actionId", mode="before")
    @classmethod
    def _normalize_action_id(cls, value: Any) -> str:
        if isinstance(value, bool):
            raise ValueError("actionId 必须是正整数")
        if isinstance(value, int):
            if value <= 0:
                raise ValueError("actionId 必须是正整数")
            return str(value)
        text = str(value or "").strip()
        if not text.isdigit() or int(text) <= 0:
            raise ValueError("actionId 必须是正整数")
        return str(int(text))

    @field_validator("expectProductId", "expectActionTitle", mode="before")
    @classmethod
    def _strip_text(cls, value: Any) -> str:
        return str(value if value is not None else "").strip()


# ===== 店铺短缓存（300s，仅加速；退出后失效） =====

_store_cache: dict[str, dict[str, Any]] = {}
_cache_lock = threading.RLock()


def _store_key(store_pk: Any, client_id: Any) -> str:
    if store_pk not in (None, ""):
        try:
            return f"store:{int(store_pk)}"
        except (TypeError, ValueError):
            pass
    # 不回显 client_id 明文，仅用摘要做隔离键
    digest = sha256(str(client_id or "").encode("utf-8")).hexdigest()[:16]
    return f"client:{digest}"


def _cache_entry(store_key: str) -> dict[str, Any]:
    with _cache_lock:
        entry = _store_cache.get(store_key)
        if entry is None:
            entry = {
                "actions": None,
                "actions_by_id": {},
                "actions_expires_at": 0.0,
                "product_matches": {},
            }
            _store_cache[store_key] = entry
        return entry


def clear_store_cache(store_key: str | None = None) -> None:
    with _cache_lock:
        if store_key is None:
            _store_cache.clear()
        else:
            _store_cache.pop(store_key, None)


# ===== 通用解析/格式化 =====


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _money_to_float(value: Any) -> float | None:
    if isinstance(value, dict):
        value = value.get("amount")
    if value in (None, ""):
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _money_currency(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("currency") or "").strip().upper()
    return ""


def _maybe_number(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    try:
        if text.lstrip("-").isdigit():
            return int(text)
        return float(text)
    except (TypeError, ValueError):
        return value


def _format_amount(value: float | str | Decimal) -> str:
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    if dec == dec.to_integral_value():
        return f"{dec:.2f}"
    return format(dec.normalize(), "f")


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value or "").strip()
    if text.isdigit() and int(text) > 0:
        return int(text)
    return None


def _action_id_of(action: Any) -> str:
    if not isinstance(action, dict):
        return ""
    return str(action.get("id") or action.get("action_id") or "").strip()


def _promo_status(action: dict[str, Any], now: datetime | None = None) -> str:
    now = now or _utc_now()
    start = _parse_dt(action.get("date_start"))
    end = _parse_dt(action.get("date_end"))
    freeze = _parse_dt(action.get("freeze_date"))
    if end and now > end:
        return "ended"
    if start and now < start:
        return "planned"
    if freeze:
        return "frozen"
    return "active"


def classify_exit_mode(action: dict[str, Any]) -> str:
    """活动类型 → 退出方式：deactivate / price_raise / unsupported。"""
    action_type = str(action.get("action_type") or "").strip().upper()
    title = str(action.get("title") or "").strip().lower()
    is_voucher = bool(action.get("is_voucher_action"))
    if (
        is_voucher
        or any(token in action_type for token in ("VOUCHER", "PROMO_CODE", "PROMOCODE", "COUPON"))
        or "промокод" in title
        or "优惠码" in title
    ):
        return "deactivate"
    if (
        "BOOST" in action_type
        or "бустинг" in title
        or "boost" in title
        or "加速" in title
        or "бустинг" in action_type
    ):
        return "price_raise"
    if action_type in ("", "DISCOUNT", "MAX_DISCOUNT") or "DISCOUNT" in action_type:
        return "deactivate"
    return "unsupported"


def _resolve_boost_limit(product_row: dict[str, Any]) -> tuple[float | None, str, str]:
    for key in ("max_action_price", "alert_max_action_price"):
        amount = _money_to_float(product_row.get(key))
        if amount is not None and amount > 0:
            return amount, _money_currency(product_row.get(key)), key
    return None, "", ""


def _build_promotion(
    action: dict[str, Any],
    product_row: dict[str, Any] | None,
    payload: dict[str, Any] | None,
) -> dict[str, Any]:
    payload = payload or {}
    product_row = product_row or {}
    action_id = _action_id_of(action)
    action_type = str(action.get("action_type") or "")
    is_voucher = bool(action.get("is_voucher_action"))
    title = str(action.get("title") or "")
    date_from = str(action.get("date_start") or "")
    date_to = str(action.get("date_end") or "")
    freeze_date = str(action.get("freeze_date") or "")
    status = _promo_status(action)
    base_mode = classify_exit_mode(action)

    action_price_raw = product_row.get("action_price")
    max_price_raw = product_row.get("max_action_price")
    alert_raw = product_row.get("alert_max_action_price")
    min_seller_raw = product_row.get("min_seller_price")
    action_price = _money_to_float(action_price_raw)
    if action_price is None:
        action_price = _money_to_float(product_row.get("price"))
    max_action_price = _money_to_float(max_price_raw)
    alert_max_action_price = _money_to_float(alert_raw)
    min_seller_price = _money_to_float(min_seller_raw)
    currency = (
        _money_currency(action_price_raw)
        or _money_currency(max_price_raw)
        or _money_currency(alert_raw)
        or _money_currency(min_seller_raw)
        or str(payload.get("currency") or "").strip().upper()
    )
    base_price = _money_to_float(product_row.get("price"))
    if base_price is None:
        base_price = _money_to_float(payload.get("salePrice"))
    old_price = _money_to_float(payload.get("oldPrice"))
    if old_price is not None and old_price <= 0:
        old_price = None

    limit_amount, _limit_currency, _limit_source = _resolve_boost_limit(product_row)
    exitable = True
    exit_mode = base_mode
    disabled_reason = ""
    if not action_id:
        exitable = False
        exit_mode = "unsupported"
        disabled_reason = UNRESOLVED_ACTION_REASON
    elif status == "ended":
        exitable = False
        exit_mode = "unsupported"
        disabled_reason = "活动已结束"
    elif status == "planned":
        exitable = False
        exit_mode = "unsupported"
        disabled_reason = "活动尚未开始，暂不可退出"
    elif status == "frozen":
        exitable = False
        exit_mode = "unsupported"
        disabled_reason = "活动冻结中，暂不可退出"
    elif base_mode == "unsupported":
        exitable = False
        exit_mode = "unsupported"
        disabled_reason = "暂不支持退出该类型促销活动"
    elif base_mode == "price_raise" and not limit_amount:
        exitable = False
        exit_mode = "unsupported"
        disabled_reason = "未返回活动限价，无法通过调价退出"

    stock_raw = product_row.get("stock")
    try:
        stock = int(stock_raw) if stock_raw is not None else None
    except (TypeError, ValueError):
        stock = None

    return {
        "actionId": action_id or None,
        "title": title,
        "actionType": action_type,
        "isVoucher": is_voucher,
        "discountType": str(action.get("discount_type") or ""),
        "discountValue": _maybe_number(action.get("discount_value")),
        "dateFrom": date_from,
        "dateTo": date_to,
        "freezeDate": freeze_date,
        "status": status,
        "addMode": str(product_row.get("add_mode") or ""),
        "actionPrice": action_price,
        "maxActionPrice": max_action_price,
        "alertMaxActionPrice": alert_max_action_price,
        "alertMaxActionPriceFailed": bool(product_row.get("alert_max_action_price_failed")),
        "minSellerPrice": min_seller_price,
        "basePrice": base_price,
        "oldPrice": old_price,
        "currency": currency,
        "stock": stock,
        "source": "actions_products",
        "exitMode": exit_mode,
        "exitable": exitable,
        "exitDisabledReason": disabled_reason,
    }


def _fallback_disabled_reason(title: str, *, resolved: bool) -> str:
    """区分“已确认不在可管理活动列表/不支持 API 退出”与“解析失败暂未解析”。"""
    if not resolved:
        return UNRESOLVED_ACTION_REASON
    lowered = title.lower()
    if "рассрочк" in lowered or "分期" in title or "installment" in lowered:
        return INSTALLMENT_ACTION_UNSUPPORTED_REASON
    return PLATFORM_ACTION_UNSUPPORTED_REASON


def _fallback_promotion_from_marketing(
    marketing_action: dict[str, Any],
    payload: dict[str, Any],
    *,
    resolved: bool = False,
) -> dict[str, Any]:
    title = str(marketing_action.get("title") or "")
    date_from = str(marketing_action.get("dateFrom") or "")
    date_to = str(marketing_action.get("dateTo") or "")
    status = _promo_status({"date_start": date_from, "date_end": date_to})
    base_price = _money_to_float(payload.get("salePrice"))
    old_price = _money_to_float(payload.get("oldPrice"))
    if old_price is not None and old_price <= 0:
        old_price = None
    return {
        "actionId": None,
        "title": title,
        "actionType": "",
        "isVoucher": False,
        "discountType": "",
        "discountValue": _maybe_number(marketing_action.get("value")),
        "dateFrom": date_from,
        "dateTo": date_to,
        "freezeDate": "",
        "status": status,
        "addMode": "",
        "actionPrice": None,
        "maxActionPrice": None,
        "alertMaxActionPrice": None,
        "alertMaxActionPriceFailed": False,
        "minSellerPrice": None,
        "basePrice": base_price,
        "oldPrice": old_price,
        "currency": str(payload.get("currency") or "").strip().upper(),
        "stock": None,
        "source": "price_detail",
        "exitMode": "unsupported",
        "exitable": False,
        "exitDisabledReason": _fallback_disabled_reason(title, resolved=resolved),
    }


def _price_breakdown(payload: dict[str, Any]) -> dict[str, Any]:
    old_price = _money_to_float(payload.get("oldPrice"))
    promo_price = _money_to_float(payload.get("promoPrice"))
    min_price = _money_to_float(payload.get("minPrice"))
    raw_color = payload.get("priceIndexColor") or ""
    normalized = service.normalize_price_index(raw_color)
    return {
        "currency": str(payload.get("currency") or "").strip().upper(),
        "sale": _money_to_float(payload.get("salePrice")),
        "old": old_price if old_price and old_price > 0 else None,
        "promo": promo_price if promo_price and promo_price > 0 else None,
        "min": min_price if min_price and min_price > 0 else None,
        "minValidUntil": payload.get("minPriceValidUntil") or None,
        "priceIndexColor": raw_color,
        "priceIndexKey": normalized,
        "priceIndexLabel": service.price_index_label(raw_color),
        "commissionPercent": payload.get("commissionPercent"),
        "commissionAmount": payload.get("commissionAmount"),
        "saleSchema": payload.get("saleSchema") or "",
    }


def _build_promotion_detail(
    item: dict[str, Any],
    payload: dict[str, Any],
    matches: list[dict[str, Any]],
    *,
    source: str,
    stale: bool,
    degraded: bool,
    message: str,
    resolved: bool = False,
) -> dict[str, Any]:
    promotions: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    for match in matches or []:
        action = match.get("action") or {}
        product = match.get("product") or {}
        promo = _build_promotion(action, product, payload)
        action_id = str(promo.get("actionId") or "")
        if action_id and action_id in seen_ids:
            continue
        if action_id:
            seen_ids.add(action_id)
        title_key = str(promo.get("title") or "").strip().lower()
        if title_key:
            seen_titles.add(title_key)
        promotions.append(promo)

    marketing_actions = payload.get("marketingActions")
    if isinstance(marketing_actions, list):
        for raw in marketing_actions:
            if not isinstance(raw, dict):
                continue
            title_key = str(raw.get("title") or "").strip().lower()
            if title_key and title_key in seen_titles:
                continue
            promotions.append(_fallback_promotion_from_marketing(raw, payload, resolved=resolved))
            if title_key:
                seen_titles.add(title_key)

    entity_payload = dict(payload)
    entity_payload["currency"] = str(payload.get("currency") or "").strip().upper()
    entity_payload.setdefault("marketingActions", [])
    entity_payload.setdefault("priceIndexColor", "")
    entity_payload.setdefault("priceIndexKey", service.normalize_price_index(entity_payload.get("priceIndexColor")))
    entity_payload.setdefault("priceIndexLabel", service.price_index_label(entity_payload.get("priceIndexColor")))

    first_currency = next((p.get("currency") for p in promotions if p.get("currency")), "")
    return {
        "itemId": item.get("id"),
        "productId": str(item.get("ozonProductId") or item.get("productId") or ""),
        "offerId": str(item.get("ozonOfferId") or item.get("sku") or ""),
        "title": str(item.get("title") or ""),
        "storeId": item.get("storeId"),
        "currency": entity_payload.get("currency") or first_currency or "",
        "source": source,
        "stale": bool(stale),
        "degraded": bool(degraded),
        "message": message or "",
        "syncedAt": str(payload.get("syncedAt") or ""),
        "participating": len(promotions) > 0,
        "participatingCount": len(promotions),
        "promotions": promotions,
        "priceBreakdown": _price_breakdown(payload),
    }


def _normalize_products_response(response: Any) -> dict[str, Any]:
    if isinstance(response, list):
        return {"products": [p for p in response if isinstance(p, dict)], "total": None, "last_id": ""}
    if not isinstance(response, dict):
        return {"products": [], "total": None, "last_id": ""}
    payload = response.get("result") if isinstance(response.get("result"), dict) else response
    products = payload.get("products")
    if not isinstance(products, list):
        products = payload.get("items") if isinstance(payload.get("items"), list) else []
    return {
        "products": [p for p in products if isinstance(p, dict)],
        "total": payload.get("total"),
        "last_id": str(payload.get("last_id") or ""),
    }


def _product_id_of(product: dict[str, Any]) -> str:
    return str(product.get("id") or product.get("product_id") or "").strip()


def _action_id_arg(action_id: str) -> int | str:
    return int(action_id) if str(action_id).isdigit() else action_id


def _find_product_in_action(
    action_id: str,
    product_id: str,
    creds: dict[str, str],
    *,
    max_pages: int = MAX_PRODUCTS_PAGES,
) -> dict[str, Any] | None:
    last_id = ""
    seen = 0
    for _ in range(max_pages):
        response = ozon_client.get_promo_products(
            _action_id_arg(action_id),
            limit=PAGE_LIMIT,
            last_id=last_id,
            client_id=creds["client_id"],
            api_key=creds["api_key"],
        )
        normalized = _normalize_products_response(response)
        products = normalized["products"]
        for product in products:
            if _product_id_of(product) == str(product_id):
                return product
        seen += len(products)
        next_last_id = normalized["last_id"]
        if not products or not next_last_id or next_last_id == last_id or seen >= MAX_PRODUCTS_PAGES * PAGE_LIMIT:
            break
        last_id = next_last_id
    return None


def _store_actions(store_key: str, creds: dict[str, str], *, force: bool = False) -> list[dict[str, Any]]:
    entry = _cache_entry(store_key)
    now = time.time()
    if not force and entry.get("actions") is not None and float(entry.get("actions_expires_at") or 0) > now:
        return list(entry["actions"])
    actions = ozon_client.list_promos(client_id=creds["client_id"], api_key=creds["api_key"])
    if not isinstance(actions, list):
        actions = []
    actions = [a for a in actions if isinstance(a, dict)]
    with _cache_lock:
        entry["actions"] = actions
        entry["actions_by_id"] = {_action_id_of(a): a for a in actions if _action_id_of(a)}
        entry["actions_expires_at"] = time.time() + STORE_CACHE_TTL
    return list(actions)


def _resolve_product_matches(
    product_id: str,
    creds: dict[str, str],
    store_key: str,
    *,
    marketing_actions: list[dict[str, Any]] | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    entry = _cache_entry(store_key)
    pid_key = str(product_id)
    now = time.time()
    cached = (entry.get("product_matches") or {}).get(pid_key)
    if not force and cached and float(cached.get("expires_at") or 0) > now:
        return list(cached.get("matches") or [])

    actions = _store_actions(store_key, creds, force=force)
    candidates: list[dict[str, Any]] = []
    for action in actions:
        if not action.get("is_participating"):
            continue
        if _promo_status(action) == "ended":
            continue
        candidates.append(action)
    desired_titles = {
        str(a.get("title") or "").strip().lower()
        for a in (marketing_actions or [])
        if isinstance(a, dict) and str(a.get("title") or "").strip()
    }
    if desired_titles:
        candidates.sort(
            key=lambda a: 0 if str(a.get("title") or "").strip().lower() in desired_titles else 1
        )
    matches: list[dict[str, Any]] = []
    for action in candidates[:MAX_ACTIONS_PER_PRODUCT]:
        action_id = _action_id_of(action)
        if not action_id:
            continue
        product = _find_product_in_action(action_id, pid_key, creds)
        if product is not None:
            matches.append({"action": action, "product": product})
    with _cache_lock:
        entry.setdefault("product_matches", {})[pid_key] = {
            "expires_at": time.time() + STORE_CACHE_TTL,
            "matches": matches,
        }
    return list(matches)


def _cached_matches(store_key: str, product_id: str) -> list[dict[str, Any]]:
    entry = _store_cache.get(store_key)
    if not entry:
        return []
    cached = (entry.get("product_matches") or {}).get(str(product_id))
    if not cached or float(cached.get("expires_at") or 0) <= time.time():
        return []
    return list(cached.get("matches") or [])


def _cached_resolution(store_key: str, product_id: str) -> tuple[bool, list[dict[str, Any]]]:
    """返回 (是否已完成过活动商品解析, 匹配列表)；即使 0 匹配也代表已解析。"""
    entry = _store_cache.get(store_key)
    if not entry:
        return False, []
    cached = (entry.get("product_matches") or {}).get(str(product_id))
    if not cached or float(cached.get("expires_at") or 0) <= time.time():
        return False, []
    return True, list(cached.get("matches") or [])


def _normalize_cached_payload(cached_detail: dict[str, Any]) -> dict[str, Any]:
    payload = dict(cached_detail or {})
    if not isinstance(payload.get("marketingActions"), list):
        payload["marketingActions"] = []
    if not payload.get("priceIndexKey"):
        payload["priceIndexKey"] = service.normalize_price_index(payload.get("priceIndexColor"))
    if not payload.get("priceIndexLabel"):
        payload["priceIndexLabel"] = service.price_index_label(payload.get("priceIndexColor"))
    return payload


def _detail_from_cache(
    item: dict[str, Any],
    cached_detail: dict[str, Any],
    store_key: str,
    *,
    message: str = "",
    stale: bool = False,
) -> dict[str, Any]:
    payload = _normalize_cached_payload(cached_detail)
    product_id = str(item.get("ozonProductId") or item.get("productId") or "")
    resolved, matches = _cached_resolution(store_key, product_id)
    return _build_promotion_detail(
        item,
        payload,
        matches,
        source="cache",
        stale=stale,
        degraded=False,
        message=message,
        resolved=resolved,
    )


def _promotion_error_from_read(exc: OzonAPIError, prefix: str) -> PromotionError:
    status = exc.status_code
    if status in (401, 403):
        return PromotionError(FORBIDDEN_DETAIL, 403, "OZON_FORBIDDEN")
    if status == 429:
        return PromotionError(RATE_LIMITED_DETAIL, 429, "OZON_RATE_LIMITED", headers={"Retry-After": "30"})
    return PromotionError(f"{prefix}：{exc.message}", 502, "OZON_UPSTREAM_ERROR")


def _item_cached_price_detail(item: dict[str, Any]) -> dict[str, Any] | None:
    cached = item.get("priceDetail")
    return cached if isinstance(cached, dict) and cached else None


def get_promotion_detail(session: Session, item_id: int, *, refresh: bool = False) -> dict[str, Any]:
    """组装促销详情：实时 v5 prices + v1 actions + v2 actions/products（分页匹配）。"""
    item = service.find_by_id(session, item_id)
    if not item:
        raise PromotionError("在线商品不存在", 404, "ITEM_NOT_FOUND")

    cached_detail = _item_cached_price_detail(item)
    client_id, api_key, _store_name, store_pk = service.get_store_info(session, item.get("storeId"))
    has_creds = bool(client_id and api_key)
    store_key = _store_key(store_pk if store_pk is not None else item.get("storeId"), client_id)

    if not refresh and cached_detail:
        return _detail_from_cache(item, cached_detail, store_key)

    if not has_creds:
        if cached_detail and not refresh:
            return _detail_from_cache(item, cached_detail, store_key)
        raise PromotionError(CREDENTIALS_MISSING_DETAIL, 401, "CREDENTIALS_MISSING")

    creds = {"client_id": str(client_id), "api_key": str(api_key)}
    offer_id = str(item.get("ozonOfferId") or item.get("sku") or "").strip()
    product_id = str(item.get("ozonProductId") or item.get("productId") or "").strip()

    try:
        rows = ozon_client.get_product_prices(
            offer_ids=[offer_id] if offer_id else None,
            product_ids=[product_id] if product_id and not offer_id else None,
            client_id=creds["client_id"],
            api_key=creds["api_key"],
        )
    except OzonAPIError as exc:
        mapped = _promotion_error_from_read(exc, "获取促销信息失败")
        if mapped.status_code in (403, 429):
            raise mapped from exc
        if cached_detail:
            payload = _normalize_cached_payload(cached_detail)
            synced_at = str(payload.get("syncedAt") or "").strip()
            message = f"实时获取失败，当前为 {synced_at or '上次同步'} 的缓存数据"
            return _detail_from_cache(item, cached_detail, store_key, message=message, stale=True)
        raise mapped from exc

    if not rows:
        if cached_detail:
            synced_at = str(cached_detail.get("syncedAt") or "").strip()
            message = f"实时获取失败，当前为 {synced_at or '上次同步'} 的缓存数据"
            return _detail_from_cache(item, cached_detail, store_key, message=message, stale=True)
        raise PromotionError("获取促销信息失败：Ozon 未返回该商品价格信息", 502, "OZON_UPSTREAM_ERROR")

    payload = service.price_detail_payload(rows[0] if isinstance(rows[0], dict) else {}, "")
    service.update_local(session, item_id, {"priceDetail": payload})
    session.flush()

    matches: list[dict[str, Any]] = []
    degraded = False
    resolved = False
    message = ""
    try:
        matches = _resolve_product_matches(
            product_id,
            creds,
            store_key,
            marketing_actions=payload.get("marketingActions") or [],
        )
        resolved = True
    except OzonAPIError as exc:
        mapped = _promotion_error_from_read(exc, "获取促销活动信息失败")
        if mapped.status_code in (403, 429):
            raise mapped from exc
        degraded = True
        message = f"活动归属解析失败：{exc.message}"

    return _build_promotion_detail(
        item,
        payload,
        matches,
        source="live",
        stale=False,
        degraded=degraded,
        message=message,
        resolved=resolved,
    )


# ===== 退出编排 =====


def _request_hash(item_id: int, action_id: str, expect_product_id: str, expect_action_title: str) -> str:
    canonical = json.dumps(
        {
            "itemId": int(item_id),
            "actionId": str(action_id),
            "expectProductId": str(expect_product_id),
            "expectActionTitle": str(expect_action_title),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(canonical.encode("utf-8")).hexdigest()


def _response_product_ids(response: Any) -> list[Any]:
    if isinstance(response, list):
        return response
    if not isinstance(response, dict):
        return []
    payload = response.get("result") if isinstance(response.get("result"), dict) else response
    ids: list[Any] = []
    for key in ("product_ids", "deactivated_product_ids"):
        value = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(value, list):
            ids.extend(value)
    return ids


def _ids_contain(values: Any, product_id: str) -> bool:
    if not isinstance(values, list):
        return False
    target = str(product_id).strip()
    for item in values:
        if isinstance(item, dict):
            candidate = item.get("product_id") if item.get("product_id") is not None else item.get("id")
        else:
            candidate = item
        if str(candidate if candidate is not None else "").strip() == target:
            return True
    return False


def _find_product_reason(entries: Any, product_id: str) -> str:
    if not isinstance(entries, list):
        return ""
    target = str(product_id).strip()
    for entry in entries:
        if isinstance(entry, dict):
            candidate = entry.get("product_id") if entry.get("product_id") is not None else entry.get("id")
            if str(candidate if candidate is not None else "").strip() != target:
                continue
            reason = entry.get("reason") or entry.get("message") or entry.get("error")
            if isinstance(reason, dict):
                reason = reason.get("message") or reason.get("description") or json.dumps(reason, ensure_ascii=False)
            return str(reason or "Ozon 未接受该商品")
        if str(entry).strip() == target:
            return "Ozon 未接受该商品"
    return ""


def _finish_failure(
    session: Session,
    record: OnlinePromotionExit,
    error: PromotionError,
    *,
    status: str = "failed",
    response_payload: dict[str, Any] | None = None,
) -> PromotionError:
    record.status = status
    record.error_code = error.code
    record.error_message = error.message
    record.response_payload = response_payload or {
        "status": status,
        "errorCode": error.code,
        "errorMessage": error.message,
    }
    record.finished_at = datetime.now()
    session.flush()
    return error


def _handle_write_ozon_error(
    session: Session,
    record: OnlinePromotionExit,
    exc: OzonAPIError,
) -> PromotionError:
    request_id = str(record.id)
    if exc.status_code == 429:
        error = PromotionError(RATE_LIMITED_DETAIL, 429, "OZON_RATE_LIMITED", headers={"Retry-After": "30"})
        return _finish_failure(session, record, error, response_payload={"ozonError": exc.message, "statusCode": 429})
    if exc.status_code in (401, 403):
        error = PromotionError(FORBIDDEN_DETAIL, 403, "OZON_FORBIDDEN")
        return _finish_failure(session, record, error, response_payload={"ozonError": exc.message, "statusCode": exc.status_code})
    if exc.status_code is None:
        # 网络错误/超时：写操作可能已到达 Ozon，落库 unknown，禁止自动重发。
        record.status = "unknown"
        record.error_code = "OZON_TIMEOUT_UNKNOWN"
        record.error_message = exc.message
        record.response_payload = {"status": "unknown", "ozonError": exc.message}
        record.finished_at = datetime.now()
        session.flush()
        return PromotionError(
            f"退出结果未知：{exc.message}，请刷新确认结果（请勿重复提交）",
            504,
            "OZON_TIMEOUT_UNKNOWN",
            extra={"requestId": request_id, "status": "unknown", "actionId": record.action_id},
        )
    rejected = exc.status_code in (400, 404, 409)
    code = "OZON_REJECTED" if rejected else "OZON_UPSTREAM_ERROR"
    status = 409 if rejected else 502
    error = PromotionError(f"Ozon 拒绝退出促销：{exc.message}", status, code)
    return _finish_failure(session, record, error, response_payload={"ozonError": exc.message, "statusCode": exc.status_code})


def _audit_response(
    response: dict[str, Any],
    *,
    ozon_response: Any = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": response.get("status"),
        "actionId": response.get("actionId"),
        "actionTitle": response.get("actionTitle"),
        "exitMode": response.get("exitMode"),
        "message": response.get("message"),
        "alreadyExited": bool(response.get("alreadyExited")),
    }
    if ozon_response is not None:
        payload["ozonResponse"] = ozon_response
    if warnings:
        payload["warnings"] = warnings
    return payload


def _live_action_and_product(
    action_id: str,
    product_id: str,
    creds: dict[str, str],
    store_key: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    actions = _store_actions(store_key, creds, force=True)
    action = next((a for a in actions if _action_id_of(a) == str(action_id)), None)
    if not action:
        return None, None
    if not action.get("is_participating"):
        return action, None
    product = _find_product_in_action(str(action_id), str(product_id), creds)
    return action, product


def _refresh_after_exit(
    session: Session,
    item_id: int,
    store_key: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    clear_store_cache(store_key)
    try:
        detail = get_promotion_detail(session, item_id, refresh=True)
    except PromotionError as exc:
        item = service.find_by_id(session, item_id) or {}
        cached = _item_cached_price_detail(item)
        if cached:
            detail = _detail_from_cache(
                item,
                cached,
                store_key,
                message=f"退出已提交，但回读详情失败：{exc.message}",
                stale=True,
            )
            return detail, cached
        raise
    item = service.find_by_id(session, item_id) or {}
    price_detail = item.get("priceDetail") if isinstance(item.get("priceDetail"), dict) else None
    return detail, price_detail


def _idempotent_success_response(
    session: Session,
    item: dict[str, Any],
    record: OnlinePromotionExit,
    store_key: str,
) -> dict[str, Any]:
    item_id = int(item["id"])
    price_detail: dict[str, Any] | None = None
    try:
        detail, price_detail = _refresh_after_exit(session, item_id, store_key)
    except PromotionError:
        cached = _item_cached_price_detail(item)
        detail = _detail_from_cache(item, cached or {}, store_key, stale=bool(cached))
        price_detail = cached
    stored = record.response_payload if isinstance(record.response_payload, dict) else {}
    action_title = record.action_title or record.action_id
    already_exited = bool(stored.get("alreadyExited"))
    message = stored.get("message") or (
        "商品当前不在该促销活动中，无需退出" if already_exited else f"已退出促销活动：{action_title}"
    )
    return {
        "requestId": str(record.id),
        "status": "succeeded",
        "actionId": record.action_id,
        "actionTitle": action_title,
        "exitMode": record.exit_mode or str(stored.get("exitMode") or ""),
        "message": message,
        "alreadyExited": already_exited,
        "promotions": detail,
        "priceDetail": price_detail,
    }


def exit_promotion(
    session: Session,
    item_id: int,
    body: ExitPromotionRequest,
    *,
    operator: str = "system",
) -> dict[str, Any]:
    """退出促销：幂等/审计 + 实时核验 + 单次写调用 + 回读刷新。"""
    if not body.confirmed:
        raise PromotionError("必须确认退出操作（confirmed=true）", 422, "VALIDATION_ERROR")

    item = service.find_by_id(session, item_id)
    if not item:
        raise PromotionError("在线商品不存在", 404, "ITEM_NOT_FOUND")

    client_id, api_key, _store_name, store_pk = service.get_store_info(session, item.get("storeId"))
    if not client_id or not api_key:
        raise PromotionError(CREDENTIALS_MISSING_DETAIL, 401, "CREDENTIALS_MISSING")
    creds = {"client_id": str(client_id), "api_key": str(api_key)}

    local_product_id = str(item.get("ozonProductId") or item.get("productId") or "").strip()
    expect_product_id = str(body.expectProductId).strip()
    if not local_product_id or expect_product_id != local_product_id:
        raise PromotionError("商品 Ozon ID 不匹配，请刷新后重试", 409, "PRODUCT_MISMATCH")

    request_id = str(body.requestId)
    action_id = str(body.actionId)
    expect_title = str(body.expectActionTitle).strip()
    request_hash = _request_hash(int(item["id"]), action_id, expect_product_id, expect_title)
    store_key = _store_key(store_pk if store_pk is not None else item.get("storeId"), client_id)

    existing = session.get(OnlinePromotionExit, request_id)
    if existing is not None:
        if existing.request_hash and existing.request_hash != request_hash:
            raise PromotionError("同一请求编号已用于其他商品或促销操作", 409, "ALREADY_CHANGED")
        if existing.status == "succeeded":
            return _idempotent_success_response(session, item, existing, store_key)
        if existing.status in ("submitting", "unknown"):
            raise PromotionError(
                "该退出请求正在处理或结果待确认，请刷新后再试",
                409,
                "EXIT_IN_PROGRESS",
                extra={"requestId": request_id, "status": existing.status},
            )

    pending = session.scalars(
        select(OnlinePromotionExit).where(
            OnlinePromotionExit.online_product_id == int(item["id"]),
            OnlinePromotionExit.action_id == action_id,
            OnlinePromotionExit.status.in_(("submitting", "unknown")),
            OnlinePromotionExit.id != request_id,
        )
    ).first()
    if pending is not None:
        raise PromotionError(
            "该商品此促销活动存在处理中或结果待确认的退出请求，请稍后刷新再试",
            409,
            "EXIT_IN_PROGRESS",
            extra={"requestId": pending.id, "status": pending.status},
        )

    now = datetime.now()
    record = existing
    if record is None:
        record = OnlinePromotionExit(id=request_id, created_at=now)
        session.add(record)
    record.store_id = int(store_pk or item.get("storeId") or 0)
    record.online_product_id = int(item["id"])
    record.ozon_product_id = local_product_id
    record.offer_id = str(item.get("ozonOfferId") or item.get("sku") or "")[:128]
    record.action_id = action_id[:32]
    record.action_title = expect_title[:255]
    record.action_type = ""
    record.exit_mode = ""
    record.status = "submitting"
    record.request_hash = request_hash
    record.request_payload = {
        "requestId": request_id,
        "actionId": action_id,
        "expectProductId": expect_product_id,
        "expectActionTitle": expect_title,
        "confirmed": True,
    }
    record.response_payload = None
    record.error_code = ""
    record.error_message = ""
    record.operator = operator or "system"
    record.finished_at = None
    session.flush()

    # 1) 实时核验活动/商品归属（绕过 300s 短缓存）
    try:
        action, product = _live_action_and_product(action_id, local_product_id, creds, store_key)
    except OzonAPIError as exc:
        mapped = _promotion_error_from_read(exc, "核验促销活动失败")
        raise _finish_failure(session, record, mapped) from exc

    if not action or not action.get("is_participating") or product is None:
        if action:
            record.action_title = str(action.get("title") or record.action_title)[:255]
            record.action_type = str(action.get("action_type") or "")[:64]
            mode = classify_exit_mode(action)
            record.exit_mode = mode if mode in ("deactivate", "price_raise") else ""
        detail, price_detail = _refresh_after_exit(session, int(item["id"]), store_key)
        action_title = record.action_title or expect_title
        response = {
            "requestId": request_id,
            "status": "succeeded",
            "actionId": action_id,
            "actionTitle": action_title,
            "exitMode": record.exit_mode,
            "message": "商品当前不在该促销活动中，无需退出",
            "alreadyExited": True,
            "promotions": detail,
            "priceDetail": price_detail,
        }
        record.status = "succeeded"
        record.error_code = ""
        record.error_message = ""
        record.response_payload = _audit_response(response)
        record.finished_at = datetime.now()
        session.flush()
        return response

    actual_title = str(action.get("title") or "")
    action_type = str(action.get("action_type") or "")
    record.action_title = (actual_title or expect_title)[:255]
    record.action_type = action_type[:64]

    if actual_title and expect_title and actual_title.strip() != expect_title:
        error = PromotionError(
            f"活动标题已变化（当前为「{actual_title}」），请刷新后重试",
            409,
            "ALREADY_CHANGED",
        )
        raise _finish_failure(session, record, error)

    promo = _build_promotion(action, product, {"currency": "", "salePrice": None, "oldPrice": None})
    record.exit_mode = str(promo.get("exitMode") or "")[:24]
    if not promo.get("exitable"):
        reason = str(promo.get("exitDisabledReason") or "该促销活动当前不可退出")
        error = PromotionError(
            reason,
            409,
            "PROMO_NOT_EXITABLE",
            extra={"actionId": action_id, "exitDisabledReason": reason},
        )
        raise _finish_failure(session, record, error)

    exit_mode = str(promo.get("exitMode") or "")
    ozon_response: Any = None
    warnings: list[str] = []
    product_id_int: int | None = None
    if exit_mode == "price_raise":
        product_id_int = _positive_int(local_product_id)
        if product_id_int is None:
            error = PromotionError("商品 Ozon ID 非数字，无法调价退出", 409, "PROMO_NOT_EXITABLE")
            raise _finish_failure(session, record, error)
        limit_amount, limit_currency, limit_source = _resolve_boost_limit(product)
        if not limit_amount:
            error = PromotionError("未返回活动限价，无法通过调价退出", 409, "PROMO_NOT_EXITABLE")
            raise _finish_failure(session, record, error)
        currency = (
            limit_currency
            or str(promo.get("currency") or "").strip().upper()
            or str(item.get("currency") or "").strip().upper()
        )
        if not currency:
            error = PromotionError("缺少活动币种，无法调价退出", 409, "PROMO_NOT_EXITABLE")
            raise _finish_failure(session, record, error)
        if limit_source != "max_action_price":
            warnings.append(f"使用 {limit_source} 作为退出限价")
        target_amount = _format_amount(limit_amount)
        try:
            ozon_response = ozon_client.update_promo_products(
                int(action_id),
                [
                    {
                        "product_id": product_id_int,
                        "action_price": {"amount": target_amount, "currency": currency},
                    }
                ],
                client_id=creds["client_id"],
                api_key=creds["api_key"],
            )
        except OzonAPIError as exc:
            raise _handle_write_ozon_error(session, record, exc) from exc
        payload_resp = ozon_response.get("result") if isinstance(ozon_response, dict) and isinstance(ozon_response.get("result"), dict) else ozon_response
        payload_resp = payload_resp if isinstance(payload_resp, dict) else {}
        rejected_reason = _find_product_reason(payload_resp.get("rejected"), local_product_id)
        warning_reason = _find_product_reason(payload_resp.get("warnings"), local_product_id)
        deactivated_ids = payload_resp.get("deactivated_product_ids")
        if rejected_reason:
            error = PromotionError(f"Ozon 拒绝调价退出：{rejected_reason}", 502, "OZON_REJECTED")
            raise _finish_failure(
                session,
                record,
                error,
                response_payload=_audit_response(
                    {"status": "failed", "actionId": action_id, "actionTitle": actual_title, "exitMode": exit_mode},
                    ozon_response=ozon_response,
                ),
            )
        if warning_reason:
            error = PromotionError(f"Ozon 调价退出返回警告：{warning_reason}", 502, "OZON_REJECTED")
            raise _finish_failure(
                session,
                record,
                error,
                response_payload=_audit_response(
                    {"status": "failed", "actionId": action_id, "actionTitle": actual_title, "exitMode": exit_mode},
                    ozon_response=ozon_response,
                ),
            )
        if not _ids_contain(deactivated_ids, local_product_id):
            error = PromotionError("Ozon 未确认调价退出：deactivated_product_ids 未包含该商品", 502, "OZON_REJECTED")
            raise _finish_failure(
                session,
                record,
                error,
                response_payload=_audit_response(
                    {"status": "failed", "actionId": action_id, "actionTitle": actual_title, "exitMode": exit_mode},
                    ozon_response=ozon_response,
                ),
            )
    else:
        try:
            ozon_response = ozon_client.deactivate_promo_products(
                int(action_id),
                [local_product_id],
                client_id=creds["client_id"],
                api_key=creds["api_key"],
            )
        except OzonAPIError as exc:
            raise _handle_write_ozon_error(session, record, exc) from exc
        removed_ids = _response_product_ids(ozon_response)
        if not _ids_contain(removed_ids, local_product_id):
            error = PromotionError("Ozon 未移除该商品（响应未包含该 product_id），退出失败", 502, "OZON_REJECTED")
            raise _finish_failure(
                session,
                record,
                error,
                response_payload=_audit_response(
                    {"status": "failed", "actionId": action_id, "actionTitle": actual_title, "exitMode": exit_mode},
                    ozon_response=ozon_response,
                ),
            )

    # 2) 写后回读：清店铺缓存并实时刷新详情/价格明细
    title_lower = str(action.get("title") or "").lower()
    is_voucher = (
        bool(action.get("is_voucher_action"))
        or any(tok in action_type.upper() for tok in ("VOUCHER", "PROMO_CODE", "PROMOCODE", "COUPON"))
        or "промокод" in title_lower
        or "优惠码" in title_lower
    )
    try:
        detail, price_detail = _refresh_after_exit(session, int(item["id"]), store_key)
    except PromotionError as exc:
        if exit_mode == "deactivate" and not is_voucher:
            error = PromotionError(f"退出后回读校验失败：{exc.message}", 502, "OZON_UPSTREAM_ERROR")
            record.status = "unknown"
            record.error_code = error.code
            record.error_message = error.message
            record.response_payload = _audit_response(
                {"status": "unknown", "actionId": action_id, "actionTitle": actual_title, "exitMode": exit_mode},
                ozon_response=ozon_response,
                warnings=warnings,
            )
            record.finished_at = datetime.now()
            session.flush()
            raise PromotionError(
                f"退出结果待确认：{error.message}，请刷新后确认",
                504,
                "OZON_TIMEOUT_UNKNOWN",
                extra={"requestId": request_id, "status": "unknown", "actionId": action_id},
            ) from exc
        detail, price_detail = _refresh_after_exit_fallback(session, item, item_id, store_key, exc.message)

    # 普通折扣先尝试 deactivate：必须以回读校验确认商品已不在该活动
    if exit_mode == "deactivate" and not is_voucher:
        still_present = [
            p for p in (detail.get("promotions") or []) if str(p.get("actionId") or "") == action_id
        ]
        if still_present:
            error = PromotionError(
                "Ozon 未移除该商品，普通折扣活动可能不支持直接退出，请在 Ozon 卖家后台操作",
                409,
                "OZON_REJECTED",
            )
            record.status = "failed"
            record.error_code = error.code
            record.error_message = error.message
            record.response_payload = _audit_response(
                {"status": "failed", "actionId": action_id, "actionTitle": actual_title, "exitMode": exit_mode},
                ozon_response=ozon_response,
                warnings=warnings,
            )
            record.finished_at = datetime.now()
            session.flush()
            raise error

    action_title = actual_title or expect_title
    response = {
        "requestId": request_id,
        "status": "succeeded",
        "actionId": action_id,
        "actionTitle": action_title,
        "exitMode": exit_mode,
        "message": f"已退出促销活动：{action_title}",
        "alreadyExited": False,
        "promotions": detail,
        "priceDetail": price_detail,
    }
    record.status = "succeeded"
    record.exit_mode = exit_mode[:24]
    record.response_payload = _audit_response(response, ozon_response=ozon_response, warnings=warnings)
    record.error_code = ""
    record.error_message = ""
    record.finished_at = datetime.now()
    session.flush()
    return response


def _refresh_after_exit_fallback(
    session: Session,
    item: dict[str, Any],
    item_id: int,
    store_key: str,
    reason: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    cached = _item_cached_price_detail(item) or _item_cached_price_detail(
        service.find_by_id(session, item_id) or {}
    )
    detail = _detail_from_cache(
        item,
        cached or {},
        store_key,
        message=f"退出成功，但回读详情失败：{reason}",
        stale=bool(cached),
    )
    return detail, cached


def get_exit_status(session: Session, item_id: int, request_id: str) -> dict[str, Any]:
    """查询某次退出尝试的审计状态（超时后恢复确认用）。"""
    item = service.find_by_id(session, item_id)
    if not item:
        raise PromotionError("在线商品不存在", 404, "ITEM_NOT_FOUND")
    record = session.get(OnlinePromotionExit, str(request_id))
    if record is None or int(record.online_product_id) != int(item["id"]):
        raise PromotionError("未找到该退出请求记录", 404, "PROMO_EXIT_NOT_FOUND")
    message = record.error_message or ""
    if record.status == "succeeded" and not message:
        stored = record.response_payload if isinstance(record.response_payload, dict) else {}
        message = str(stored.get("message") or f"已退出促销活动：{record.action_title or record.action_id}")
    return {
        "requestId": record.id,
        "status": record.status,
        "actionId": record.action_id,
        "actionTitle": record.action_title,
        "actionType": record.action_type,
        "exitMode": record.exit_mode,
        "errorCode": record.error_code,
        "errorMessage": record.error_message,
        "message": message,
        "createdAt": record.created_at.isoformat() if record.created_at else None,
        "finishedAt": record.finished_at.isoformat() if record.finished_at else None,
    }
