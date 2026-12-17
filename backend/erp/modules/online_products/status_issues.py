"""Ozon 在线商品状态与问题解析（纯函数，无 IO）。

数据源：`/v3/product/info/list` 响应 item 的 `statuses{}`、`errors[]`、
`availabilities[]`、`visibility_details{}`、`is_archived/is_autoarchived` 等；
同时兼容旧数据里的顶层 `status` / `visibility` 字段。

设计原则：
- 主状态（status）与问题（issues/issueLevel）分离：WARNING 不阻断销售；
- 中文标题/建议来自字段级字典，code/hint_code 精确映射表只收录已确认码；
- 未命中精确码时 `localized=false`，不编造具体原因，始终保留 Ozon 原文；
- 原文展示截断 500 字，同时在 `originalRaw` 保留完整原文供诊断。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

STATUS_LABELS: dict[str, str] = {
    "onsale": "在售中",
    "ready": "准备销售",
    "reviewing": "审核中",
    "error": "错误",
    "rejected": "审核不通过",
    "offline": "已下架",
    "archived": "已归档",
    "not_updated": "未更新",
    "needs_fix": "待修改",
}

ISSUE_LEVEL_LABELS: dict[str, str] = {
    "error": "错误",
    "warning": "待修改",
    "info": "提示",
}

ISSUE_LEVEL_ORDER = {"error": 0, "warning": 1, "info": 2}

AVAILABILITY_LABELS: dict[str, str] = {
    "AVAILABLE": "可售",
    "HIDDEN": "隐藏",
    "UNAVAILABLE": "不可售（SKU 已移除）",
}

# 字段级中文字段名与通用可执行建议。只描述“针对该字段应核对什么”，
# 不声称具体错误原因（原因由 Ozon 原文承载）。
_FIELD_GUIDES: dict[str, dict[str, str]] = {
    "images": {
        "titleZh": "图片",
        "suggestionZh": "核对主图/轮播图是否清晰、与商品一致且符合 Ozon 图片规范；修改后重新提交并同步状态",
    },
    "video": {
        "titleZh": "视频",
        "suggestionZh": "核对视频/视频封面链接是否有效且与商品一致；修改后重新提交并同步状态",
    },
    "rich_content": {
        "titleZh": "富文本描述",
        "suggestionZh": "核对富文本描述内容与结构是否符合 Ozon 规范；修改后重新提交并同步状态",
    },
    "name": {
        "titleZh": "商品标题",
        "suggestionZh": "核对商品标题是否完整、准确并符合类目命名规范；修改后重新提交并同步状态",
    },
    "description": {
        "titleZh": "商品描述",
        "suggestionZh": "核对商品描述是否完整、与实物一致并符合 Ozon 规范；修改后重新提交并同步状态",
    },
    "price": {
        "titleZh": "价格",
        "suggestionZh": "核对价格设置是否有效并符合 Ozon 规则；修改后重新提交并同步状态",
    },
    "barcode": {
        "titleZh": "条码",
        "suggestionZh": "核对商品条码/条形码是否符合 Ozon 要求；修改后重新提交并同步状态",
    },
    "attributes": {
        "titleZh": "商品属性",
        "suggestionZh": "核对商品属性填写是否完整、符合类目要求；修改后重新提交并同步状态",
    },
    "weight": {
        "titleZh": "重量与尺寸",
        "suggestionZh": "核对商品重量与尺寸是否真实、完整并符合 Ozon 物流要求；修改后重新提交并同步状态",
    },
    "certificate": {
        "titleZh": "合规/资质",
        "suggestionZh": "核对合规证书/资质信息是否有效且完整；修改后重新提交并同步状态",
    },
    "stock": {
        "titleZh": "库存",
        "suggestionZh": "核对仓库与库存设置是否有效；修改后重新提交并同步状态",
    },
    "offer_id": {
        "titleZh": "商品标识",
        "suggestionZh": "核对 offer_id/SKU 等商品标识是否唯一且符合规则；修改后重新提交并同步状态",
    },
    "model": {
        "titleZh": "型号",
        "suggestionZh": "核对商品型号信息是否准确完整；修改后重新提交并同步状态",
    },
    "card": {
        "titleZh": "商品卡片",
        "suggestionZh": "请核对 Ozon 返回的原文说明，并在 Ozon 卖家后台该商品卡片中修改后重新同步状态",
    },
}

# 归一化字段别名 → 字典键
_FIELD_ALIASES: dict[str, str] = {
    "image": "images",
    "images": "images",
    "primary_image": "images",
    "color_image": "images",
    "primary_image_url": "images",
    "video": "video",
    "rich_content": "rich_content",
    "richcontent": "rich_content",
    "11254": "rich_content",
    "name": "name",
    "title": "name",
    "description": "description",
    "annotation": "description",
    "price": "price",
    "old_price": "price",
    "min_price": "price",
    "barcode": "barcode",
    "attributes": "attributes",
    "attribute": "attributes",
    "weight": "weight",
    "dimensions": "weight",
    "volume_weight": "weight",
    "certificate": "certificate",
    "hs_code": "certificate",
    "country_of_origin": "certificate",
    "stock": "stock",
    "warehouse": "stock",
    "offer_id": "offer_id",
    "sku": "offer_id",
    "model": "model",
}

# code / hint_code 精确映射表：只收录真实联调确认过的码；未命中走字段级 + 原文。
ISSUE_CODE_LABELS: dict[str, dict[str, str]] = {}

LEVEL_TO_ISSUE = {"error": "error", "warning": "warning", "info": "info"}

_ERROR_VALUES = {
    "FAILED",
    "FAIL",
    "REJECTED",
    "REJECT",
    "DECLINED",
    "DECLINE",
    "STATE_FAILED",
    "MODERATION_BLOCK",
    "MODERATION_BLOCKED",
    "BLOCKED",
}
_OFFLINE_VALUES = {
    "DISABLED",
    "INVISIBLE",
    "REMOVED_FROM_SALE",
    "EMPTY_STOCK",
    "QUARANTINE",
    "BANNED",
    "OFFLINE",
    "NOT_FOR_SALE",
    "OUT_OF_STOCK",
    "SUSPENDED",
    "HIDDEN",
}
_ONSALE_VALUES = {
    "ACTIVE",
    "VISIBLE",
    "IN_SALE",
    "ON_SALE",
    "SELLING",
    "DELIVERING",
    "AVAILABLE",
    # 2026-12-17 真实店铺 /v3/product/info/list 样本观测到 status=price_sent，
    # 同时 moderate_status=approved / validation_status=success / availability=AVAILABLE。
    "PRICE_SENT",
}


def truncate_text(value: Any, limit: int = 500) -> str:
    if value is None:
        return ""
    text = str(value)
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def normalize_level(raw: Any) -> str:
    """兼容 ``ERROR`` / ``ERROR_LEVEL_ERROR`` / ``INTERNAL`` 等写法。"""
    value = str(raw or "").strip().upper()
    if value in {"ERROR_LEVEL_ERROR", "ERROR", "ERROR_LEVEL_INTERNAL", "INTERNAL", "FATAL"}:
        return "error"
    if value in {"ERROR_LEVEL_WARNING", "WARNING", "WARN"}:
        return "warning"
    return "info"


def _field_guide(field_name: str, attribute_id: Any, attribute_name: str) -> tuple[str, str]:
    raw_field = str(field_name or "").strip().lower()
    # 带路径/后缀的字段（如 images.0、attributes[1]）取首段匹配
    base = raw_field.split(".")[0].split("[")[0].strip()
    key = _FIELD_ALIASES.get(base) or _FIELD_ALIASES.get(raw_field)
    if not key and not raw_field and attribute_id not in (None, "") and str(attribute_id) == "11254":
        key = "rich_content"
    if key:
        guide = _FIELD_GUIDES[key]
        if key == "attributes" and attribute_id not in (None, ""):
            label = attribute_name or f"#{attribute_id}"
            title = f"商品属性（{label}）"
        else:
            title = guide["titleZh"]
        return title, guide["suggestionZh"]
    if attribute_id not in (None, ""):
        label = attribute_name or f"#{attribute_id}"
        guide = _FIELD_GUIDES["attributes"]
        return f"商品属性（{label}）", guide["suggestionZh"]
    guide = _FIELD_GUIDES["card"]
    return guide["titleZh"], guide["suggestionZh"]


def _code_mapping(code: str, hint_code: str) -> dict[str, str] | None:
    for candidate in (hint_code, code):
        if candidate and candidate in ISSUE_CODE_LABELS:
            return ISSUE_CODE_LABELS[candidate]
    return None


def normalize_error(
    err: dict[str, Any] | None,
    *,
    default_level: str = "info",
) -> dict[str, Any]:
    """把 Ozon 单条 error 归一为前端可渲染问题；不编造原因。"""
    raw: dict[str, Any] = dict(err) if isinstance(err, dict) else {}
    texts = raw.get("texts") if isinstance(raw.get("texts"), dict) else {}
    level = normalize_level(raw.get("level")) if raw.get("level") not in (None, "") else normalize_level(default_level)

    code = str(raw.get("code") or texts.get("code") or "")
    hint_code = str(texts.get("hint_code") or raw.get("hint_code") or "")
    field_name = str(raw.get("field") or "")
    attribute_id = raw.get("attribute_id")
    if attribute_id in ("", None):
        attribute_id = None
    else:
        try:
            attribute_id = int(attribute_id)
        except (TypeError, ValueError):
            attribute_id = None
    attribute_name = str(texts.get("attribute_name") or raw.get("attribute_name") or "")
    state = str(raw.get("state") or "")

    title_zh, field_suggestion = _field_guide(field_name, attribute_id, attribute_name)
    mapping = _code_mapping(code, hint_code)
    if mapping:
        title_zh = mapping.get("titleZh") or title_zh
        description_zh: str | None = mapping.get("descriptionZh") or mapping.get("reasonZh") or None
        suggestion_zh = mapping.get("suggestionZh") or field_suggestion
        localized = bool(mapping)
    else:
        description_zh = None
        suggestion_zh = field_suggestion
        localized = False

    params: list[dict[str, Any]] = []
    raw_params = texts.get("params") or raw.get("params") or []
    if isinstance(raw_params, list):
        for item in raw_params:
            if isinstance(item, dict):
                params.append({"name": item.get("name", ""), "value": item.get("value", "")})
            else:
                params.append({"name": "", "value": item})

    original = {
        "message": truncate_text(texts.get("message") or raw.get("message") or ""),
        "description": truncate_text(texts.get("description") or raw.get("description") or ""),
        "shortDescription": truncate_text(texts.get("short_description") or raw.get("short_description") or ""),
        "attributeName": truncate_text(texts.get("attribute_name") or raw.get("attribute_name") or ""),
        "params": params,
    }
    original_raw_texts = dict(texts) if texts else {}
    if not original_raw_texts and any(raw.get(k) for k in ("message", "description", "short_description")):
        original_raw_texts = {
            k: raw.get(k)
            for k in ("message", "description", "short_description", "attribute_name", "params")
            if raw.get(k) not in (None, "")
        }
    original_raw = {
        "code": raw.get("code", ""),
        "hint_code": hint_code,
        "field": field_name,
        "attribute_id": attribute_id,
        "level": raw.get("level", ""),
        "state": state,
        "texts": original_raw_texts,
    }

    return {
        "level": level,
        "levelLabel": ISSUE_LEVEL_LABELS.get(level, "提示"),
        "code": code,
        "hintCode": hint_code,
        "field": field_name,
        "attributeId": attribute_id,
        "attributeName": attribute_name,
        "state": state,
        "titleZh": title_zh,
        "descriptionZh": description_zh,
        "suggestionZh": suggestion_zh,
        "localized": localized,
        "original": original,
        "originalRaw": original_raw,
    }


# 兼容语义命名：localize_issue 与 normalize_error 同义（返回已本地化问题）。
def localize_issue(err: dict[str, Any] | None, **kwargs: Any) -> dict[str, Any]:
    return normalize_error(err, **kwargs)


def _availability_label(value: str) -> str:
    normalized = str(value or "").strip().upper()
    if normalized in AVAILABILITY_LABELS:
        return AVAILABILITY_LABELS[normalized]
    return normalized or "未知"


def _extract_reason_text(reason: Any) -> tuple[Any, str]:
    if not isinstance(reason, dict):
        return None, truncate_text(reason)
    reason_id = reason.get("id")
    human = reason.get("human_text")
    if isinstance(human, dict):
        text = human.get("text") or human.get("human_text") or ""
    else:
        text = human or reason.get("text") or ""
    return reason_id, truncate_text(text)


def normalize_availability(item: dict[str, Any] | None) -> dict[str, Any]:
    """归一 availabilities / visibility_details / stocks.has_stock。"""
    raw_item = item if isinstance(item, dict) else {}
    raw_availabilities = raw_item.get("availabilities") or []
    availabilities: list[dict[str, Any]] = []
    if isinstance(raw_availabilities, list):
        for entry in raw_availabilities:
            if not isinstance(entry, dict):
                continue
            value = str(entry.get("availability") or "").strip().upper()
            reasons: list[dict[str, Any]] = []
            for reason in entry.get("reasons") or []:
                reason_id, text = _extract_reason_text(reason)
                reasons.append({"id": reason_id, "text": text})
            availabilities.append(
                {
                    "sku": entry.get("sku"),
                    "source": str(entry.get("source") or ""),
                    "availability": value,
                    "availabilityLabel": _availability_label(value),
                    "reasons": reasons,
                }
            )

    vis_details = raw_item.get("visibility_details") if isinstance(raw_item.get("visibility_details"), dict) else {}
    has_price = vis_details.get("has_price") if "has_price" in vis_details else None
    has_stock_vis = vis_details.get("has_stock") if "has_stock" in vis_details else None
    stocks = raw_item.get("stocks") if isinstance(raw_item.get("stocks"), dict) else {}
    has_stock_stocks = stocks.get("has_stock") if "has_stock" in stocks else None

    def _as_bool(value: Any) -> bool | None:
        return value if isinstance(value, bool) else None

    has_price = _as_bool(has_price)
    has_stock_vis = _as_bool(has_stock_vis)
    has_stock = has_stock_vis if has_stock_vis is not None else _as_bool(has_stock_stocks)

    hints: list[str] = []
    if has_price is False:
        hints.append("缺少有效价格")
    if has_stock is False:
        hints.append("无可用库存")

    return {
        "availabilities": availabilities,
        "visibility": {"hasPrice": has_price, "hasStock": has_stock},
        "hasStock": has_stock,
        "hints": hints,
    }


def _norm_status_value(value: Any) -> str:
    text = str(value or "").strip().upper()
    for prefix in ("VALIDATION_STATE_", "STATUS_"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text


def _legacy_raw_status(snapshot: dict[str, Any]) -> str:
    raw = snapshot.get("rawStatus")
    if isinstance(raw, dict):
        raw = raw.get("state") or raw.get("status") or raw.get("name") or ""
    return str(raw or "").strip()


def derive_status(snapshot: dict[str, Any] | None, issues: list[dict[str, Any]] | None = None) -> str:
    """按确定性优先级推导主状态。

    优先级：archived > error > reviewing > offline > onsale > not_updated。
    """
    snap = snapshot if isinstance(snapshot, dict) else {}
    has_any_data = bool(snap) or bool(issues)
    if not has_any_data:
        return "not_updated"
    statuses = snap.get("statuses") if isinstance(snap.get("statuses"), dict) else {}
    issue_list = issues if issues is not None else (snap.get("issues") or [])
    if not isinstance(issue_list, list):
        issue_list = []

    # 1) 归档优先
    if snap.get("isArchived") or snap.get("isAutoArchived") or snap.get("archived"):
        return "archived"

    raw_status = _legacy_raw_status(snap)
    raw_norm = _norm_status_value(raw_status)

    # 2) 错误：阻断级 errors / 失败状态 / 校验失败 / 卡片未创建
    if any(isinstance(i, dict) and i.get("level") == "error" for i in issue_list):
        return "error"
    if statuses.get("is_created") is False:
        return "error"
    status_values = [
        _norm_status_value(statuses.get("status")),
        _norm_status_value(statuses.get("status_failed")),
        _norm_status_value(statuses.get("validation_status")),
        _norm_status_value(statuses.get("moderate_status")),
    ]
    if raw_norm:
        status_values.append(raw_norm)
    for value in status_values:
        if not value or value in {"NONE", "NULL", "UNKNOWN", "OK", "APPROVED", "VALID", "VALIDATED", "SUCCESS"}:
            continue
        if (
            value in _ERROR_VALUES
            or value.startswith("FAIL")
            or value.startswith("REJECT")
            or value.startswith("DECLIN")
            or "MODERATION_BLOCK" in value
        ):
            return "error"

    # 3) 审核中
    review_sources = [
        _norm_status_value(statuses.get("status")),
        _norm_status_value(statuses.get("moderate_status")),
        _norm_status_value(statuses.get("validation_status")),
    ]
    if raw_norm:
        review_sources.append(raw_norm)
    for value in review_sources:
        if not value:
            continue
        if value in {"PENDING", "PROCESSING", "VALIDATION", "VALIDATING", "MODERATION", "ON_MODERATION", "CHECKING", "NOT_MODERATED", "IN_PROGRESS", "CREATING", "IMPORTING", "IN_REVIEW"}:
            return "reviewing"
        if any(token in value for token in ("PENDING", "PROCESSING", "CHECKING", "NOT_MODERATED", "MODERATION")) and "APPROVED" not in value:
            return "reviewing"

    # 4) 已下架：状态、可用性、可见性布尔
    if _norm_status_value(statuses.get("status")) in _OFFLINE_VALUES or raw_norm in _OFFLINE_VALUES:
        return "offline"
    availabilities = snap.get("availabilities") or []
    if isinstance(availabilities, list) and availabilities:
        values = {str(a.get("availability") or "").strip().upper() for a in availabilities if isinstance(a, dict)}
        if "AVAILABLE" not in values and bool(values & {"HIDDEN", "UNAVAILABLE"}):
            return "offline"
    visibility = snap.get("visibilityDetails") if isinstance(snap.get("visibilityDetails"), dict) else {}
    if visibility.get("hasPrice") is False or visibility.get("hasStock") is False:
        return "offline"
    if snap.get("hasStock") is False:
        return "offline"

    # 5) 在售中
    if isinstance(availabilities, list) and availabilities:
        values = {str(a.get("availability") or "").strip().upper() for a in availabilities if isinstance(a, dict)}
        if "AVAILABLE" in values:
            return "onsale"
    status_norm = _norm_status_value(statuses.get("status"))
    if status_norm in _ONSALE_VALUES or raw_norm in _ONSALE_VALUES:
        return "onsale"
    moderate = _norm_status_value(statuses.get("moderate_status"))
    if snap.get("legacyVisible") and not status_norm and not raw_norm:
        return "onsale"
    if visibility.get("hasPrice") is True and visibility.get("hasStock") is True and not statuses:
        return "onsale"
    if moderate in _ONSALE_VALUES:
        return "onsale"

    # 6) 无法识别 → 未更新（不硬猜在售）
    return "not_updated"


def _issue_level(issues: list[dict[str, Any]]) -> str:
    if not issues:
        return "none"
    levels = {str(i.get("level") or "info") for i in issues if isinstance(i, dict)}
    if "error" in levels:
        return "error"
    if "warning" in levels:
        return "warning"
    if "info" in levels:
        return "info"
    return "none"


def build_status_detail(
    snapshot: dict[str, Any] | None,
    *,
    checked_at: str | None = None,
    stale: bool = False,
    stale_reason: str = "",
    sync_error: str = "",
    issues: list[dict[str, Any]] | None = None,
    raw_status: str = "",
    status: str = "",
) -> dict[str, Any]:
    snap = snapshot if isinstance(snapshot, dict) else {}
    statuses = snap.get("statuses") if isinstance(snap.get("statuses"), dict) else {}
    availability_info = {
        "availabilities": snap.get("availabilities") or [],
        "visibility": snap.get("visibilityDetails") or {"hasPrice": None, "hasStock": None},
        "hasStock": snap.get("hasStock"),
        "hints": snap.get("availabilityHints") or [],
    }
    if not availability_info["hints"]:
        hints: list[str] = []
        vis = availability_info["visibility"] if isinstance(availability_info["visibility"], dict) else {}
        if vis.get("hasPrice") is False:
            hints.append("缺少有效价格")
        if vis.get("hasStock") is False:
            hints.append("无可用库存")
        availability_info["hints"] = hints

    return {
        "rawStatus": str(statuses.get("status") or snap.get("rawStatus") or raw_status or status or ""),
        "statusName": str(statuses.get("status_name") or ""),
        "statusDescription": str(statuses.get("status_description") or ""),
        "statusTooltip": str(statuses.get("status_tooltip") or ""),
        "statusFailed": str(statuses.get("status_failed") or ""),
        "moderateStatus": str(statuses.get("moderate_status") or ""),
        "validationStatus": str(statuses.get("validation_status") or ""),
        "statusUpdatedAt": str(statuses.get("status_updated_at") or ""),
        "isCreated": statuses.get("is_created") if "is_created" in statuses else None,
        "archived": bool(snap.get("isArchived") or snap.get("archived")),
        "autoArchived": bool(snap.get("isAutoArchived")),
        "visibility": {
            "hasPrice": (availability_info["visibility"] or {}).get("hasPrice"),
            "hasStock": (availability_info["visibility"] or {}).get("hasStock"),
        },
        "availabilities": availability_info["availabilities"],
        "availabilityHints": availability_info["hints"],
        "checkedAt": checked_at,
        "stale": bool(stale),
        "staleReason": stale_reason or "",
        "syncError": sync_error or "",
        "statusesRaw": statuses or None,
    }


def build_status_payload(ozon_info: dict[str, Any] | None, checked_at: str | None = None) -> dict[str, Any]:
    """把一次成功的 info/list item 解析为可落库/下发的状态问题载荷。"""
    info = ozon_info if isinstance(ozon_info, dict) else {}
    raw_statuses = info.get("statuses") if isinstance(info.get("statuses"), dict) else {}
    legacy_status = info.get("status") or info.get("visibility") or ""
    if isinstance(legacy_status, dict):
        legacy_status = legacy_status.get("state") or legacy_status.get("status") or legacy_status.get("name") or ""

    raw_errors = info.get("errors") or []
    issues: list[dict[str, Any]] = []
    if isinstance(raw_errors, list):
        for err in raw_errors:
            if isinstance(err, dict):
                issues.append(normalize_error(err))
    issues.sort(key=lambda i: ISSUE_LEVEL_ORDER.get(str(i.get("level") or "info"), 9))

    availability = normalize_availability(info)
    archived = bool(info.get("is_archived") or info.get("archived"))
    auto_archived = bool(info.get("is_autoarchived"))
    legacy_visible = bool(info.get("is_fbo_visible") or info.get("is_fbs_visible"))

    snapshot: dict[str, Any] = {
        "statuses": raw_statuses,
        "availabilities": availability["availabilities"],
        "visibilityDetails": availability["visibility"],
        "availabilityHints": availability["hints"],
        "hasStock": availability["hasStock"],
        "isArchived": archived,
        "isAutoArchived": auto_archived,
        "legacyVisible": legacy_visible,
        "source": "v3_statuses" if raw_statuses else ("legacy" if legacy_status or legacy_visible or archived else "empty"),
        "rawStatus": str(legacy_status or ""),
    }

    status = derive_status({**snapshot, "issues": issues})
    issue_level = _issue_level(issues)

    primary_raw = str(raw_statuses.get("status") or raw_statuses.get("status_name") or legacy_status or status or "")
    if status == "not_updated" and not primary_raw:
        primary_raw = ""
    raw_for_status = primary_raw[:32]

    detail = build_status_detail(
        snapshot,
        checked_at=checked_at,
        stale=False,
        stale_reason="",
        sync_error="",
        issues=issues,
        raw_status=primary_raw,
        status=status,
    )

    return {
        "status": status,
        "statusLabel": STATUS_LABELS.get(status, status),
        "ozonStatus": raw_for_status,
        "statusCheckedAt": checked_at,
        "statusSnapshot": snapshot,
        "issues": issues,
        "issueLevel": issue_level,
        "issueCount": len(issues),
        "statusDetail": detail,
    }


def build_archived_payload(previous_snapshot: dict[str, Any] | None, checked_at: str | None = None) -> dict[str, Any]:
    """本地归档成功后的 archived 快照（保留旧问题，归档优先）。"""
    snap = dict(previous_snapshot) if isinstance(previous_snapshot, dict) else {}
    snap["isArchived"] = True
    snap["isAutoArchived"] = False
    snap["source"] = "archive"
    detail = build_status_detail(
        snap,
        checked_at=checked_at,
        stale=False,
        stale_reason="",
        sync_error="",
        raw_status="archived",
        status="archived",
    )
    return {
        "status": "archived",
        "statusLabel": STATUS_LABELS["archived"],
        "ozonStatus": "archived",
        "statusCheckedAt": checked_at,
        "statusSnapshot": snap,
        "statusDetail": detail,
    }


def ttl_seconds_from_env(default: int = 3600) -> int:
    import os

    raw = os.getenv("ONLINE_STATUS_TTL_SECONDS", "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    try:
        return max(1, int(default))
    except (TypeError, ValueError):
        return 3600


def compute_stale(checked_at: str | None, *, now: datetime | None = None, ttl_seconds: int = 3600) -> tuple[bool, str]:
    """返回 (是否过期/未更新, 中文原因)。永不因过期删除快照。"""
    if not checked_at:
        return True, "尚未同步商品状态"
    text = str(checked_at).strip()
    parsed: datetime | None = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            parsed = datetime.strptime(text[:26].replace("Z", ""), fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return True, "状态同步时间格式无效"
    current = now or datetime.now()
    age = (current - parsed).total_seconds()
    if age > ttl_seconds:
        minutes = max(1, ttl_seconds // 60)
        return True, f"状态已超过 {minutes} 分钟未更新（上次成功 {text}）"
    return False, ""
