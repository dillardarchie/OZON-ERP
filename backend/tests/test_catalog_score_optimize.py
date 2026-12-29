"""采集箱评分缺口一键优化（Plan B 阶段2）测试：缺口映射 / dryRun / 预计增益 / recheck / 边界。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from erp.modules.catalog import (
    content_score,
    enrichment_jobs,
    enrichment_rich,
    enrichment_service,
    score_optimize,
)
from erp.modules.catalog import service as catalog_service
from erp.modules.rich_content import service as rich_content_service
from erp.modules.catalog.models import CatalogEnrichmentJob, CatalogEnrichmentJobItem, Product
from erp.modules.category.models import AttributeDictionaryValue, CategoryAttribute

DESC_CAT_ID = 17028973
TYPE_ID = 972055032
LONG_DESC = (
    "Мягкая антистресс игрушка из металла с черным покрытием. Подходит для снятия стресса "
    "и развития мелкой моторики. Компактный размер удобно носить с собой каждый день."
)
VERY_LONG_DESC = " ".join([LONG_DESC] * 4)


def _seed_category(session):
    attrs = [
        (85, "Бренд", "品牌", 1, 0, 0, 28732849, 0),
        (8229, "Тип", "类型", 1, 0, 0, 1960, 1),
        (22576, "Вид антистресс-игрушки", "抗压玩具类型", 0, 0, 0, 124412635, 1),
        (4975, "Материал", "材料", 0, 1, 0, 1503, 3),
        (10096, "Цвет товара", "商品颜色", 0, 1, 1, 1494, 0),
        (10097, "Название цвета", "颜色名称", 0, 0, 1, 0, 0),
        (7188, "Количество элементов, шт", "元件数量，个", 0, 0, 0, 0, 0),
        (4389, "Страна-изготовитель", "原产国", 0, 1, 0, 1935, 1),
        (4191, "Аннотация", "简介", 0, 0, 0, 0, 0),
        (9048, "Название модели", "型号名称", 0, 0, 0, 0, 0),
    ]
    for attr_id, name, name_zh, required, collection, aspect, dict_id, max_count in attrs:
        session.add(CategoryAttribute(
            description_category_id=DESC_CAT_ID,
            type_id=TYPE_ID,
            attribute_id=attr_id,
            name=name,
            name_zh=name_zh,
            name_ru=name,
            attr_type="Integer" if attr_id == 7188 else "String",
            is_required=required,
            is_collection=collection,
            is_aspect=aspect,
            dictionary_id=dict_id,
            max_value_count=max_count,
        ))
    for dict_id, attr_id, value_id, value in [
        (28732849, 85, 126745801, "NoName"),
        (28732849, 85, 126745802, "OtherBrand"),
        (1960, 8229, 92811, "Игрушка-антистресс"),
        (124412635, 22576, 971890856, "Пенспиннинг"),
        (1503, 4975, 61936, "Металл"),
        (1494, 10096, 61574, "черный"),
        (1935, 4389, 90296, "Китай"),
    ]:
        session.add(AttributeDictionaryValue(
            dictionary_id=dict_id,
            attribute_id=attr_id,
            description_category_id=DESC_CAT_ID,
            type_id=TYPE_ID,
            value_id=value_id,
            value=value,
            value_zh=value,
            value_ru=value,
        ))
    session.flush()


def _create_product(session, product_id: str, **overrides):
    data = {
        "id": product_id,
        "title": "Антистресс игрушка EDC",
        "platform": "ozon",
        "price": 100,
        "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
        "description": LONG_DESC,
        "descriptionCategoryId": DESC_CAT_ID,
        "typeId": TYPE_ID,
        "attributes": [],
        "characteristics": [],
        "brand": "",
        "status": "unpublished",
    }
    data.update(overrides)
    product = catalog_service.create_product(session, data)
    session.flush()
    return product


def _job_count(session) -> int:
    return len(list(session.scalars(select(CatalogEnrichmentJob))))


def _job_item_count(session) -> int:
    return len(list(session.scalars(select(CatalogEnrichmentJobItem))))


@pytest.fixture(autouse=True)
def _clean_jobs():
    enrichment_jobs.reset_registry_for_tests()
    yield
    enrichment_jobs.reset_registry_for_tests()


def _patch_no_ai(monkeypatch):
    def _raise(*args, **kwargs):
        raise AssertionError("dryRun 不应调用 AI")
    monkeypatch.setattr(enrichment_service.ai_service, "generate", _raise)
    monkeypatch.setattr(enrichment_service, "_generate_rich_suggestion", _raise)
    monkeypatch.setattr(enrichment_rich, "select_collector_images", _raise)


def test_plan_dry_run_maps_gaps_without_ai_or_writes(db_session, api_client, monkeypatch):
    _seed_category(db_session)
    _create_product(
        db_session,
        "p_short",
        description="Коротко",
        characteristics=[{"title": "Материал", "value": "Металл"}],
    )
    _patch_no_ai(monkeypatch)
    jobs_before = _job_count(db_session)
    product_before = catalog_service.find_by_id(db_session, "p_short")
    card = content_score.score_product(product_before, session=db_session, schema_cache={}, include_status=False)
    actionable = [
        gap for gap in card["gaps"]
        if gap.get("auto") and not gap.get("blocked")
        and gap.get("action") in score_optimize.GAP_ACTION_MAP
        and float(gap.get("deltaPoints") or 0) > 0
    ]
    expected_gain = round(sum(float(gap["deltaPoints"]) for gap in actionable), 1)
    assert {"ai_write_description", "attribute_suggest"}.issubset({gap["action"] for gap in actionable})

    plan = score_optimize.plan_products(db_session, ["p_short"])
    assert plan["dryRun"] is True and plan["started"] is False and plan["jobId"] is None
    assert plan["officialScoring"] is False
    assert "非 Ozon 官方评分" in plan["note"]
    assert plan["total"] == 1 and plan["runnable"] == 1 and plan["skippedCount"] == 0
    assert plan["expectedGain"] == expected_gain
    item = plan["items"][0]
    assert item["skipped"] is False
    assert item["actions"] == ["extend_description", "fill_attributes"]
    assert item["scoreBefore"] == card["score"]
    assert item["plannedGain"] == expected_gain
    assert item["scoreAfterEstimate"] == round(min(100.0, card["score"] + expected_gain), 1)
    assert item["itemOptions"]["optimizeDescription"] is True
    assert item["itemOptions"]["optimizeAttributes"] is True
    assert item["itemOptions"]["allowRichContent"] is False
    assert item["itemOptions"]["allowRewriteTitle"] is False
    # 媒体类缺口保持阻断、不作为自动动作
    blocked_reasons = {gap["id"]: gap["reason"] for gap in item["blocked"]}
    assert blocked_reasons["media.images"] == "图片/视频生成待接入影策"

    # 无任务行、无商品变更
    db_session.expire_all()
    assert _job_count(db_session) == jobs_before == 0
    assert _job_item_count(db_session) == 0
    assert catalog_service.find_by_id(db_session, "p_short")["description"] == "Коротко"

    # API dryRun 同样只读
    resp = api_client.post("/api/catalog/score-optimize", json={"productIds": ["p_short"], "dryRun": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["dryRun"] is True and body["started"] is False
    assert body["officialScoring"] is False
    assert body["expectedGain"] == expected_gain
    assert body["items"][0]["actions"] == ["extend_description", "fill_attributes"]
    assert _job_count(db_session) == 0


def test_plan_modules_filter_limits_actions_and_marks_unselected(db_session):
    _seed_category(db_session)
    _create_product(db_session, "p_mod", description="Коротко", characteristics=[{"title": "Материал", "value": "Металл"}])
    full = score_optimize.plan_products(db_session, ["p_mod"])
    full_item = full["items"][0]
    attr_delta = next(
        row["deltaPoints"] for row in full_item["actionDetails"] if row["kind"] == "fill_attributes"
    )
    filtered = score_optimize.plan_products(db_session, ["p_mod"], modules=["other_attributes"])
    item = filtered["items"][0]
    assert item["actions"] == ["fill_attributes"]
    assert filtered["expectedGain"] == attr_delta < full["expectedGain"]
    assert item["plannedGain"] == attr_delta
    desc_blocked = next(gap for gap in item["blocked"] if gap["id"] == "text.description")
    assert desc_blocked["reason"] == "未选择该优化模块"


def test_score_optimize_job_run_recheck_refresh_before_and_after_apply(db_session, api_client, monkeypatch):
    _seed_category(db_session)
    _create_product(
        db_session,
        "p_job",
        characteristics=[{"title": "Материал", "value": "Металл"}],
        attributes=[{"id": 9048, "value": "AI-1", "values": [{"value": "AI-1"}]}],
    )
    _create_product(
        db_session,
        "p_job_skip",
        platform="1688",
        description=VERY_LONG_DESC,
        images=[f"https://cdn.example/{i}.jpg" for i in range(8)],
        descriptionCategoryId=0,
        typeId=0,
    )
    _patch_no_ai(monkeypatch)
    monkeypatch.setattr(
        enrichment_jobs,
        "spawn_job_thread",
        lambda job_id: enrichment_jobs.run_job(job_id),
    )

    dry = score_optimize.plan_products(db_session, ["p_job", "p_job_skip"])
    assert dry["runnable"] == 1 and dry["skippedCount"] == 1
    assert dry["expectedGain"] == 7.5
    by_pid = {item["productId"]: item for item in dry["items"]}
    assert by_pid["p_job"]["actions"] == ["fill_attributes"]
    assert by_pid["p_job"]["scoreBefore"] == 29.5
    assert by_pid["p_job"]["scoreAfterEstimate"] == 37.0
    assert by_pid["p_job_skip"]["skipped"] is True
    assert by_pid["p_job_skip"]["actions"] == []

    created = api_client.post(
        "/api/catalog/score-optimize",
        json={"productIds": ["p_job", "p_job_skip"], "dryRun": False, "options": {"allowAi": False}},
    )
    assert created.status_code == 200
    body = created.json()
    assert body["dryRun"] is False and body["started"] is True
    assert body["jobId"].startswith("enr_")
    assert body["recheck"]["endpoint"] == f"/api/catalog/enrichment/jobs/{body['jobId']}/recheck"
    assert body["recheck"]["productIds"] == ["p_job"]
    job_id = body["jobId"]

    job = api_client.get(f"/api/catalog/enrichment/jobs/{job_id}").json()
    assert job["persistence"] == "db"
    assert job["mode"] == "score_optimize"
    assert job["status"] == "completed"
    assert job["summary"]["success"] == 1 and job["summary"]["skipped"] == 1
    job_by_pid = {item["productId"]: item for item in job["items"]}
    run_item = job_by_pid["p_job"]
    assert run_item["status"] == "success"
    assert run_item["actions"] == ["fill_attributes"]
    assert run_item["itemOptions"]["allowAi"] is False
    assert run_item["itemOptions"]["optimizeAttributes"] is True
    assert run_item["scoreBefore"] == 29.5
    # 建议含 P0-5 默认值（85/8229/4389）+ 材料：5/9=55.6% -> 15；29.5+15=44.5
    assert run_item["scoreAfterEstimate"] == 44.5
    assert run_item["estimatedGain"] == 15.0
    material = next(s for s in run_item["suggestions"] if s["key"] == "attribute:4975")
    assert material["value"] == [{"dictionary_value_id": 61936, "value": "Металл"}]
    skip_item = job_by_pid["p_job_skip"]
    assert skip_item["status"] == "skipped"
    assert skip_item["reason"]
    assert skip_item["actions"] == []

    # recheck（应用前）：刷新 scoreBefore/AfterEstimate，保持基线，预计 +15
    recheck_before = api_client.post(f"/api/catalog/enrichment/jobs/{job_id}/recheck")
    assert recheck_before.status_code == 200
    rb = recheck_before.json()
    assert rb["officialScoring"] is False and "非 Ozon 官方评分" in rb["note"]
    rb_items = {row["productId"]: row for row in rb["items"]}
    row = rb_items["p_job"]
    assert row["status"] == "success"
    assert row["before"] == 29.5 and row["current"] == 29.5
    assert row["after"] == 44.5 and row["delta"] == 15.0
    assert row["changed"] is False
    assert row["scoreBefore"] == 29.5 and row["scoreAfterEstimate"] == 44.5
    assert row["estimatedGain"] == 15.0
    assert row["byModule"] == {"other_attributes": 15.0}
    skipped_row = rb_items["p_job_skip"]
    assert skipped_row["delta"] == 0.0 and skipped_row["changed"] is False
    assert skipped_row["scoreAfterEstimate"] == skipped_row["before"]

    # 应用选中建议后商品真实分数变化；recheck 保留基线并标记 changed
    applied = api_client.post(
        "/api/catalog/enrichment/apply",
        json={
            "items": [{
                "productId": "p_job",
                "baseHash": run_item["baseHash"],
                "selections": [{"key": "attribute:4975", "value": material["value"]}],
            }],
        },
    )
    assert applied.status_code == 200
    apply_result = applied.json()["results"][0]
    assert apply_result["ok"] is True
    assert apply_result["scoreBefore"] == 29.5 and apply_result["scoreAfter"] == 37.0

    recheck_after = api_client.post(
        f"/api/catalog/enrichment/jobs/{job_id}/recheck",
        json={"before": {"p_job": 29.5}},
    )
    assert recheck_after.status_code == 200
    after_row = {r["productId"]: r for r in recheck_after.json()["items"]}["p_job"]
    assert after_row["before"] == 29.5
    assert after_row["current"] == 37.0
    assert after_row["after"] == 44.5
    assert after_row["delta"] == 15.0
    assert after_row["changed"] is True
    assert after_row["estimatedGain"] == 15.0
    # 刷新结果写回持久化 job item
    db_session.expire_all()
    stored_item = db_session.scalar(
        select(CatalogEnrichmentJobItem).where(
            CatalogEnrichmentJobItem.job_id == job_id,
            CatalogEnrichmentJobItem.product_id == "p_job",
        )
    )
    assert stored_item.score_before == 29.5
    assert stored_item.score_after_estimate == 44.5
    assert stored_item.estimated_gain == 15.0


def test_plan_edge_cases_non_ozon_plain_description_valid_rich_and_empty(db_session, api_client):
    _seed_category(db_session)
    _create_product(
        db_session, "p_non_ozon", platform="1688", description=VERY_LONG_DESC,
        images=[f"https://cdn.example/{i}.jpg" for i in range(8)],
        descriptionCategoryId=0, typeId=0,
    )
    _create_product(
        db_session, "p_plain", description=VERY_LONG_DESC,
        images=[f"https://cdn.example/{i}.jpg" for i in range(8)],
        descriptionCategoryId=0, typeId=0,
        contentEvidence={"mode": "plain_description"},
    )
    valid_doc = rich_content_service.build_paired_rich_content(
        [{"title": "Описание", "text": "Мягкая антистресс игрушка из металла."}], [],
        meta={"layout": "text"},
    )
    _create_product(
        db_session, "p_rich", description=VERY_LONG_DESC,
        images=[f"https://cdn.example/{i}.jpg" for i in range(8)],
        descriptionCategoryId=0, typeId=0,
    )
    catalog_service.update_product(
        db_session, "p_rich",
        {"richContent": valid_doc, "contentEvidence": {"mode": "rich_content"}},
        restrict=False,
    )
    db_session.flush()

    plan = score_optimize.plan_products(db_session, ["p_non_ozon", "p_plain", "p_rich"])
    assert plan["runnable"] == 0 and plan["expectedGain"] == 0
    assert "阻断" in plan["reason"] or "人工" in plan["reason"]
    by_pid = {item["productId"]: item for item in plan["items"]}
    non_ozon = by_pid["p_non_ozon"]
    assert non_ozon["skipped"] is True and non_ozon["actions"] == []
    rich_block = next(g for g in non_ozon["blocked"] if g["action"] == "rich_text_builder")
    assert "仅 Ozon 商品支持富内容生成" in rich_block["reason"]

    plain = by_pid["p_plain"]
    assert plain["skipped"] is True and plain["actions"] == []
    plain_block = next(g for g in plain["blocked"] if g["action"] == "rich_text_builder")
    assert "纯文本描述" in plain_block["reason"]

    rich = by_pid["p_rich"]
    assert rich["skipped"] is True and rich["actions"] == []
    assert all(g["action"] != "rich_text_builder" for g in rich["blocked"])
    # 已有有效富内容：已计入评分，未被列为可优化富内容缺口
    assert rich["scoreBefore"] > 0
    assert rich["scoreAfterEstimate"] == rich["scoreBefore"]
    assert rich["plannedGain"] == 0

    # 无可执行缺口时 dryRun=false 不创建任务，并明确给出原因
    jobs_before = _job_count(db_session)
    resp = api_client.post(
        "/api/catalog/score-optimize",
        json={"productIds": ["p_non_ozon", "p_plain", "p_rich"], "dryRun": False},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["started"] is False and body["jobId"] is None
    assert body["reason"]
    assert _job_count(db_session) == jobs_before

    empty = api_client.post("/api/catalog/score-optimize", json={"productIds": ["p_missing"], "dryRun": True})
    assert empty.status_code == 200
    empty_body = empty.json()
    assert empty_body["total"] == 0 and empty_body["runnable"] == 0
    assert empty_body["missingIds"] == ["p_missing"]
    assert "未找到" in empty_body["reason"]

    bad = api_client.post("/api/catalog/score-optimize", json={"productIds": [], "dryRun": True})
    assert bad.status_code == 400
    too_many = api_client.post(
        "/api/catalog/score-optimize",
        json={"productIds": [f"p_{i}" for i in range(enrichment_jobs.MAX_JOB_ITEMS + 1)], "dryRun": True},
    )
    assert too_many.status_code == 400


def test_recheck_errors_not_found_and_active_job(db_session, api_client):
    missing = api_client.post("/api/catalog/enrichment/jobs/enr_unknown/recheck")
    assert missing.status_code == 404
    now = enrichment_jobs._now()
    db_session.add(CatalogEnrichmentJob(
        id="enr_recheck_pending", status="pending", mode="score_optimize", options={},
        enrich_version="collect-enrich/v1", preview_version="collect-content-score/v1",
        expected_gain=0.0, note="", created_at=now, updated_at=now,
    ))
    db_session.add(CatalogEnrichmentJobItem(
        job_id="enr_recheck_pending", position=0, product_id="p_x",
        status="pending", actions=[], suggestions=[], notes=[],
    ))
    db_session.add(CatalogEnrichmentJob(
        id="enr_recheck_stale", status="running", mode="score_optimize", options={},
        enrich_version="collect-enrich/v1", preview_version="collect-content-score/v1",
        expected_gain=0.0, note="", created_at=now, updated_at=now,
    ))
    db_session.add(CatalogEnrichmentJobItem(
        job_id="enr_recheck_stale", position=0, product_id="p_x",
        status="running", actions=[], suggestions=[], notes=[],
    ))
    db_session.commit()
    # 本进程正在执行的任务：409 拒绝
    enrichment_jobs._ACTIVE_IDS.add("enr_recheck_pending")
    try:
        active = api_client.post("/api/catalog/enrichment/jobs/enr_recheck_pending/recheck")
        assert active.status_code == 409
    finally:
        enrichment_jobs._ACTIVE_IDS.discard("enr_recheck_pending")
    # 服务重启遗留的运行中状态：首次访问核对为中断后允许复核
    stale = api_client.post("/api/catalog/enrichment/jobs/enr_recheck_stale/recheck")
    assert stale.status_code == 200
    assert api_client.get("/api/catalog/enrichment/jobs/enr_recheck_stale").json()["status"] == "interrupted"
