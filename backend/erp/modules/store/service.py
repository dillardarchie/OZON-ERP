"""店铺管理服务。

自旧 models/account.py（Store 部分）+ store_routes.py 平移：
- API Key 加密存储（enc$v1$），响应统一掩码；
- Cookie 绑定（扩展回连）自动建店/更新；
- 提供 Ozon 凭据 provider（ozon_client 的凭据接缝）。
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from ...shared.security import decrypt_secret, encrypt_secret
from .keeper import get_default_profile_dir, keeper
from .models import OzonSellerShop, Store


class StoreError(ValueError):
    """业务错误，router 层转为 HTTP 4xx。"""


# 判定「粘进来的 CK 串」是否具备可用的基本结构。
#
# 重要边界：本函数**不是**会话有效性校验 —— 真正的有效性只能由 Ozon 接口
# 回答（keeper 的 /api/v1/search 探针）。这里只拦住明显不可能工作的输入，
# 避免把垃圾串标成 active 从而污染健康池。
_CK_REQUIRED_COOKIE = "__Secure-access-token"


def assess_pasted_ck(ck: str, client_id: str | None = None) -> tuple[bool, str]:
    """判断粘入的 Cookie 串是否结构上像一份可用的 Ozon 卖家凭证。

    返回 ``(是否接受, 原因)``；原因为空表示接受。

    之所以不能只看子串：``"hello __Secure-access-token world"`` 也包含该
    子串，但它显然不是 Cookie。因此要求该字段以 ``name=value`` 形式出现，
    且值非空。
    """
    raw = (ck or "").strip()
    if not raw:
        return False, "Cookie 为空"

    if _CK_REQUIRED_COOKIE not in raw:
        return False, f"缺少 {_CK_REQUIRED_COOKIE} 字段，不像是 Ozon 卖家凭证"

    # 逐段解析 name=value，要求必需字段有非空的真实取值。
    token_value = ""
    for part in raw.split(";"):
        seg = part.strip()
        if not seg or "=" not in seg:
            continue
        name, _, value = seg.partition("=")
        if name.strip() == _CK_REQUIRED_COOKIE:
            token_value = value.strip()
            break

    if not token_value:
        return False, f"{_CK_REQUIRED_COOKIE} 没有取值，不是有效凭证"

    # 形如 "hello __Secure-access-token world" 的散文不会以 name=value 命中，
    # 走到这里说明字段名没有以分号分隔出现 —— 再兜一道。
    if "=" not in raw:
        return False, "不是 Cookie 格式（缺少 name=value）"

    # 只要求「有非空取值」，不设长度下限。
    # 长度不是可靠信号：真实 Ozon token 是很长的 JWT，但拿长度当门槛会误伤
    # 手工测试/脱敏样本（如 token_abc），而这类串在格式上其实是合法的。
    # 真正的有效性只能由 Ozon 接口回答（see keeper 的 /api/v1/search 探针），
    # 本函数只负责拦住明显不是 Cookie 的输入。
    return True, ""


def _decrypt_api_key(raw: str | None) -> str | None:
    """解密 API Key；加密串无法还原（解密失败）时视为无有效凭证。"""
    if not raw:
        return None
    text = str(raw)
    value = decrypt_secret(text)
    if not value:
        return None
    if text.startswith("enc$v1$") and value == text:
        return None
    return str(value).strip() or None


def store_credential_status(
    session: Session | None,
    store: Store,
    ck_status: str | None = None,
) -> tuple[str, str]:
    """只读判定店铺商品同步凭证状态：返回 (credentialStatus, 中文 reason)。

    - API 凭证完整（授权 active + client_id/store_id + 可解密 api_key）→ ok（无需 CK 记录）；
    - Cookie 授权且无 API 凭证：CK 池有效 → no_api_credential，否则 ck_expired；
    - 其余（未激活 / 缺少 API Key / 解密失败）→ unauthorized。
    不返回密钥或密文。
    """
    api_key = _decrypt_api_key(store.api_key)
    client_ref = str(store.client_id or store.store_id or "").strip()
    if store.auth_status == "active" and client_ref and api_key:
        return "ok", ""
    if store.auth_status == "active" and store.auth_type == "cookie":
        effective_ck = ck_status
        if effective_ck is None:
            effective_ck = ck_status_for_store(session, store) if session is not None else "已失效"
        if effective_ck == "有效":
            return "no_api_credential", "仅 Cookie 授权，未配置 API 凭证，无法同步商品"
        return "ck_expired", "Cookie 授权已失效，请在店铺管理重新绑定 CK"
    return "unauthorized", "未授权：缺少 API 凭证或店铺未激活"


def is_store_syncable(
    session: Session | None,
    store: Store,
    ck_status: str | None = None,
) -> bool:
    return store_credential_status(session, store, ck_status=ck_status)[0] == "ok"


def list_syncable_stores(session: Session) -> list[Store]:
    """全部可同步商品（API 凭证完整且授权 active）的店铺，按 Store.id asc。"""
    stores = find_all(session)
    ck_statuses = ck_status_by_client_ids(
        session, [s.client_id or s.store_id or "" for s in stores]
    )
    return [
        s for s in stores
        if store_credential_status(
            session, s, ck_status=ck_statuses.get((s.client_id or "").strip(), "已失效")
        )[0] == "ok"
    ]


_BALANCE_CURRENCY_PREFIX = "balance_currency_missing"


def _to_decimal(value: Any) -> Decimal | None:
    """Convert int/float/Decimal/numeric-string to a finite Decimal (bool excluded)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = Decimal(text)
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    return None


def _normalize_currency(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    if not code:
        return None
    return code[:8]


def _valid_rate(value: Any) -> Decimal | None:
    rate = _to_decimal(value)
    if rate is None or rate <= 0:
        return None
    return rate


def parse_finance_balance_response(body: Any) -> dict[str, Any]:
    """Parse Ozon cash-flow-statement response into balance amount + currency.

    Returns ``{"ok", "amount", "currency", "error", "warning"}``.
    - ``result.details`` may be a list or a single object (official schema differs);
    - ``end_balance_amount`` accepts int/float/Decimal/numeric string, excluding bool;
    - currency prefers ``result.cash_flows[0].currency_code``, then a single
      currency in ``details.payments[].currency_code``; otherwise ``None`` with a
      ``balance_currency_missing`` warning (never guessed as RUB/CNY).
    """
    result = body.get("result") if isinstance(body, dict) else None
    if not isinstance(result, dict):
        return {"ok": False, "amount": None, "currency": None,
                "error": "财务响应缺少 result", "warning": None}

    details = result.get("details")
    if isinstance(details, dict):
        candidates = [details]
    elif isinstance(details, list):
        candidates = [item for item in details if isinstance(item, dict)]
    else:
        candidates = []
    if not candidates:
        return {"ok": False, "amount": None, "currency": None,
                "error": "财务响应 details 为空", "warning": None}

    detail: dict[str, Any] | None = None
    raw_amount: Any = None
    for item in candidates:
        if "end_balance_amount" in item and item.get("end_balance_amount") is not None:
            detail = item
            raw_amount = item.get("end_balance_amount")
            break
    if detail is None:
        return {"ok": False, "amount": None, "currency": None,
                "error": "财务响应缺少 end_balance_amount", "warning": None}

    amount = _to_decimal(raw_amount)
    if amount is None:
        return {"ok": False, "amount": None, "currency": None,
                "error": f"end_balance_amount 非法: {str(raw_amount)[:40]}", "warning": None}

    currency: str | None = None
    cash_flows = result.get("cash_flows")
    if isinstance(cash_flows, list) and cash_flows and isinstance(cash_flows[0], dict):
        currency = _normalize_currency(cash_flows[0].get("currency_code"))

    warning: str | None = None
    if currency is None:
        payments = detail.get("payments")
        codes: list[str] = []
        if isinstance(payments, list):
            for payment in payments:
                if isinstance(payment, dict):
                    code = _normalize_currency(payment.get("currency_code"))
                    if code:
                        codes.append(code)
        distinct = sorted(set(codes))
        if len(distinct) == 1:
            currency = distinct[0]
        elif len(distinct) > 1:
            warning = f"{_BALANCE_CURRENCY_PREFIX}: payments 存在多币种 {','.join(distinct)}"
        else:
            warning = _BALANCE_CURRENCY_PREFIX

    return {"ok": True, "amount": amount, "currency": currency,
            "error": None, "warning": warning}


def convert_balance_to_cny(amount: Any, currency: Any, rate: Any) -> Decimal | None:
    """Convert original balance to CNY using Decimal ROUND_HALF_UP.

    RUB -> amount / rate; CNY -> unchanged (rounded to 2dp); other currencies
    or missing/invalid/non-positive rates return ``None`` (never fallback).
    Zero always normalizes to ``Decimal("0.00")`` (no negative zero).
    """
    amount_dec = _to_decimal(amount)
    if amount_dec is None:
        return None
    code = _normalize_currency(currency)
    if code == "CNY":
        converted = amount_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    elif code == "RUB":
        rate_dec = _valid_rate(rate)
        if rate_dec is None:
            return None
        converted = (amount_dec / rate_dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        return None
    if converted == 0:
        return Decimal("0.00")
    return converted


def get_balance_rate_context(session: Session) -> dict[str, Any]:
    """Read CNY->RUB rate context from pricing service; degrade on any error."""
    try:
        from ..pricing import service as pricing_service

        ctx = pricing_service.get_exchange_rate_context(session)
        raw_rate = ctx.get("rate") if isinstance(ctx, dict) else None
        rate_dec = _valid_rate(raw_rate)
        if rate_dec is None:
            return {"rate": None, "updatedAt": None, "source": "unavailable"}
        return {
            "rate": float(rate_dec),
            "updatedAt": ctx.get("updatedAt"),
            "source": "pricing_config",
        }
    except Exception:  # noqa: BLE001 - degraded to original currency display
        return {"rate": None, "updatedAt": None, "source": "unavailable"}


def _balance_fields(store: Store, balance_ctx: dict[str, Any] | None) -> dict[str, Any]:
    """Derive converted-CNY fields from cached original balance + rate context."""
    amount_raw = store.balance_amount
    currency = _normalize_currency(store.balance_currency)
    ctx = balance_ctx if isinstance(balance_ctx, dict) else {}
    ctx_rate = _valid_rate(ctx.get("rate"))
    ctx_updated = ctx.get("updatedAt") if ctx_rate is not None else None

    cny_amount: float | None = None
    rate: float | None = None
    rate_updated_at: str | None = None
    source = "unavailable"
    convertible = False

    if amount_raw is not None and currency:
        if currency == "CNY":
            converted = convert_balance_to_cny(amount_raw, currency, None)
            if converted is not None:
                cny_amount = float(converted)
                source = "same_currency"
                rate = 1.0
                convertible = True
        elif currency == "RUB" and ctx_rate is not None:
            converted = convert_balance_to_cny(amount_raw, currency, ctx_rate)
            if converted is not None:
                cny_amount = float(converted)
                source = "pricing_config"
                rate = float(ctx_rate)
                rate_updated_at = ctx_updated
                convertible = True

    return {
        "balanceCurrency": currency,
        "balanceCnyAmount": cny_amount,
        "balanceExchangeRate": rate,
        "balanceRateUpdatedAt": rate_updated_at,
        "balanceRateSource": source,
        "balanceConvertible": convertible,
    }


def store_dict(
    store: Store,
    mask_key: bool = True,
    ck_status: str | None = None,
    credential_status: str | None = None,
    balance_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """行转前端字典：布尔/驼峰转换 + api_key 掩码（与旧响应结构一致）。"""
    if credential_status is None:
        credential_status = store_credential_status(None, store, ck_status=ck_status)[0]
    data = {
        "id": store.id,
        "storeId": store.store_id,
        "alias": store.alias,
        "currency": store.currency,
        "storeGroup": store.store_group,
        "notifyOn": bool(store.notify_on),
        "authType": "API授权" if store.auth_type == "api" else "Cookie授权",
        "authStatus": store.auth_status,
        "ckStatus": ck_status or "已失效",
        "credentialStatus": credential_status,
        "authTime": store.auth_time,
        "todayLimit": store.today_limit,
        "keyExpiresAt": store.key_expires_at,
        "dailyListingRemain": store.daily_listing_remain,
        "totalListingRemain": store.total_listing_remain,
        "warehouseCount": store.warehouse_count,
        "balanceAmount": store.balance_amount,
        "balancePeriod": store.balance_period,
        "metricsFetchedAt": store.metrics_fetched_at,
        "metricsError": store.metrics_error,
        "accountId": store.account_id,
        "clientId": store.client_id,
        "sellerCookies": store.seller_cookies,
        "createdAt": store.created_at.isoformat(sep=" ", timespec="seconds") if store.created_at else None,
        "updatedAt": store.updated_at.isoformat(sep=" ", timespec="seconds") if store.updated_at else None,
        **_balance_fields(store, balance_ctx),
    }
    if mask_key:
        data["hasApiKey"] = bool(store.api_key)
        data["apiKey"] = "******" if store.api_key else ""
    else:
        data["apiKey"] = store.api_key
    return data


def find_by_id(session: Session, store_pk: int) -> Store | None:
    return session.get(Store, store_pk)


def store_id_select():
    """只读子查询：全部店铺主键（供在线商品判定未关联/已删除店铺的孤儿行）。"""
    return select(Store.id)


def find_by_ids(session: Session, store_pks: list[int]) -> list[Store]:
    ids = sorted({int(pk) for pk in store_pks if pk is not None})
    if not ids:
        return []
    return list(session.scalars(select(Store).where(Store.id.in_(ids))).all())


def find_by_store_id(session: Session, store_id: Any) -> Store | None:
    """按 Ozon 店铺 ID 查店。

    store_id 列是 varchar，直接拿 int 去比会让 PG 报
    「character varying = integer 操作符不存在」，所以统一转字符串再查
    （调用方常从 query / JSON 里拿到 int）。
    """
    if store_id in (None, ""):
        return None
    return session.scalar(select(Store).where(Store.store_id == str(store_id).strip()))


def ck_status_by_client_ids(session: Session, client_ids: list[str]) -> dict[str, str]:
    """Return effective CK state for each Client ID, independent from API-key status."""
    ids = {str(item).strip() for item in client_ids if str(item or "").strip()}
    if not ids:
        return {}
    rows = session.scalars(select(OzonSellerShop).where(OzonSellerShop.client_id.in_(ids))).all()
    return {
        row.client_id: "有效" if row.ck_status == "active" else "已失效"
        for row in rows
    }


def ck_status_for_store(session: Session, store: Store) -> str:
    """Look up the CK health flag using Client ID, never the unrelated Ozon store ID."""
    if not store.client_id:
        return "已失效"
    return ck_status_by_client_ids(session, [store.client_id]).get(store.client_id, "已失效")


def resolve_store(session: Session, store_ref: Any) -> Store | None:
    """按"本地主键或 Ozon 店铺 ID"解析店铺。

    老采集页选店弹窗回传的是 Ozon 店铺 ID 字符串（collect.js:4697
    `s.store_id || s.storeId || s.id`），Vue 页面传的是本地主键。两种标识
    都必须支持，否则会把字符串硬转 int 匹配到错误的店铺行。
    """
    if store_ref in (None, ""):
        return None
    ref = str(store_ref).strip()
    if not ref:
        return None
    # Typed local keys are never external references. Numeric strings may be either.
    if type(store_ref) is int:
        return find_by_id(session, store_ref)
    if not isinstance(store_ref, str):
        raise ValueError('店铺标识格式无效')
    external = find_by_store_id(session, ref)
    local = find_by_id(session, int(ref)) if ref.isdecimal() and int(ref) <= 2147483647 else None
    if local and external and local.id != external.id:
        raise ValueError('店铺标识有歧义，请使用本地店铺主键')
    return external or local


def find_all(
    session: Session,
    account_id: int | None = None,
    auth_status: str | None = None,
    store_group: str | None = None,
    keyword: str | None = None,
) -> list[Store]:
    stmt = select(Store).order_by(Store.id.asc())
    if account_id:
        stmt = stmt.where(Store.account_id == account_id)
    if auth_status:
        stmt = stmt.where(Store.auth_status == auth_status)
    if store_group:
        stmt = stmt.where(Store.store_group == store_group)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where((Store.alias.ilike(like)) | (Store.store_id.ilike(like)))
    return list(session.scalars(stmt))


def create_store(session: Session, **kwargs: Any) -> Store:
    store_id = str(kwargs.get("store_id") or "").strip()
    alias = str(kwargs.get("alias") or "").strip()
    if not store_id:
        raise StoreError("店铺ID不能为空")
    if not alias:
        raise StoreError("店铺别名不能为空")
    if find_by_store_id(session, store_id):
        raise StoreError(f"店铺ID {store_id} 已存在")

    api_key = kwargs.get("api_key")
    client_id = kwargs.get("client_id") or None
    auth_status = kwargs.get("auth_status")
    # 绑定即生效：填了 api_key 或 client_id 的 API 店铺直接置 active。
    # 前端/路由默认传 "pending"，这里在凭证齐全时把 pending 升级为 active；
    # 显式传 "active" 不受影响。
    if auth_status in (None, "", "pending") and (api_key or client_id):
        auth_status = "active"
    elif not auth_status:
        auth_status = "pending"
    store = Store(
        store_id=store_id,
        alias=alias,
        currency=kwargs.get("currency") or "RUB",
        store_group=kwargs.get("store_group") or "默认",
        notify_on=1 if kwargs.get("notify_on") else 0,
        auth_type="api" if kwargs.get("auth_type", "api") == "api" else "cookie",
        client_id=client_id,
        api_key=encrypt_secret(api_key) if api_key else None,
        auth_status=auth_status,
        auth_time=kwargs.get("auth_time"),
        account_id=kwargs.get("account_id"),
    )
    session.add(store)
    session.flush()
    cookie_header = str(kwargs.get("cookie_header") or "").strip()
    if cookie_header:
        upsert_seller_shop_cookie(session, store, cookie_header)
    return store


UPDATE_FIELDS = (
    "alias",
    "currency",
    "store_group",
    "notify_on",
    "auth_type",
    "client_id",
    "auth_status",
    "auth_time",
    "today_limit",
    "account_id",
)


def update_store(session: Session, store_pk: int, updates: dict[str, Any]) -> Store:
    store = find_by_id(session, store_pk)
    if not store:
        raise StoreError("店铺不存在")

    api_key = updates.get("api_key")
    if api_key:  # 掩码占位符/空值不改密钥
        store.api_key = encrypt_secret(str(api_key))
        # 绑定即生效：补填/更换 API Key 时自动激活（显式传 authStatus 时不覆盖）。
        if updates.get("auth_status") is None:
            store.auth_status = "active"
            store.auth_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for field in UPDATE_FIELDS:
        if field not in updates:
            continue
        value = updates[field]
        if field == "notify_on":
            store.notify_on = 1 if value else 0
        elif field == "auth_type":
            store.auth_type = "api" if value in ("api", "API授权") else "cookie"
        elif field == "today_limit":
            store.today_limit = int(value or 0)
        elif field == "account_id":
            store.account_id = int(value) if value else None
        else:
            setattr(store, field, value)
    session.flush()
    cookie_header = str(updates.get("cookie_header") or "").strip()
    if cookie_header:
        upsert_seller_shop_cookie(session, store, cookie_header)
    return store


def delete_store(session: Session, store_pk: int) -> None:
    store = find_by_id(session, store_pk)
    if not store:
        raise StoreError("店铺不存在")
    session.delete(store)
    session.flush()


def batch_update_group(session: Session, ids: list[int], group: str) -> None:
    session.execute(update(Store).where(Store.id.in_(ids)).values(store_group=group))


def batch_update_currency(session: Session, ids: list[int], currency: str) -> None:
    session.execute(update(Store).where(Store.id.in_(ids)).values(currency=currency))


def batch_delete(session: Session, ids: list[int]) -> None:
    session.execute(delete(Store).where(Store.id.in_(ids)))


def get_groups(session: Session) -> list[str]:
    rows = session.scalars(
        select(Store.store_group).distinct().order_by(Store.store_group.asc())
    ).all()
    groups = [g for g in rows if g]
    if "默认" not in groups:
        groups.insert(0, "默认")
    return groups


def refresh_auth(session: Session, store_pk: int) -> None:
    store = find_by_id(session, store_pk)
    if not store:
        raise StoreError("店铺不存在")
    store.auth_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    store.auth_status = "active"
    session.flush()


def set_seller_cookies(session: Session, cookies_data: Any) -> dict[str, Any]:
    """扩展回连：保存 seller.ozon.ru Cookie，自动建店/更新（对齐旧 /stores/set_cookies）。"""
    if isinstance(cookies_data, str):
        try:
            cookies = json.loads(cookies_data)
        except json.JSONDecodeError:
            raise StoreError("cookies 格式无效") from None
    else:
        cookies = cookies_data
    if not isinstance(cookies, list) or not cookies:
        raise StoreError("cookies 列表为空")

    company_id = ""
    for c in cookies:
        if isinstance(c, dict) and c.get("name") == "sc_company_id":
            company_id = str(c.get("value", ""))
            break
    if not company_id:
        raise StoreError("未在 Cookie 中找到 sc_company_id，请确认已登录 seller.ozon.ru")

    cookies_str = cookies_data if isinstance(cookies_data, str) else json.dumps(cookies, ensure_ascii=False)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    store = find_by_store_id(session, company_id)
    if store:
        store.seller_cookies = cookies_str
        store.auth_type = "cookie"
        store.auth_status = "active"
        store.auth_time = now
        store_pk = store.id
    else:
        store = Store(
            store_id=company_id,
            alias=f"Ozon-{company_id[:6]}",
            currency="RUB",
            auth_type="cookie",
            auth_status="active",
            auth_time=now,
            seller_cookies=cookies_str,
        )
        session.add(store)
        session.flush()
        store_pk = store.id

    return {"storeId": company_id, "storePk": store_pk, "cookieCount": len(cookies)}


def get_default_currency(session: Session) -> str | None:
    """第一个 active 店铺的币种（旧 _get_store_currency 的权威来源）。"""
    store = session.scalar(
        select(Store)
        .where(Store.auth_status == "active", Store.currency.is_not(None))
        .order_by(Store.id.asc())
        .limit(1)
    )
    return store.currency if store else None


def get_store_credentials(session: Session, store_id: Any = None) -> tuple[str | None, str | None]:
    """Ozon API 凭据：优先指定店铺，否则第一个 active 且配置了密钥的店铺。

    store_id 两种标识都认（本地主键或 Ozon 店铺 ID），与 resolve_store 一致：
    调用方有的传 Ozon ID（老前端），有的传本地主键（发布任务落库的是主键），
    只认一种会让另一种静默取不到凭据。
    """
    if store_id not in (None, ""):
        store = resolve_store(session, store_id)
        # Legacy callers also pass an external number as int. Publishing supplies a Store.
        if store is None and type(store_id) is int:
            store = find_by_store_id(session, store_id)
    else:
        # 绑定即生效：优先 active，无 active 回退到任何配置了 client_id+api_key 的店铺，
        # 不因 auth_status 停留在 pending 而取不到凭证。
        store = session.scalar(
            select(Store)
            .where(
                Store.auth_status == "active",
                Store.client_id.is_not(None),
                Store.api_key.is_not(None),
            )
            .order_by(Store.id.asc())
            .limit(1)
        )
        if not store:
            store = session.scalar(
                select(Store)
                .where(
                    Store.client_id.is_not(None),
                    Store.api_key.is_not(None),
                )
                .order_by(Store.id.asc())
                .limit(1)
            )
    if not store:
        return None, None

    return credentials_for_store(store)


def credentials_for_store(store: Store) -> tuple[str | None, str | None]:
    client_id = store.client_id or store.store_id
    api_key = decrypt_secret(store.api_key)
    if not client_id or not api_key:
        return None, None
    return str(client_id), api_key


def register_credentials_provider() -> None:
    """把 DB 版凭据 provider 注册到 ozon_client（在应用启动时调用）。"""
    from ...core.database import session_scope
    from ...shared import ozon_client

    def provider(store_id: str | None = None) -> tuple[str | None, str | None]:
        with session_scope() as session:
            return get_store_credentials(session, store_id)

    ozon_client.register_credentials_provider(provider)


def count_stores(session: Session) -> int:
    return int(session.scalar(select(func.count()).select_from(Store)) or 0)


def import_stores(session: Session, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """批量导入店铺（对应 BCS“批量导入店铺”）。

    每行字段：name（店铺名称）/ clientId / apiKey / currency（留空按 RUB）/ cookieHeader（可选）。
    Client ID 已存在则用文件信息覆盖（与 BCS 语义一致）；逐行校验，失败不中断其余。
    这里只做本地入库，不逐家调用 Ozon 校验（避免批量时外部依赖拖慢/失败）。
    """
    added = updated = 0
    failed: list[dict[str, Any]] = []
    for index, row in enumerate(rows, start=1):
        name = str(row.get("name") or "").strip()
        client_id = str(row.get("clientId") or "").strip()
        api_key = str(row.get("apiKey") or "").strip()
        currency = str(row.get("currency") or "").strip().upper() or "RUB"
        cookie_header = str(row.get("cookieHeader") or "").strip()
        if not name:
            failed.append({"row": index, "reason": "店铺名称为空"})
            continue
        if not client_id.isdigit():
            failed.append({"row": index, "reason": "Client ID 必须是数字"})
            continue
        if not api_key:
            failed.append({"row": index, "reason": "API Key 为空"})
            continue
        if cookie_header and "__Secure-access-token=" not in cookie_header:
            failed.append({"row": index, "reason": "Cookie 缺少 __Secure-access-token"})
            continue
        if cookie_header:
            import re
            company_match = re.search(r"(?:^|;\s*)sc_company_id=([^;]+)", cookie_header)
            if company_match and company_match.group(1).strip() != client_id:
                failed.append({"row": index, "reason": "Cookie 的 sc_company_id 与 Client ID 不一致"})
                continue
        existing = find_by_store_id(session, client_id)
        try:
            if existing:
                existing.alias = name
                existing.currency = currency
                existing.client_id = client_id
                existing.api_key = encrypt_secret(api_key)
                existing.auth_status = "active"
                store = existing
                updated += 1
            else:
                store = Store(
                    store_id=client_id, alias=name, currency=currency, store_group="默认",
                    auth_type="api", client_id=client_id, api_key=encrypt_secret(api_key),
                    auth_status="active", today_limit=0,
                )
                session.add(store)
                added += 1
            session.flush()
            if cookie_header:
                upsert_seller_shop_cookie(session, store, cookie_header)
        except Exception as exc:  # noqa: BLE001
            failed.append({"row": index, "reason": str(exc)[:150]})
    return {"added": added, "updated": updated, "failed": failed}


def upsert_seller_shop_cookie(session: Session, store: Store, cookie_header: str) -> OzonSellerShop:
    """按官方店铺 Client ID 将 CK 写入对应保活池记录，避免建立重复的身份映射。"""
    client_id = str(store.client_id or store.store_id or "").strip()
    if not client_id:
        raise StoreError("保存卖家 Cookie 前需要填写 Client-Id")
    cookie = cookie_header.strip()
    if "__Secure-access-token=" not in cookie:
        raise StoreError("Cookie 缺少 __Secure-access-token，未写入 CK 保活池")

    import re
    company_match = re.search(r"(?:^|;\s*)sc_company_id=([^;]+)", cookie)
    if company_match and company_match.group(1).strip() != client_id:
        raise StoreError(f"Cookie 的 sc_company_id ({company_match.group(1).strip()}) 与 Client-Id ({client_id}) 不一致")

    shop = session.scalar(select(OzonSellerShop).where(OzonSellerShop.client_id == client_id))
    now = datetime.now()
    if shop is None:
        shop = OzonSellerShop(
            shop_name=store.alias or f"Shop-{client_id}",
            client_id=client_id,
            api_key=store.api_key or "",
            profile_dir=get_default_profile_dir(client_id),
        )
        session.add(shop)
    shop.shop_name = store.alias or shop.shop_name
    shop.cookie_header = cookie
    shop.ck_status = "active"
    shop.consecutive_fails = 0
    shop.last_keepalive_at = now
    shop.next_renew_at = now + timedelta(minutes=75)
    shop.last_error_msg = None
    session.flush()
    return shop


def _remain(section: Any) -> int | None:
    """额度剩余 = max(0, limit - usage)；只有 limit 时按 limit 算。"""
    if not isinstance(section, dict):
        return None
    limit = section.get("limit")
    usage = section.get("usage")
    if isinstance(limit, (int, float)) and isinstance(usage, (int, float)):
        return max(0, int(limit) - int(usage))
    if isinstance(limit, (int, float)):
        return int(limit)
    return None


def _half_month_period(today):
    """Ozon 现金流按半月账期：1~15 日、16 日~月末。"""
    from datetime import date as _date, timedelta
    first = today.replace(day=1)
    mid = first + timedelta(days=14)
    if today.day > 15:
        nxt = (first + timedelta(days=32)).replace(day=1)
        return mid, nxt - timedelta(days=1)
    return first, mid


def _parse_expires_at(body: dict[str, Any]) -> str | None:
    value = body.get("expires_at") if isinstance(body, dict) else None
    if not isinstance(value, str) or not value:
        return None
    try:
        from datetime import datetime as _dt
        return _dt.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return value[:10] or None


def fetch_store_metrics(
    session: Session,
    store_pk: int,
    balance_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """用店铺自己的 api_key 直连 Ozon 官方接口，取密钥过期/上品额度/仓库数/余额。

    与 BCS 店铺管理的指标口径一致，但不依赖 BCS 云端。各项独立容错，
    任一项失败不影响其余；结果缓存到店铺行，页面直接读缓存。
    """
    from datetime import datetime as _dt, date as _date
    from ...shared import ozon_client

    store = session.get(Store, store_pk)
    if store is None:
        raise StoreError("店铺不存在")
    client_id = store.client_id or store.store_id
    api_key = decrypt_secret(store.api_key) if store.api_key else None
    if not client_id or not api_key:
        raise StoreError("店铺缺少有效的 API 凭证，无法获取指标")

    errors: dict[str, str] = {}

    try:
        store.key_expires_at = _parse_expires_at(ozon_client.get_key_expiry(client_id=client_id, api_key=api_key))
    except Exception as exc:  # noqa: BLE001
        errors["key_expires_at"] = str(exc)[:200]

    try:
        body = ozon_client.get_product_limit(client_id=client_id, api_key=api_key)
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        store.daily_listing_remain = _remain(data.get("daily_create"))
        store.total_listing_remain = _remain(data.get("total"))
    except Exception as exc:  # noqa: BLE001
        errors["listing_quota"] = str(exc)[:200]

    try:
        count = 0
        cursor = ""
        for _ in range(50):
            body = ozon_client.list_warehouses(client_id=client_id, api_key=api_key, cursor=cursor)
            warehouses = body.get("warehouses")
            if isinstance(warehouses, list):
                count += sum(1 for item in warehouses if isinstance(item, dict)
                             and str(item.get("status") or "").strip().lower() == "created")
            cursor = str(body.get("cursor") or "")
            if not body.get("has_next") or not cursor:
                break
        store.warehouse_count = count
    except Exception as exc:  # noqa: BLE001
        errors["warehouse_count"] = str(exc)[:200]

    try:
        period_from, period_to = _half_month_period(_date.today())
        body = ozon_client.list_cash_flow(f"{period_from.isoformat()}T00:00:00.000Z",
                                          f"{period_to.isoformat()}T23:59:59.000Z",
                                          client_id=client_id, api_key=api_key)
        parsed = parse_finance_balance_response(body)
        if not parsed["ok"]:
            # 失败不清空旧余额/旧币种/旧账期，交由 metricsError 明示。
            errors["balance"] = str(parsed["error"])[:200]
        else:
            store.balance_amount = float(parsed["amount"])
            store.balance_currency = parsed["currency"]
            store.balance_period = f"{period_from.isoformat()}~{period_to.isoformat()}"
            if parsed["warning"]:
                errors["balance"] = str(parsed["warning"])[:200]
    except Exception as exc:  # noqa: BLE001
        errors["balance"] = str(exc)[:200]

    store.metrics_fetched_at = _dt.now().isoformat(sep=" ", timespec="seconds")
    store.metrics_error = "; ".join(f"{key}: {value}" for key, value in errors.items()) or None
    session.flush()
    if balance_ctx is None:
        balance_ctx = get_balance_rate_context(session)
    cred_status = store_credential_status(session, store)[0]
    return store_dict(store, credential_status=cred_status, balance_ctx=balance_ctx)


# ============================================================================
# Ozon 卖家 CK 保活池 (OzonSellerShop) 服务方法
# ============================================================================


def seller_shop_dict(shop: OzonSellerShop, mask_key: bool = True) -> dict[str, Any]:
    has_ck = bool(shop.cookie_header and "__Secure-access-token" in shop.cookie_header)
    cookie_preview = ""
    if shop.cookie_header:
        cookie_preview = shop.cookie_header[:45] + ("..." if len(shop.cookie_header) > 45 else "")
    return {
        "id": shop.id,
        "shopName": shop.shop_name,
        "clientId": shop.client_id,
        "hasApiKey": bool(shop.api_key),
        "apiKey": "******" if (mask_key and shop.api_key) else shop.api_key,
        "warehouseId": shop.warehouse_id,
        "hasCookie": has_ck,
        "cookiePreview": cookie_preview,
        "profileDir": shop.profile_dir,
        "proxyUrl": shop.proxy_url,
        "loginEmail": shop.login_email,
        "ckStatus": shop.ck_status,
        "consecutiveFails": shop.consecutive_fails,
        "lastKeepaliveAt": shop.last_keepalive_at.isoformat(sep=" ", timespec="seconds") if shop.last_keepalive_at else None,
        "nextRenewAt": shop.next_renew_at.isoformat(sep=" ", timespec="seconds") if shop.next_renew_at else None,
        "lastErrorMsg": shop.last_error_msg,
        "createdAt": shop.created_at.isoformat(sep=" ", timespec="seconds") if shop.created_at else None,
        "updatedAt": shop.updated_at.isoformat(sep=" ", timespec="seconds") if shop.updated_at else None,
    }


def list_seller_shops(
    session: Session,
    ck_status: str | None = None,
    keyword: str | None = None,
) -> list[OzonSellerShop]:
    stmt = select(OzonSellerShop).order_by(OzonSellerShop.id.asc())
    if ck_status:
        stmt = stmt.where(OzonSellerShop.ck_status == ck_status)
    if keyword:
        like = f"%{keyword.strip()}%"
        stmt = stmt.where(
            (OzonSellerShop.shop_name.ilike(like)) | (OzonSellerShop.client_id.ilike(like))
        )
    return list(session.scalars(stmt).all())


def create_seller_shop(
    session: Session,
    *,
    shop_name: str,
    client_id: str,
    api_key: str = "",
    warehouse_id: str | None = None,
    proxy_url: str | None = None,
    profile_dir: str | None = None,
    cookie_header: str | None = None,
    login_email: str | None = None,
) -> OzonSellerShop:
    cid = str(client_id).strip()
    if not cid:
        raise StoreError("店铺 Client ID (Company ID) 不能为空")
    existing = session.scalar(select(OzonSellerShop).where(OzonSellerShop.client_id == cid))
    if existing:
        raise StoreError(f"Client ID {cid} 已在保活池中存在（对应店铺：{existing.shop_name}）")

    from datetime import timedelta
    p_dir = profile_dir or get_default_profile_dir(cid)
    # 与 update_seller_shop 使用同一判定，避免「新建宽松、更新严格」的不一致。
    has_valid_ck, ck_reason = assess_pasted_ck(cookie_header or "", cid)
    shop = OzonSellerShop(
        shop_name=shop_name.strip() or f"Shop-{cid}",
        client_id=cid,
        api_key=api_key.strip(),
        warehouse_id=warehouse_id.strip() if warehouse_id else None,
        proxy_url=proxy_url.strip() if proxy_url else None,
        profile_dir=p_dir,
        cookie_header=cookie_header.strip() if cookie_header else None,
        login_email=login_email.strip() if login_email else None,
        ck_status="active" if has_valid_ck else "renewing",
        last_keepalive_at=datetime.now() if has_valid_ck else None,
        next_renew_at=datetime.now() + timedelta(minutes=75) if has_valid_ck else None,
        last_error_msg=None if has_valid_ck else (ck_reason or "尚未导入有效 CK"),
    )
    session.add(shop)
    session.flush()
    return shop


def update_seller_shop(
    session: Session,
    shop_id: int,
    updates: dict[str, Any],
) -> OzonSellerShop:
    from datetime import timedelta
    shop = session.get(OzonSellerShop, shop_id)
    if not shop:
        raise StoreError("保活店铺不存在")

    if "shopName" in updates and updates["shopName"]:
        shop.shop_name = str(updates["shopName"]).strip()
    if "apiKey" in updates and updates["apiKey"] != "******":
        shop.api_key = str(updates["apiKey"]).strip()
    if "warehouseId" in updates:
        shop.warehouse_id = str(updates["warehouseId"]).strip() if updates["warehouseId"] else None
    if "proxyUrl" in updates:
        shop.proxy_url = str(updates["proxyUrl"]).strip() if updates["proxyUrl"] else None
    if "profileDir" in updates and updates["profileDir"]:
        shop.profile_dir = str(updates["profileDir"]).strip()
    if "loginEmail" in updates:
        shop.login_email = str(updates["loginEmail"]).strip() if updates["loginEmail"] else None
    if "ckStatus" in updates and updates["ckStatus"]:
        shop.ck_status = str(updates["ckStatus"]).strip()
    if "cookieHeader" in updates:
        ck = str(updates["cookieHeader"]).strip()
        shop.cookie_header = ck or None
        if ck:
            ok, why = assess_pasted_ck(ck, shop.client_id)
            if ok:
                shop.ck_status = "active"
                shop.consecutive_fails = 0
                shop.last_keepalive_at = datetime.now()
                shop.next_renew_at = datetime.now() + timedelta(minutes=75)
                shop.last_error_msg = None
            else:
                # 粘进来的串连基本结构都不满足，不能标记为健康。
                # 旧实现只判断「是否包含 __Secure-access-token 子串」，
                # 于是 "__Secure-access-token=garbage" 甚至
                # "hello __Secure-access-token world" 都会被判为有效，
                # 把店铺置为 active 并清零失败次数，同时前端提示「已恢复健康」。
                # 这会直接污染健康池 —— 租借接口正是以 active 为筛选条件的。
                shop.ck_status = "renewing"
                shop.last_error_msg = why

    session.flush()
    return shop


def delete_seller_shop(session: Session, shop_id: int) -> bool:
    shop = session.get(OzonSellerShop, shop_id)
    if not shop:
        return False
    session.delete(shop)
    session.flush()
    return True


def get_seller_shop_stats(session: Session) -> dict[str, Any]:
    shops = session.scalars(select(OzonSellerShop)).all()
    total = len(shops)
    active = sum(1 for s in shops if s.ck_status == "active")
    renewing = sum(1 for s in shops if s.ck_status == "renewing")
    expired = sum(1 for s in shops if s.ck_status == "expired")
    upcoming = [s.next_renew_at for s in shops if s.next_renew_at and s.ck_status == "active"]
    next_renew = min(upcoming).isoformat(sep=" ", timespec="seconds") if upcoming else None
    return {
        "total": total,
        "active": active,
        "renewing": renewing,
        "expired": expired,
        "nextRenewAt": next_renew,
    }
