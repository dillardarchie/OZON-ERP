"""在线商品状态与问题纯函数解析器测试（无网络/无数据库 IO）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from erp.modules.online_products import service, status_issues as si


def _v3(status="active", **overrides):
    item = {
        "id": "1001",
        "offer_id": "offer-1",
        "name": "测试商品",
        "statuses": {
            "is_created": True,
            "status": status,
            "moderate_status": "approved",
            "validation_status": "valid",
            "status_failed": "none",
            "status_name": "Активен",
            "status_updated_at": "2026-12-16T12:45:00Z",
        },
        "errors": [],
        "availabilities": [{"sku": 123456789, "availability": "AVAILABLE", "reasons": []}],
        "visibility_details": {"has_price": True, "has_stock": True},
        "is_archived": False,
        "is_autoarchived": False,
    }
    item.update(overrides)
    return item


def test_onsale_snapshot_contract():
    payload = si.build_status_payload(_v3(), "2026-12-17 10:05:00")
    assert payload["status"] == "onsale"
    assert payload["statusLabel"] == "在售中"
    assert payload["ozonStatus"] == "active"
    assert payload["issueLevel"] == "none"
    assert payload["issueCount"] == 0
    assert payload["issues"] == []
    detail = payload["statusDetail"]
    assert detail["rawStatus"] == "active"
    assert detail["statusName"] == "Активен"
    assert detail["statusUpdatedAt"] == "2026-12-16T12:45:00Z"
    assert detail["checkedAt"] == "2026-12-17 10:05:00"
    assert detail["stale"] is False
    assert detail["visibility"] == {"hasPrice": True, "hasStock": True}
    assert detail["availabilities"][0]["availabilityLabel"] == "可售"
    assert payload["statusSnapshot"]["source"] == "v3_statuses"


def test_warning_does_not_block_sale():
    warning = {
        "level": "ERROR_LEVEL_WARNING",
        "code": "SOME_WARNING",
        "field": "images",
        "attribute_id": 4194,
        "texts": {"message": "Проверьте изображение", "description": "Описание", "hint_code": "IMG_HINT"},
    }
    payload = si.build_status_payload(_v3(errors=[warning]), "2026-12-17 10:05:00")
    assert payload["status"] == "onsale"
    assert payload["issueLevel"] == "warning"
    assert payload["issueCount"] == 1
    issue = payload["issues"][0]
    assert issue["level"] == "warning"
    assert issue["levelLabel"] == "待修改"
    assert issue["titleZh"] == "图片"
    assert issue["suggestionZh"]
    assert issue["localized"] is False
    assert issue["descriptionZh"] is None
    assert issue["original"]["message"] == "Проверьте изображение"


def test_error_levels_block_and_support_both_spellings():
    for raw_level in ("ERROR", "ERROR_LEVEL_ERROR", "INTERNAL", "ERROR_LEVEL_INTERNAL"):
        err = {"level": raw_level, "field": "primary_image", "texts": {"message": "Ошибка"}}
        payload = si.build_status_payload(_v3(errors=[err]), "2026-12-17 10:05:00")
        assert payload["status"] == "error", raw_level
        assert payload["issueLevel"] == "error"
        issue = payload["issues"][0]
        assert issue["level"] == "error"
        assert issue["titleZh"] == "图片"


def test_warning_level_aliases_and_missing_level_info():
    for raw_level in ("WARNING", "ERROR_LEVEL_WARNING"):
        issue = si.normalize_error({"level": raw_level, "field": "price"})
        assert issue["level"] == "warning"
        assert issue["levelLabel"] == "待修改"
    info = si.normalize_error({"field": "price"})
    assert info["level"] == "info"
    payload = si.build_status_payload(_v3(errors=[{"field": "price", "level": "ERROR_LEVEL_UNSPECIFIED"}]), "2026-12-17 10:05:00")
    assert payload["status"] == "onsale"
    assert payload["issueLevel"] == "info"
    assert payload["issueCount"] == 1


def test_unknown_code_never_fabricates_reason_and_truncates_original():
    long_text = "Очень длинное описание " * 40
    issue = si.normalize_error(
        {
            "level": "ERROR",
            "code": "UNKNOWN_CODE_XYZ",
            "field": "video",
            "texts": {
                "message": long_text,
                "description": "Полное описание",
                "short_description": "Коротко",
                "hint_code": "UNKNOWN_HINT",
                "params": [{"name": "min_price", "value": "100"}],
            },
        }
    )
    assert issue["localized"] is False
    assert issue["descriptionZh"] is None
    assert issue["titleZh"] == "视频"
    assert issue["suggestionZh"]
    # 不出现编造的具体原因 / 截图原句
    serialized = json.dumps(issue, ensure_ascii=False)
    assert "您编辑了卡片" not in serialized
    assert "为其创建新卡" not in serialized
    # 展示原文截断 500 字，但原始 JSON 完整保留
    assert issue["original"]["message"].endswith("…")
    assert len(issue["original"]["message"]) == 501
    assert issue["originalRaw"]["texts"]["message"] == long_text
    assert issue["original"]["params"] == [{"name": "min_price", "value": "100"}]


def test_texts_missing_degrades_gracefully():
    issue = si.normalize_error({"level": "ERROR", "field": "price", "code": "NO_TEXTS"})
    assert issue["titleZh"] == "价格"
    assert issue["original"]["message"] == ""
    assert issue["original"]["description"] == ""
    assert issue["original"]["params"] == []
    assert issue["localized"] is False
    assert issue["originalRaw"]["texts"] == {}


def test_field_level_chinese_titles():
    cases = {
        "images": "图片",
        "primary_image": "图片",
        "video": "视频",
        "rich_content": "富文本描述",
        "11254": "富文本描述",
        "name": "商品标题",
        "title": "商品标题",
        "description": "商品描述",
        "price": "价格",
        "barcode": "条码",
        "weight": "重量与尺寸",
        "certificate": "合规/资质",
        "stock": "库存",
        "offer_id": "商品标识",
        "model": "型号",
        "something_else": "商品卡片",
    }
    for field_name, title in cases.items():
        issue = si.normalize_error({"field": field_name, "level": "ERROR"})
        assert issue["titleZh"] == title, field_name
    attr = si.normalize_error(
        {"field": "attributes", "attribute_id": 101, "level": "ERROR", "texts": {"attribute_name": "Цена"}}
    )
    assert attr["titleZh"] == "商品属性（Цена）"
    assert attr["attributeId"] == 101
    attr_only = si.normalize_error({"attribute_id": 101, "level": "ERROR"})
    assert attr_only["titleZh"] == "商品属性（#101）"


def test_level_normalization_and_localize_alias():
    assert si.normalize_level("ERROR") == "error"
    assert si.normalize_level("ERROR_LEVEL_WARNING") == "warning"
    assert si.normalize_level("ERROR_LEVEL_UNSPECIFIED") == "info"
    assert si.normalize_level(None) == "info"
    localized = si.localize_issue({"field": "images", "level": "WARNING"})
    assert localized["titleZh"] == "图片"
    assert localized["level"] == "warning"


def test_availability_hidden_unavailable_and_reasons_original():
    info = _v3(
        availabilities=[
            {
                "sku": 999,
                "source": "fbs",
                "availability": "HIDDEN",
                "reasons": [
                    {"id": 12345, "human_text": {"text": "Товар скрыт продавцом"}},
                    {"id": 678, "human_text": "Нет остатков"},
                ],
            }
        ],
        visibility_details={"has_price": False, "has_stock": False},
    )
    payload = si.build_status_payload(info, "2026-12-17 10:05:00")
    assert payload["status"] == "offline"
    assert payload["statusLabel"] == "已下架"
    detail = payload["statusDetail"]
    av = detail["availabilities"][0]
    assert av["availability"] == "HIDDEN"
    assert av["availabilityLabel"] == "隐藏"
    assert av["reasons"][0] == {"id": 12345, "text": "Товар скрыт продавцом"}
    assert av["reasons"][1]["text"] == "Нет остатков"
    assert "缺少有效价格" in detail["availabilityHints"]
    assert "无可用库存" in detail["availabilityHints"]

    unavailable = si.normalize_availability(
        {"availabilities": [{"availability": "UNAVAILABLE", "reasons": []}]}
    )
    assert unavailable["availabilities"][0]["availabilityLabel"] == "不可售（SKU 已移除）"


def test_status_priority_reviewing_offline_archived_and_unknown():
    reviewing_cases = [
        {"status": "pending"},
        {"status": "active", "moderate_status": "processing"},
        {"status": "active", "validation_status": "validation_state_pending"},
        {"status": "not_moderated"},
        {"status": "active", "moderate_status": "moderation"},
    ]
    for override in reviewing_cases:
        statuses = _v3()["statuses"]
        statuses.update(override)
        payload = si.build_status_payload(_v3(statuses=statuses, availabilities=[]), "2026-12-17 10:05:00")
        assert payload["status"] == "reviewing", override

    assert si.build_status_payload(_v3(statuses={"status": "validation_state_fail"}), "2026-12-17 10:05:00")["status"] == "error"
    assert si.build_status_payload(_v3(statuses={"status": "failed"}), "2026-12-17 10:05:00")["status"] == "error"
    assert si.build_status_payload(_v3(statuses={"is_created": False, "status": "active"}), "2026-12-17 10:05:00")["status"] == "error"
    assert si.build_status_payload(_v3(statuses={"status": "disabled"}), "2026-12-17 10:05:00")["status"] == "offline"
    assert si.build_status_payload(_v3(statuses={"status": "invisible"}), "2026-12-17 10:05:00")["status"] == "offline"
    assert si.build_status_payload(_v3(availabilities=[{"availability": "UNAVAILABLE"}]), "2026-12-17 10:05:00")["status"] == "offline"

    archived = si.build_status_payload(
        _v3(is_archived=True, errors=[{"level": "ERROR", "field": "images"}]),
        "2026-12-17 10:05:00",
    )
    assert archived["status"] == "archived"
    assert archived["issueLevel"] == "error"  # 归档优先但仍保留问题提示
    auto = si.build_status_payload(_v3(is_archived=False, is_autoarchived=True), "2026-12-17 10:05:00")
    assert auto["status"] == "archived"
    assert auto["statusDetail"]["autoArchived"] is True

    unknown = si.build_status_payload(_v3(statuses={"status": "weird_new_value"}, availabilities=[]), "2026-12-17 10:05:00")
    assert unknown["status"] == "not_updated"
    assert si.derive_status({}) == "not_updated"

    # 真实店铺样本（2026-12-17）：status=price_sent + approved/success/AVAILABLE
    real_sample = _v3(
        statuses={
            "is_created": True,
            "status": "price_sent",
            "status_failed": "",
            "moderate_status": "approved",
            "validation_status": "success",
        }
    )
    assert si.build_status_payload(real_sample, "2026-12-17 10:05:00")["status"] == "onsale"
    assert si.build_status_payload(
        _v3(statuses={"status": "price_sent", "status_failed": "", "moderate_status": "approved", "validation_status": "success"}, availabilities=[]),
        "2026-12-17 10:05:00",
    )["status"] == "onsale"


def test_legacy_top_level_status_compat_and_array_images():
    legacy = {
        "id": "2001",
        "offer_id": "legacy-1",
        "name": "旧响应商品",
        "primary_image": ["https://img.example/a.jpg", "https://img.example/b.jpg"],
        "images": ["https://img.example/c.jpg"],
        "price": "100",
        "sku": 8888,
        "status": "active",
    }
    local = service.from_ozon_info(legacy, store_name="旧店", store_id=1)
    assert local["status"] == "onsale"
    assert local["image"] == "https://img.example/a.jpg"
    assert local["ozon_status"] == "active"
    assert local["issue_level"] == "none"
    assert local["issue_count"] == 0
    assert local["status_sync_error"] == ""
    assert local["status_checked_at"]

    legacy_failed = dict(legacy, status="failed", primary_image="https://img.example/one.jpg")
    assert service.from_ozon_info(legacy_failed)["status"] == "error"
    archived_legacy = dict(legacy, archived=True)
    assert service.from_ozon_info(archived_legacy)["status"] == "archived"


def test_compute_stale_ttl_and_never_drop_snapshot():
    now = datetime(2026, 12, 17, 12, 0, 0)
    stale, reason = si.compute_stale(None, now=now)
    assert stale is True and "尚未同步" in reason
    recent = (now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    stale, reason = si.compute_stale(recent, now=now, ttl_seconds=3600)
    assert stale is False and reason == ""
    expired = (now - timedelta(minutes=61)).strftime("%Y-%m-%d %H:%M:%S")
    stale, reason = si.compute_stale(expired, now=now, ttl_seconds=3600)
    assert stale is True and "超过 60 分钟" in reason


def _revision(name):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_0041_upgrade_downgrade_and_defaults():
    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql(
            "CREATE TABLE online_products (id INTEGER PRIMARY KEY, status VARCHAR(16), ozon_product_id VARCHAR(64))"
        )
        conn.exec_driver_sql("INSERT INTO online_products(id, status, ozon_product_id) VALUES (1, 'onsale', '1001')")
        revision = _revision("0041_online_product_status_issues")
        assert revision.revision == "0041_online_product_status_issues"
        assert revision.down_revision == "0040_online_sync_jobs"
        revision.upgrade()
        columns = {c["name"] for c in inspect(conn).get_columns("online_products")}
        assert {
            "status_checked_at", "status_snapshot", "issues_json",
            "issue_level", "issue_count", "status_sync_error",
        }.issubset(columns)
        row = conn.exec_driver_sql(
            "SELECT status, issue_level, issue_count, status_sync_error FROM online_products WHERE id=1"
        ).one()
        assert tuple(row) == ("onsale", "", 0, "")
        run_cols = {c["name"] for c in inspect(conn).get_columns("online_status_sync_runs")}
        assert {
            "id", "store_id", "trigger", "status", "requested", "succeeded",
            "failed", "skipped", "error_message", "started_at", "finished_at",
        }.issubset(run_cols)
        indexes = {i["name"] for i in inspect(conn).get_indexes("online_status_sync_runs")}
        assert "ix_online_status_sync_runs_store_id" in indexes
        conn.exec_driver_sql(
            'INSERT INTO online_status_sync_runs(store_id, "trigger", status, requested, succeeded) VALUES (1, \'manual\', \'ok\', 2, 2)'
        )
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM online_status_sync_runs").scalar_one() == 1

        revision.downgrade()
        assert "online_status_sync_runs" not in inspect(conn).get_table_names()
        remaining = {c["name"] for c in inspect(conn).get_columns("online_products")}
        assert not (remaining & {"status_checked_at", "status_snapshot", "issues_json", "issue_level", "issue_count", "status_sync_error"})
        assert conn.exec_driver_sql("SELECT status FROM online_products WHERE id=1").scalar_one() == "onsale"
