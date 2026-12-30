"""采集箱类目自动同步闭环测试（P0-1~P0-4 / P1-1~P1-4，纯离线，不调用真实 AI/Ozon）。"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from erp.modules.catalog import category_sync_jobs, normalize, service as catalog_service
from erp.modules.category import ai_matcher, matcher, service as category_service, textnorm
from erp.modules.category.models import CategoryMapping, OzonCategory
from erp.modules.selection import service as selection_service

AUKKA_PATH = (
    "Детские товары / Игрушки и игры / Игрушки-антистресс / "
    "Поп-ит, симпл-димпл и снаперс / AUKKA"
)


# ---------------------------------------------------------------------------
# fixtures / seed helpers
# ---------------------------------------------------------------------------


def _seed_aukka_tree(session) -> None:
    l1 = OzonCategory(
        level=1, category_name="儿童用品（Детские товары）",
        category_name_zh="儿童用品", category_name_ru="Детские товары",
    )
    session.add(l1)
    session.flush()
    l2 = OzonCategory(
        parent_id=l1.id, description_category_id=17028973, level=2,
        category_name="玩具（Игрушки）", category_name_zh="玩具",
        category_name_ru="Игрушки",
    )
    session.add(l2)
    session.flush()
    session.add_all([
        OzonCategory(
            parent_id=l2.id, type_id=92841, level=3,
            category_name="手偶玩具（Кукольный театр）", category_name_zh="手偶玩具",
            category_name_ru="Кукольный театр",
        ),
        OzonCategory(
            parent_id=l2.id, type_id=92811, level=3,
            category_name="抗压玩具（Игрушка-антистресс）", category_name_zh="抗压玩具",
            category_name_ru="Игрушка-антистресс",
        ),
    ])
    session.flush()


def _seed_phone_tree(session) -> None:
    l1 = OzonCategory(
        level=1, category_name="电子（Электроника）",
        category_name_zh="电子", category_name_ru="Электроника",
    )
    session.add(l1)
    session.flush()
    l2 = OzonCategory(
        parent_id=l1.id, description_category_id=17028741, level=2,
        category_name="手机（Телефоны）", category_name_zh="手机",
        category_name_ru="Телефоны",
    )
    session.add(l2)
    session.flush()
    session.add_all([
        OzonCategory(
            parent_id=l2.id, type_id=92851, level=3,
            category_name="智能手机（Смартфоны）", category_name_zh="智能手机",
            category_name_ru="Смартфоны",
        ),
        OzonCategory(
            parent_id=l2.id, type_id=92852, level=3,
            category_name="手机壳（Чехлы）", category_name_zh="手机壳",
            category_name_ru="Чехлы",
        ),
    ])
    session.flush()


def _make_product(session, product_id: str, **fields) -> dict:
    data = {
        "id": product_id,
        "title": fields.pop("title", f"商品 {product_id}"),
        "platform": fields.pop("platform", "ozon"),
        "category": fields.pop("category", ""),
        "images": ["https://img.example/a.jpg"],
    }
    data.update(fields)
    product = catalog_service.create_product(session, data)
    session.flush()
    return product


# ---------------------------------------------------------------------------
# P0-1 输入清洗与 AUKKA 回放
# ---------------------------------------------------------------------------


def test_aukka_sample_cleans_brand_and_matches_antistress_locally(db_session):
    _seed_aukka_tree(db_session)
    db_session.commit()

    raw = {
        "category": "儿童用品/玩具",
        "categoryPath": AUKKA_PATH,
        "brand": "AUKKA",
    }
    cleaned = normalize.normalize_source_category(raw)
    assert raw["category"] == "儿童用品/玩具"
    assert "AUKKA" not in raw["categoryPath"]
    assert "AUKKA" in raw["categorySourceRaw"]
    assert "AUKKA" in raw["categoryPathRaw"]
    assert raw["categoryTrusted"] == "儿童用品/玩具"
    assert "儿童用品" in cleaned or "玩具" in cleaned

    result = matcher.match_category(
        db_session,
        source_category=AUKKA_PATH,
        source_platform="ozon",
        title="Антистресс поп-ит игрушка",
        trusted_category="儿童用品/玩具",
        brand="AUKKA",
        use_ai=False,
    )
    assert result["matched"] is True, result
    assert result["description_category_id"] == 17028973
    assert result["type_id"] == 92811
    assert result["type_id"] != 92841
    assert "抗压玩具" in result["label"]


def test_normalize_and_selection_payload_prefer_trusted_chinese_and_strip_brand():
    raw = {
        "title": "Поп-ит",
        "platform": "ozon",
        "categoryPath": AUKKA_PATH,
        "category": "儿童用品/玩具",
        "categoryTrusted": "儿童用品/玩具",
        "brand": "AUKKA",
    }
    path = normalize.normalize_source_category(raw)
    assert raw["category"] == "儿童用品/玩具"
    assert "AUKKA" not in path
    assert "AUKKA" not in raw["categoryPath"]
    assert "儿童用品" in raw["categoryPath"] and "玩具" in raw["categoryPath"]
    assert raw["categorySourceRaw"].endswith("AUKKA")
    assert raw["categoryStrippedSegments"] == ["AUKKA"]

    asset = SimpleNamespace(
        competitor_dimensions={},
        supplier_package={},
        purchase_price_cny=10,
        image_url="https://img.example/a.jpg",
        title="Поп-ит антистресс",
        category="儿童用品/玩具",
        brand="AUKKA",
        competitor_sku="SKU-AUKKA",
        product_url="https://www.ozon.ru/product/1",
        suggested_price_rub=1000,
        current_price_rub=1000,
        cny_to_rub=12.5,
    )
    enriched = {
        "categoryPath": AUKKA_PATH,
        "title": "Поп-ит антистресс",
        "images": ["https://img.example/a.jpg"],
        "description": "desc",
    }
    payload = selection_service._asset_to_catalog_payload(
        None, asset, None, enriched=enriched, all_sources=[]
    )
    assert payload["category"] == "儿童用品/玩具"
    assert "AUKKA" not in payload["categoryPath"]
    assert "儿童用品" in payload["categoryPath"] and "玩具" in payload["categoryPath"]
    assert payload["categorySourceRaw"].endswith("AUKKA")
    assert payload["categoryPathRaw"].endswith("AUKKA")
    assert payload["categoryTrusted"] == "儿童用品/玩具"
    assert payload["assetCategory"] == "儿童用品/玩具"


def test_brand_leaf_without_cjk_trusted_is_stripped_from_matching_path():
    raw = {
        "categoryPath": "电子 / 手机 / 智能手机 / AUKKA",
        "category": "",
        "brand": "AUKKA",
    }
    normalize.normalize_source_category(raw)
    assert raw["category"] == "智能手机"
    assert raw["categoryPath"] == "电子 / 手机 / 智能手机"
    assert raw["categoryStrippedSegments"] == ["AUKKA"]
    assert raw["categorySourceRaw"] == "电子 / 手机 / 智能手机 / AUKKA"


# ---------------------------------------------------------------------------
# P0-2 匹配器 L4 并列 / 缓存可信 / 双 ID 校验 / 校准
# ---------------------------------------------------------------------------


def test_l4_keyword_tie_returns_no_match_with_sorted_candidates_and_reason():
    flat = [
        {
            "description_category_id": 501, "type_id": 1001,
            "l1_name_zh": "母婴", "l1_name_ru": "",
            "l2_name_zh": "礼品", "l2_name_ru": "",
            "l3_name_zh": "儿童礼品套装", "l3_name_ru": "",
            "label": "母婴 / 礼品 / 儿童礼品套装",
        },
        {
            "description_category_id": 501, "type_id": 1002,
            "l1_name_zh": "母婴", "l1_name_ru": "",
            "l2_name_zh": "礼品", "l2_name_ru": "",
            "l3_name_zh": "儿童礼品盒", "l3_name_ru": "",
            "label": "母婴 / 礼品 / 儿童礼品盒",
        },
    ]
    result = matcher._try_keyword_scoring("儿童礼品", flat, "zh")
    assert result is not None
    assert result["matched"] is False
    assert len(result["candidates"]) == 2
    assert result["candidates"][0]["score"] == result["candidates"][1]["score"]
    assert result["reason"]
    assert "多个候选" in result["reason"]


def test_cache_written_only_after_accept_and_legacy_or_invalid_cache_ignored(api_client, db_session):
    _seed_phone_tree(db_session)
    db_session.commit()

    first = api_client.post("/api/categories/match", json={"category": "电子 > 手机 > 智能手机"}).json()
    assert first["matched"] is True and first["_source"] == "exact_l3_zh"
    db_session.expire_all()
    row = db_session.query(CategoryMapping).filter(
        CategoryMapping.cache_key == category_service.generate_key("电子 > 手机 > 智能手机", platform="ozon")
    ).one()
    assert row.trusted is True and row.cache_version == category_service.CACHE_VERSION

    # 旧缓存（legacy / untrusted）读取被忽略，但不删除
    legacy_key = category_service.generate_key("旧缓存来源", platform="ozon")
    db_session.add(CategoryMapping(
        cache_key=legacy_key, source_category="旧缓存来源", title="",
        description_category_id=17028741, type_id=92852, label="旧错误缓存",
        confidence="high", matched=1, cache_version="legacy", trusted=False,
    ))
    # 新版本但 ID 对无效的可信缓存读取同样被忽略
    invalid_key = category_service.generate_key("无效缓存来源", platform="ozon")
    db_session.add(CategoryMapping(
        cache_key=invalid_key, source_category="无效缓存来源", title="",
        description_category_id=17028741, type_id=999999, label="错误ID",
        confidence="high", matched=1, cache_version=category_service.CACHE_VERSION, trusted=True,
    ))
    db_session.commit()

    assert matcher._try_cache(db_session, "旧缓存来源", "ozon") is None
    assert matcher._try_cache(db_session, "无效缓存来源", "ozon") is None
    assert db_session.query(CategoryMapping).filter(CategoryMapping.cache_key == legacy_key).one() is not None

    # 业务层拒绝（无效 ID 对）时不写缓存
    rejected = matcher.cache_accepted_result(
        db_session, "坏来源XYZ", "ozon",
        {"matched": True, "confidence": "high", "description_category_id": 17028741, "type_id": 99999},
    )
    assert rejected is False
    assert db_session.query(CategoryMapping).filter(
        CategoryMapping.cache_key == category_service.generate_key("坏来源XYZ", platform="ozon")
    ).first() is None

    # AI medium 即使 matched=true 也不被业务层接受、不写缓存
    assert matcher.is_accepted_match(
        {"matched": True, "confidence": "medium", "_source": "ai_text"}, "ozon"
    ) is False


def test_match_rejects_unaccepted_ai_medium_without_cache(api_client, db_session, monkeypatch):
    _seed_phone_tree(db_session)
    db_session.commit()

    def fake_ai(*args, **kwargs):
        return {
            "matched": True,
            "confidence": "medium",
            "description_category_id": 17028741,
            "type_id": 92851,
            "label": "电子 / 手机 / 智能手机",
            "reason": "AI 中置信",
            "_source": "ai_text",
            "layer": "ai_text",
        }

    monkeypatch.setattr(matcher, "_try_ai_match", fake_ai)
    data = api_client.post("/api/categories/match", json={"category": "未知来源ABC"}).json()
    assert data["matched"] is False
    assert data.get("needs_review") is True
    assert data.get("error_code") == "low_confidence"
    assert data["candidates"][0]["type_id"] == 92851
    assert db_session.query(CategoryMapping).filter(
        CategoryMapping.cache_key == category_service.generate_key("未知来源ABC", platform="ozon")
    ).first() is None


def test_validate_category_pair_layers(api_client, db_session):
    _seed_phone_tree(db_session)
    db_session.commit()

    valid = category_service.validate_category_pair(db_session, 17028741, 92851)
    assert valid["valid"] is True and valid["code"] == "valid"
    assert "智能手机" in valid["label"]
    wrong = category_service.validate_category_pair(db_session, 17028741, 92852)
    assert wrong["valid"] is True
    bad_type = category_service.validate_category_pair(db_session, 999, 92851)
    assert bad_type["valid"] is False and bad_type["code"] == "description_category_not_found"
    bad_format = category_service.validate_category_pair(db_session, None, None)
    assert bad_format["valid"] is False and bad_format["code"] == "invalid_format"

    # 编辑保存：无效 ID 对 400；有效 ID 对写入手动锁定与审计
    product = api_client.post("/api/products/collect", json={
        "title": "校验商品", "platform": "manual",
    }).json()
    bad_save = api_client.put(f"/api/products/{product['id']}", json={
        "descriptionCategoryId": 17028741, "typeId": 123456,
    })
    assert bad_save.status_code == 400
    ok_save = api_client.put(f"/api/products/{product['id']}", json={
        "descriptionCategoryId": 17028741,
        "typeId": 92851,
        "categoryMatch": {"manualLocked": True, "matchedBy": "manual", "sourceCategory": "人工来源"},
    }).json()
    assert ok_save["descriptionCategoryId"] == 17028741
    assert ok_save["categoryMatch"]["manualLocked"] is True
    assert ok_save["categoryMatch"]["matchedBy"] == "manual"
    assert ok_save["categoryMatch"]["sourceCategory"] == "人工来源"
    assert "智能手机" in ok_save["categoryMatch"]["label"]
    assert ok_save["categoryDisplayState"] == "manual"

    # 发布 payload 使用同一本地双 ID 校验
    from erp.modules.publish import payload as publish_payload

    schema = SimpleNamespace(session=db_session, bilingual_attributes=lambda d, t: [])
    bad = publish_payload.validate_ozon_product_items(
        {"descriptionCategoryId": 999999, "typeId": 92851}, [], schema=schema
    )
    assert bad["valid"] is False
    assert any("类目 ID 对无效" in err for err in bad["errors"])


def test_match_result_with_invalid_pair_is_rejected_by_business_acceptance(api_client, db_session, monkeypatch):
    _seed_phone_tree(db_session)
    db_session.commit()

    def fake_ai(*args, **kwargs):
        return {
            "matched": True,
            "confidence": "high",
            "description_category_id": 17028741,
            "type_id": 999999,
            "label": "电子 / 手机 / 智能手机",
            "reason": "伪造ID",
            "_source": "ai_text",
            "layer": "ai_text",
        }

    monkeypatch.setattr(matcher, "_try_ai_match", fake_ai)
    data = api_client.post("/api/categories/match", json={"category": "未知来源DEF"}).json()
    assert data["matched"] is False
    assert data["error_code"] == "invalid_candidate"
    assert data.get("needs_review") is True


# ---------------------------------------------------------------------------
# P0-4 / P1-4 中文显示优先级与状态
# ---------------------------------------------------------------------------


def test_category_display_priority_and_no_russian_brand_leak(api_client, db_session):
    _seed_phone_tree(db_session)
    db_session.commit()

    # ① 有效 ID 对 + 有效中文标签（即使 categoryMatch.label 是俄文/错误值）
    p1 = _make_product(
        db_session, "p_display_1",
        category="Детские товары / AUKKA",
        descriptionCategoryId=17028741, typeId=92851,
        categoryMatch={"matched": True, "label": "Электроника / Смартфоны", "confidence": "high"},
    )
    # ② 有效 ID 对 + matched=false（待校准）
    p2 = _make_product(
        db_session, "p_display_2",
        category="儿童用品/玩具",
        descriptionCategoryId=17028741, typeId=92852,
        categoryMatch={"matched": False, "label": "", "needsReview": True, "reason": "待确认"},
    )
    # ③ 无有效 ID，但来源含中文 → 展示中文来源
    p3 = _make_product(
        db_session, "p_display_3",
        categoryPath="Детские товары / Игрушки / AUKKA",
        category="儿童用品/玩具",
        categorySourceRaw=AUKKA_PATH,
        categoryTrusted="儿童用品/玩具",
        categoryMatch={"matched": False, "reason": "等待同步"},
    )
    # ④ 无有效 ID 且来源无中文 → 待匹配，不展示 AUKKA/俄文
    p4 = _make_product(
        db_session, "p_display_4",
        categoryPath=AUKKA_PATH,
        category="AUKKA",
        categorySourceRaw=AUKKA_PATH,
        categoryMatch={"matched": False, "syncState": "failed", "errorCode": "rate_limited", "reason": "限流冷却中"},
    )
    db_session.commit()

    d1 = api_client.get("/api/products/p_display_1").json()
    assert "智能手机" in d1["categoryDisplay"]
    assert "Электроника" not in d1["categoryDisplay"]
    assert d1["categoryDisplayState"] == "matched"
    assert d1["categoryDisplaySource"] == "category_label"
    assert d1["categoryDisplayStateLabel"] == "已匹配"

    d2 = api_client.get("/api/products/p_display_2").json()
    assert "手机壳" in d2["categoryDisplay"]
    assert d2["categoryDisplayState"] == "needs_review"
    assert "待确认" in d2["categoryDisplayHint"]

    d3 = api_client.get("/api/products/p_display_3").json()
    assert d3["categoryDisplay"] == "儿童用品 / 玩具"
    assert "AUKKA" not in d3["categoryDisplay"]
    assert d3["categoryDisplayState"] in ("pending", "needs_review")
    assert d3["categoryDisplaySource"] == "source_zh"

    d4 = api_client.get("/api/products/p_display_4").json()
    assert d4["categoryDisplay"] == "待匹配"
    assert "AUKKA" not in d4["categoryDisplay"]
    assert not textnorm.has_cyrillic(d4["categoryDisplay"])
    assert d4["categoryDisplayState"] == "failed"
    assert d4["categoryDisplayStateLabel"] == "匹配失败"
    assert "限流" in d4["categoryDisplayHint"]
    assert d4["category"] == "AUKKA"  # 旧字段不被改写

    listed = api_client.get("/api/products").json()["list"]
    by_id = {item["id"]: item for item in listed}
    assert by_id["p_display_1"]["categoryDisplay"] == d1["categoryDisplay"]
    assert by_id["p_display_4"]["categoryDisplayState"] == "failed"


# ---------------------------------------------------------------------------
# P1-3 自动同步 job：幂等/增量/本地执行/校准/手动锁/冷却
# ---------------------------------------------------------------------------


def test_ensure_job_idempotent_incremental_and_runs_local_match(api_client, db_session):
    _seed_phone_tree(db_session)
    p1 = _make_product(db_session, "p_job_1", category="电子 > 手机 > 智能手机", title="手机一")
    p2 = _make_product(db_session, "p_job_2", category="电子 / 手机 / 智能手机", title="手机二")
    db_session.commit()

    first = api_client.post("/api/catalog/category-sync/ensure", json={"productIds": ["p_job_1", "p_job_2"]}).json()
    assert first["created"] is True and first["started"] is True
    job_id = first["jobId"]
    assert first["added"] == 2
    assert first["status"]["syncing"] is True

    second = api_client.post("/api/catalog/category-sync/ensure", json={"productIds": ["p_job_1", "p_job_2"]}).json()
    assert second["created"] is False and second["jobId"] == job_id
    assert second["added"] == 0

    # 增量：新增一个待同步商品复用同一活动任务
    p3 = _make_product(db_session, "p_job_3", category="电子 > 手机 > 手机壳", title="手机壳")
    db_session.commit()
    third = api_client.post("/api/catalog/category-sync/ensure", json={"productIds": ["p_job_3"]}).json()
    assert third["created"] is False and third["jobId"] == job_id
    assert third["added"] == 1

    # 手动同步执行 job（测试环境不自动起线程）
    category_sync_jobs.run_job(job_id)
    detail = api_client.get(f"/api/catalog/category-sync/jobs/{job_id}").json()["job"]
    assert detail["status"] == "completed"
    assert detail["matched"] == 3
    statuses = {item["productId"]: item for item in detail["items"]}
    assert statuses["p_job_1"]["status"] == "matched"
    assert statuses["p_job_1"]["layer"] == "local"
    assert statuses["p_job_2"]["descriptionCategoryId"] == 17028741
    assert statuses["p_job_3"]["typeId"] == 92852

    db_session.expire_all()
    for pid, expected_type in (("p_job_1", 92851), ("p_job_2", 92851), ("p_job_3", 92852)):
        product = catalog_service.find_by_id(db_session, pid)
        assert product["descriptionCategoryId"] == 17028741
        assert product["typeId"] == expected_type
        assert product["categoryMatch"]["matched"] is True
        assert product["categoryMatch"]["verified"] is True
        assert product["categoryMatch"]["layer"] == "local"
        assert product["categoryMatch"]["matchedBy"]
        assert product["categoryMatch"]["matchedAt"]
        assert product["categoryMatch"]["cacheVersion"] == category_service.CACHE_VERSION

    # 完成后再次 ensure 不再创建任务（有效可信匹配不重复重匹配）
    fourth = api_client.post("/api/catalog/category-sync/ensure", json={}).json()
    assert fourth["created"] is False and fourth["jobId"] is None


def test_ensure_job_calibrates_existing_valid_pair_without_rematch(api_client, db_session):
    _seed_phone_tree(db_session)
    _make_product(
        db_session, "p_calibrate",
        category="未知来源",
        descriptionCategoryId=17028741, typeId=92852,
        categoryMatch={"matched": False, "confidence": "low", "label": "", "reason": "旧数据未匹配", "sourceCategory": "原始来源"},
    )
    db_session.commit()

    res = api_client.post("/api/catalog/category-sync/ensure", json={"productIds": ["p_calibrate"]}).json()
    assert res["created"] is True and res["started"] is True
    category_sync_jobs.run_job(res["jobId"])

    db_session.expire_all()
    product = catalog_service.find_by_id(db_session, "p_calibrate")
    assert product["descriptionCategoryId"] == 17028741
    assert product["typeId"] == 92852  # 不重新匹配成 92851
    assert product["categoryMatch"]["matched"] is True
    assert product["categoryMatch"]["_source"] == "existing_valid"
    assert product["categoryMatch"]["layer"] == "existing_valid"
    assert "手机壳" in product["categoryMatch"]["label"]
    assert product["categoryMatch"]["sourceCategory"] == "原始来源"


def test_manual_locked_product_not_overwritten_by_sync_job(api_client, db_session):
    _seed_phone_tree(db_session)
    p1 = _make_product(
        db_session, "p_manual",
        category="电子 > 手机 > 智能手机",
        descriptionCategoryId=17028741, typeId=92851,
        categoryMatch={
            "matched": True, "confidence": "high", "label": "电子 / 手机 / 智能手机",
            "manualLocked": True, "matchedBy": "manual", "sourceCategory": "人工原始",
        },
    )
    p2 = _make_product(db_session, "p_need", category="电子 > 手机 > 智能手机")
    db_session.commit()

    res = api_client.post("/api/catalog/category-sync/ensure", json={}).json()
    assert res["locked"] == 1
    assert res["added"] == 1
    # 只处理未锁定商品
    category_sync_jobs.run_job(res["jobId"])

    db_session.expire_all()
    manual = catalog_service.find_by_id(db_session, "p_manual")
    assert manual["descriptionCategoryId"] == 17028741
    assert manual["typeId"] == 92851
    assert manual["categoryMatch"]["manualLocked"] is True
    assert manual["categoryMatch"]["matchedBy"] == "manual"
    assert manual["categoryMatch"]["sourceCategory"] == "人工原始"

    need = catalog_service.find_by_id(db_session, "p_need")
    assert need["typeId"] == 92851
    assert need["categoryMatch"]["matched"] is True

    # 单独 ensure 手动锁定商品：不创建任务
    only_manual = api_client.post("/api/catalog/category-sync/ensure", json={"productIds": ["p_manual"]}).json()
    assert only_manual["created"] is False and only_manual["jobId"] is None
    assert only_manual["locked"] == 1


def test_ai_failure_429_and_502_retryable_keeps_category_empty_no_cache(api_client, db_session, monkeypatch):
    _seed_phone_tree(db_session)
    p1 = _make_product(db_session, "p_ai_fail_1", category="未知来源429", title="智能手机 429")
    p2 = _make_product(db_session, "p_ai_fail_2", category="未知来源502", title="智能手机 502")
    db_session.commit()

    text_cfg = {"api_key": "test-key", "base_url": "http://mock.local/v1", "model": "mock-model"}

    def fake_call(messages, *args, **kwargs):
        prompt = json.dumps(messages, ensure_ascii=False)
        if "未知来源429" in prompt:
            raise ai_matcher.AiMatchError("429 Too Many Requests", code="rate_limited", retryable=True)
        raise ai_matcher.AiMatchError("502 Bad Gateway", code="network", retryable=True)

    monkeypatch.setattr(ai_matcher, "_text_config", lambda: dict(text_cfg))
    monkeypatch.setattr(ai_matcher, "_vision_config", lambda: {})
    monkeypatch.setattr(ai_matcher, "_call_ai_api", fake_call)

    res = api_client.post("/api/catalog/category-sync/ensure", json={"productIds": ["p_ai_fail_1", "p_ai_fail_2"]}).json()
    category_sync_jobs.run_job(res["jobId"])

    db_session.expire_all()
    for pid, code in (("p_ai_fail_1", "rate_limited"), ("p_ai_fail_2", "network")):
        product = catalog_service.find_by_id(db_session, pid)
        assert product["descriptionCategoryId"] is None
        assert product["typeId"] is None
        assert product["categoryMatch"]["matched"] is False
        assert product["categoryMatch"]["errorCode"] == code
        assert product["categoryMatch"]["retryable"] is True
        assert product["categoryMatch"]["nextRetryAt"]
        assert product["categoryMatch"]["needsReview"] is False
        # 瞬时失败不写缓存
        assert db_session.query(CategoryMapping).filter(
            CategoryMapping.source_category == product["category"]
        ).first() is None

    job = api_client.get(f"/api/catalog/category-sync/jobs/{res['jobId']}").json()["job"]
    assert job["failed"] == 2
    items = {item["productId"]: item for item in job["items"]}
    assert items["p_ai_fail_1"]["errorCode"] == "rate_limited"
    assert items["p_ai_fail_1"]["status"] == "failed"
    assert items["p_ai_fail_2"]["retryable"] is True

    # 冷却期内再次进入页面/刷新不会重复触发 AI
    again = api_client.post("/api/catalog/category-sync/ensure", json={"productIds": ["p_ai_fail_1", "p_ai_fail_2"]}).json()
    assert again["created"] is False and again["jobId"] is None

    # 冷却结束后可重试（通过 classify 时间推进验证）
    product = catalog_service.find_by_id(db_session, "p_ai_fail_1")
    future = datetime.now() + timedelta(hours=2)
    decision = category_sync_jobs.classify_product(db_session, product, now=future)
    assert decision["eligible"] is True and decision["reason"] == "retry_due"


def test_ai_high_confidence_writes_product_medium_not_written(api_client, db_session, monkeypatch):
    _seed_phone_tree(db_session)
    # 来源类目不命中本地（“未知分类”），标题包含“智能手机”用于 AI 候选召回
    p_high = _make_product(db_session, "p_ai_high", category="未知分类HIGH", title="智能手机")
    p_medium = _make_product(db_session, "p_ai_med", category="未知分类MED", title="智能手机")
    db_session.commit()

    text_cfg = {"api_key": "test-key", "base_url": "http://mock.local/v1", "model": "mock-model"}

    def fake_call(messages, *args, **kwargs):
        prompt = json.dumps(messages, ensure_ascii=False)
        confidence = "high" if "未知分类HIGH" in prompt else "medium"
        return json.dumps({
            "matched": True,
            "description_category_id": 17028741,
            "type_id": 92851,
            "confidence": confidence,
            "label": "模型自报中文路径（应被忽略）",
            "reason": f"mock {confidence}",
        }, ensure_ascii=False)

    monkeypatch.setattr(ai_matcher, "_text_config", lambda: dict(text_cfg))
    monkeypatch.setattr(ai_matcher, "_vision_config", lambda: {})
    monkeypatch.setattr(ai_matcher, "_call_ai_api", fake_call)

    res = api_client.post("/api/catalog/category-sync/ensure", json={
        "productIds": ["p_ai_high", "p_ai_med"],
    }).json()
    category_sync_jobs.run_job(res["jobId"])

    db_session.expire_all()
    high = catalog_service.find_by_id(db_session, "p_ai_high")
    assert high["descriptionCategoryId"] == 17028741
    assert high["typeId"] == 92851
    assert high["categoryMatch"]["matched"] is True
    assert high["categoryMatch"]["layer"] == "ai_text"
    assert high["categoryMatch"]["matchedBy"] == "ai_text"
    assert high["categoryMatch"]["model"] == "mock-model"
    assert high["categoryMatch"]["promptVersion"] == ai_matcher.PROMPT_VERSION
    # 中文路径取本地类目库，不使用模型自报 label
    assert "智能手机" in high["categoryMatch"]["label"]
    assert "模型自报" not in high["categoryMatch"]["label"]

    med = catalog_service.find_by_id(db_session, "p_ai_med")
    assert med["descriptionCategoryId"] is None
    assert med["typeId"] is None
    assert med["categoryMatch"]["matched"] is False
    assert med["categoryMatch"]["needsReview"] is True
    assert med["categoryMatch"]["errorCode"] == "low_confidence"
    assert med["categoryMatch"]["candidates"]
    assert "智能手机" in med["categoryMatch"]["candidates"][0]["label"]

    # 仅 high 写入缓存；medium 不缓存
    assert db_session.query(CategoryMapping).filter(CategoryMapping.source_category == "未知分类HIGH").first() is not None
    assert db_session.query(CategoryMapping).filter(CategoryMapping.source_category == "未知分类MED").first() is None

    job = api_client.get(f"/api/catalog/category-sync/jobs/{res['jobId']}").json()["job"]
    items = {item["productId"]: item for item in job["items"]}
    assert items["p_ai_high"]["status"] == "matched"
    assert items["p_ai_high"]["confidence"] == "high"
    assert items["p_ai_med"]["status"] == "needs_review"
    assert items["p_ai_med"]["confidence"] == "medium"


def test_ai_payload_validation_rejects_fabricated_pair_and_model_label():
    # 由 API 层单元测试覆盖 ai_matcher 严格校验
    from erp.modules.category import service as cs

    raw = {
        "matched": True, "description_category_id": 999999, "type_id": 888888,
        "confidence": "high", "label": "编造类目",
    }
    # 直接构造候选集外结果
    result = ai_matcher._validate_ai_payload(
        raw,
        session=None,
        candidate_pairs={(17028741, 92851)},
        category_by_pair={(17028741, 92851): {"path": "电子 > 手机 > 智能手机"}},
        model="mock",
        layer="ai_text",
    )
    assert result["matched"] is False
    assert result["error_code"] == "invalid_candidate"
    assert result["retryable"] is False
    assert "不在候选列表" in result["reason"]

    raw2 = {"matched": True, "description_category_id": 17028741, "type_id": 92851,
            "confidence": "high", "label": "模型自报"}
    # session=None 时 validate 在 _add_candidate 会调用 service.validate_category_pair；用桩替换
    orig = cs.validate_category_pair
    cs.validate_category_pair = lambda session, d, t: {
        "valid": True, "code": "valid", "label": "电子 > 手机 > 智能手机",
    }
    try:
        result2 = ai_matcher._validate_ai_payload(
            raw2,
            session=None,
            candidate_pairs={(17028741, 92851)},
            category_by_pair={(17028741, 92851): {"path": "电子 > 手机 > 智能手机"}},
            model="mock",
            layer="ai_text",
        )
    finally:
        cs.validate_category_pair = orig
    assert result2["matched"] is True
    assert result2["label"] == "电子 > 手机 > 智能手机"
    assert "模型自报" not in result2["label"]


def test_ai_call_routes_through_ai_service_text_and_vision(monkeypatch):
    from erp.shared import ai_service

    calls = []

    def fake_generate(content_type, text, params=None):
        calls.append((content_type, text, params))
        return '{"matched": false}'

    monkeypatch.setattr(ai_matcher, "_text_config", lambda: {
        "api_key": "test-key", "base_url": "http://mock.local/v1", "model": "text-model",
    })
    monkeypatch.setattr(ai_matcher, "_vision_config", lambda: {
        "api_key": "test-key", "base_url": "http://mock.local/v1", "model": "vision-model",
    })
    monkeypatch.setattr(ai_service, "generate", fake_generate)

    out = ai_matcher._call_ai_api(
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "user"}],
        purpose="text",
    )
    assert json.loads(out)["matched"] is False
    assert calls[0][0] == "category_match"
    assert calls[0][2]["purpose"] == "text"
    assert calls[0][2]["system_prompt"] == "sys"
    assert calls[0][2]["user_prompt"] == "user"
    assert calls[0][2]["json_object"] is True
    assert calls[0][2]["prompt_version"] == ai_matcher.PROMPT_VERSION

    ai_matcher._call_ai_api(
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "user"}],
        purpose="vision",
        image_urls=["https://img.example/1.jpg", "https://img.example/2.jpg"],
    )
    assert calls[1][2]["purpose"] == "vision"
    assert calls[1][2]["image_urls"] == ["https://img.example/1.jpg", "https://img.example/2.jpg"]
    assert calls[1][2]["max_images"] == ai_matcher.MAX_VISION_IMAGES


# ---------------------------------------------------------------------------
# 自动触发：导入（collect_product）/ selection enqueue / 状态 API
# ---------------------------------------------------------------------------


def test_import_collect_product_enqueues_sync_job_without_blocking(api_client, db_session):
    _seed_phone_tree(db_session)
    db_session.commit()

    created = api_client.post("/api/products/collect", json={
        "title": "采集触发同步",
        "platform": "ozon",
        "originalUrl": "https://www.ozon.ru/product/trigger-1",
        "categoryPath": "Детские товары / Игрушки / AUKKA",
        "category": "儿童用品/玩具",
        "brand": "AUKKA",
    }).json()
    assert created["id"]
    jobs = api_client.get("/api/catalog/category-sync/jobs").json()
    assert jobs["list"], jobs
    latest = jobs["list"][0]
    assert latest["trigger"] == "import"
    assert any(item["productId"] == created["id"] for item in latest.get("items", []) if isinstance(latest.get("items"), list)) or jobs["status"]["syncing"] is True


def test_category_sync_status_rematch_entry_and_overview(api_client, db_session):
    _seed_phone_tree(db_session)
    p = _make_product(
        db_session, "p_rematch",
        category="未知来源REM",
        categoryMatch={"matched": False, "syncState": "failed", "errorCode": "rate_limited", "retryable": True, "reason": "限流"},
    )
    db_session.commit()

    # 冷却中的失败商品手动“重新匹配失败”应强制入队
    res = api_client.post("/api/catalog/category-sync/rematch", json={"scope": "failed"}).json()
    assert res["created"] is True and res["started"] is True
    assert res["jobId"]
    status = api_client.get("/api/catalog/category-sync/status").json()
    assert status["syncing"] is True
    assert status["activeJob"]["id"] == res["jobId"]
    assert status["counts"]["total"] >= 1


# ---------------------------------------------------------------------------
# 迁移 0046 升级/降级/再升级
# ---------------------------------------------------------------------------


def _revision(name: str):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_category_sync_migration_0046_upgrade_downgrade_roundtrip():
    revision = _revision("0046_catalog_category_sync")
    assert revision.revision == "0046_catalog_category_sync"
    assert revision.down_revision == "0045_catalog_rich_templates"

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE category_mappings ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, cache_key VARCHAR(16) UNIQUE, "
            "source_category TEXT, title TEXT, description_category_id INTEGER, "
            "type_id INTEGER, label TEXT, confidence VARCHAR(16), matched INTEGER, "
            "manual INTEGER, hit_count INTEGER, created_at DATETIME, updated_at DATETIME)"
        )
        conn.exec_driver_sql(
            "INSERT INTO category_mappings(cache_key, source_category, title, description_category_id, "
            "type_id, label, confidence, matched, manual, hit_count) "
            "VALUES ('legacy-key', '旧来源', '', 17028973, 92811, '旧标签', 'high', 1, 0, 0)"
        )
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        revision.upgrade()
        tables = set(inspect(conn).get_table_names())
        assert {"catalog_category_sync_jobs", "catalog_category_sync_job_items"}.issubset(tables)
        mapping_cols = {c["name"]: c for c in inspect(conn).get_columns("category_mappings")}
        assert {"cache_version", "trusted", "source_platform", "layer"}.issubset(mapping_cols)
        row = conn.exec_driver_sql(
            "SELECT cache_version, trusted, source_platform, layer FROM category_mappings WHERE cache_key='legacy-key'"
        ).one()
        assert row == ("legacy", 0, "", "")

        job_cols = {c["name"] for c in inspect(conn).get_columns("catalog_category_sync_jobs")}
        assert {"status", "trigger", "total_count", "processed_count", "matched_count",
                "needs_review_count", "failed_count", "skipped_count", "locked_count",
                "ai_calls", "options", "created_at", "finished_at"}.issubset(job_cols)
        item_cols = {c["name"] for c in inspect(conn).get_columns("catalog_category_sync_job_items")}
        assert {"job_id", "product_id", "status", "layer", "description_category_id",
                "type_id", "confidence", "reason", "model", "prompt_version", "attempts",
                "last_error", "error_code", "retryable", "candidates"}.issubset(item_cols)
        item_indexes = {i["name"]: i["column_names"] for i in inspect(conn).get_indexes("catalog_category_sync_job_items")}
        assert item_indexes["ix_catalog_category_sync_job_items_job"] == ["job_id", "position"]
        assert item_indexes["ix_catalog_category_sync_job_items_product"] == ["product_id", "status"]

        revision.downgrade()
        tables = set(inspect(conn).get_table_names())
        assert "catalog_category_sync_jobs" not in tables
        assert "catalog_category_sync_job_items" not in tables
        mapping_cols = {c["name"] for c in inspect(conn).get_columns("category_mappings")}
        assert not ({"cache_version", "trusted", "source_platform", "layer"} & mapping_cols)
        # 旧数据行保留
        assert conn.exec_driver_sql("SELECT count(*) FROM category_mappings").scalar() == 1

        revision.upgrade()
        assert {"catalog_category_sync_jobs", "catalog_category_sync_job_items"}.issubset(
            set(inspect(conn).get_table_names())
        )


def test_category_sync_migration_0046_single_head():
    versions_dir = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    revisions = {}
    for path in versions_dir.glob("*.py"):
        module = _revision(path.stem)
        revisions[module.revision] = module.down_revision
    assert revisions["0046_catalog_category_sync"] == "0045_catalog_rich_templates"
    referenced = set(revisions.values()) - {None}
    heads = [rev for rev in revisions if rev not in referenced]
    assert revisions["0047_store_templates"] == "0046_catalog_category_sync"
    assert revisions["0048_publish_listing_snapshot"] == "0047_store_templates"
    assert revisions["0049_offer_reservations"] == "0048_publish_listing_snapshot"
    assert heads == ["0050_offer_reservation_claims"]


def test_selection_assets_to_catalog_triggers_category_sync(db_session, monkeypatch):
    from erp.modules.selection.models import SelectionAsset

    asset = SelectionAsset(
        id="sel_aukka_1", platform="ozon", competitor_sku="SKU-SEL-AUKKA",
        title="Поп-ит антистресс", category="儿童用品/玩具",
        product_url="https://www.ozon.ru/product/aukka-1",
        image_url="https://img.example/aukka.jpg",
        observed_at=datetime.now(),
    )
    db_session.add(asset)
    db_session.flush()

    result = selection_service.assets_to_catalog(
        db_session,
        ["sel_aukka_1"],
        enrich=False,
        enriched_by_sku={
            "SKU-SEL-AUKKA": {
                "status": "success",
                "images": ["https://img.example/aukka.jpg"],
                "description": "описание товара",
                "categoryPath": AUKKA_PATH,
                "title": "Поп-ит антистресс",
            }
        },
    )
    assert result["converted"] == 1, result
    product_id = result["products"][0]["productId"]
    product = catalog_service.find_by_id(db_session, product_id)
    assert product["category"] == "儿童用品/玩具"
    assert "AUKKA" not in product["categoryPath"]
    assert "AUKKA" in product["categorySourceRaw"]
    assert product["categoryTrusted"] == "儿童用品/玩具"
    assert result.get("categorySyncJobId")
    job = category_sync_jobs.get_job(result["categorySyncJobId"], include_items=True)
    assert job is not None and job["trigger"] in ("import", "selection")
    assert any(item["productId"] == product_id for item in job["items"])


def test_ensure_job_concurrent_calls_create_only_one_job(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from erp.core import database as core_database
    from erp.core.database import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'ccs_concurrent.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def scoped():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(core_database, "session_scope", scoped)
    with scoped() as session:
        catalog_service.create_product(session, {
            "id": "p_concurrent", "title": "并发商品", "platform": "ozon",
            "category": "电子 > 手机 > 智能手机", "images": [],
        })
    category_sync_jobs.reset_registry_for_tests()

    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(category_sync_jobs.ensure_job(
                trigger="collect_page", product_ids=["p_concurrent"], force=False, spawn=False
            ))
        except Exception as exc:  # pragma: no cover - 仅失败时用于断言
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, errors
    assert len(results) == 2
    job_ids = {r["jobId"] for r in results}
    assert len(job_ids) == 1 and next(iter(job_ids))
    assert sorted(r["created"] for r in results) == [False, True]

    with scoped() as session:
        jobs = category_sync_jobs.list_jobs(limit=10)
        assert len(jobs) == 1
        assert jobs[0]["id"] == results[0]["jobId"]
        detail = category_sync_jobs.get_job(jobs[0]["id"], include_items=True)
        assert len(detail["items"]) == 1
        assert detail["items"][0]["productId"] == "p_concurrent"
