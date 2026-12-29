"""采集箱统一 AI 丰富信息入口（dryRun 预估 + 显式选项 + 副内容替换选项）测试。

不联网、不调用真实付费 AI、不写生产库：AI/图片下载全部 monkeypatch。
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from erp.modules.catalog import (
    enrichment_jobs,
    enrichment_rich,
    enrichment_service,
    score_optimize,
    service as catalog_service,
)
from erp.modules.catalog.models import CatalogEnrichmentJob
from erp.modules.online_products.models import OnlineProduct
from erp.modules.rich_content import service as rich_content_service

LONG_DESC = (
    "Мягкая антистресс игрушка из металла с черным покрытием. Подходит для снятия стресса "
    "и развития мелкой моторики. Компактный размер удобно носить с собой каждый день."
)
VERY_LONG_DESC = " ".join([LONG_DESC] * 4)
assert 101 <= len(LONG_DESC) <= 500
assert len(VERY_LONG_DESC) > 500


def _valid_text_doc(title: str = "Описание", text: str = "Мягкая антистресс игрушка из металла.") -> dict:
    return rich_content_service.build_paired_rich_content(
        [{"title": title, "text": text}], [], meta={"layout": "text"}
    )


def _create_product(session, product_id: str, **overrides):
    data = {
        "id": product_id,
        "title": "Антистресс игрушка EDC",
        "platform": "ozon",
        "price": 100,
        "images": [],
        "description": LONG_DESC,
        "descriptionCategoryId": 0,
        "typeId": 0,
        "attributes": [],
        "characteristics": [],
        "brand": "",
        "status": "unpublished",
    }
    data.update(overrides)
    product = catalog_service.create_product(session, data)
    session.flush()
    return product


def _create_with_valid_rich(session, product_id: str, **overrides):
    _create_product(session, product_id, description=VERY_LONG_DESC, **overrides)
    valid_doc = _valid_text_doc()
    catalog_service.update_product(
        session,
        product_id,
        {"richContent": valid_doc, "contentEvidence": {"mode": "rich_content"}},
        restrict=False,
    )
    session.flush()
    return valid_doc


def _patch_models(monkeypatch):
    status = {
        "text": {
            "provider": "default", "resolved_provider": "fixture-text",
            "model": "text-fixture", "enabled": True, "has_key": True,
        },
        "vision": {
            "provider": "fixture", "resolved_provider": "fixture-vision",
            "model": "vision-fixture", "enabled": True, "has_key": True,
        },
    }
    monkeypatch.setattr(enrichment_service, "_rich_model_status", lambda: status)


def _patch_generate(monkeypatch, *, fail_first: bool = False):
    calls: list[dict] = []
    rich_calls = 0

    def fake_generate(content_type, raw, params=None):
        request = json.loads(raw)
        calls.append(request)
        outputs = request.get("outputs") or {}
        if outputs.get("rich_blocks"):
            nonlocal rich_calls
            rich_calls += 1
            if fail_first and rich_calls == 1:
                raise RuntimeError("rich down")
            attached = request.get("product_info", {}).get("attached_images") or []
            if attached:
                blocks = [
                    {
                        "image_id": row["image_id"],
                        "title": f"Блок {i + 1}",
                        "text": "Мягкая антистресс игрушка из металла с черным покрытием.",
                        "fact_ids": ["title"],
                    }
                    for i, row in enumerate(attached)
                ]
            else:
                blocks = [{
                    "title": "Материал и форма",
                    "text": "Мягкая антистресс игрушка из металла с черным покрытием.",
                    "fact_ids": ["title"],
                }]
            return json.dumps({"rich_blocks": blocks}, ensure_ascii=False)
        return json.dumps({"title": "Антистресс игрушка EDC", "description": LONG_DESC}, ensure_ascii=False)

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    return calls


def _patch_no_ai(monkeypatch):
    def _raise(*args, **kwargs):
        raise AssertionError("dryRun 不应调用 AI")

    monkeypatch.setattr(enrichment_service.ai_service, "generate", _raise)
    monkeypatch.setattr(enrichment_service, "_generate_rich_suggestion", _raise)
    monkeypatch.setattr(enrichment_rich, "select_collector_images", _raise)


def _rich_suggestion(result):
    return next((s for s in result["suggestions"] if s.get("key") == "richContent"), None)


def _job_count(session) -> int:
    return len(list(session.scalars(select(CatalogEnrichmentJob))))


@pytest.fixture(autouse=True)
def _clean_jobs():
    enrichment_jobs.reset_registry_for_tests()
    yield
    enrichment_jobs.reset_registry_for_tests()


# ============================================================================
# 1. 统一 dryRun 计划：显式选项不被“无评分缺口/跳过”忽略
# ============================================================================


def test_score_plan_honors_explicit_rich_and_rewrite_options(db_session, api_client, monkeypatch):
    _create_product(db_session, "p_mid", description=LONG_DESC)
    _create_product(db_session, "p_long", description=VERY_LONG_DESC)
    _create_with_valid_rich(db_session, "p_valid_rich")
    _patch_no_ai(monkeypatch)

    base = score_optimize.plan_products(db_session, ["p_mid"])
    assert base["runnable"] == 0 and base["items"][0]["actions"] == []
    assert base["expectedGain"] == 0

    # 显式勾选“生成富内容”：即使无评分缺口也按用户选择可生成（+0 分）
    rich_on = score_optimize.plan_products(
        db_session, ["p_mid"], options={"allowRichContent": True}
    )
    mid = rich_on["items"][0]
    assert rich_on["runnable"] == 1 and mid["skipped"] is False
    assert mid["actions"] == ["generate_rich_content"]
    assert mid["plannedGain"] == 0 and mid["scoreAfterEstimate"] == mid["scoreBefore"]
    assert mid["itemOptions"]["allowRichContent"] is True
    assert mid["itemOptions"]["allowReplaceRichContent"] is False

    # 显式允许改写标题/描述：无评分缺口也生成对应动作
    rewrite = score_optimize.plan_products(
        db_session,
        ["p_mid"],
        options={"allowRewriteTitle": True, "allowRewriteDescription": True},
    )
    rewrite_item = rewrite["items"][0]
    assert rewrite_item["skipped"] is False
    assert rewrite_item["actions"] == ["rewrite_title", "rewrite_description"]
    assert rewrite_item["itemOptions"]["optimizeTitle"] is True
    assert rewrite_item["itemOptions"]["allowRewriteTitle"] is True
    assert rewrite_item["itemOptions"]["optimizeDescription"] is True
    assert rewrite_item["itemOptions"]["allowRewriteDescription"] is True

    # 显式关闭富内容：原本的富内容评分缺口不再计入可执行动作/预计增益
    long_base = score_optimize.plan_products(db_session, ["p_long"])
    assert long_base["runnable"] == 1 and "add_rich_content" in long_base["items"][0]["actions"]
    assert long_base["expectedGain"] > 0
    rich_off = score_optimize.plan_products(
        db_session, ["p_long"], options={"allowRichContent": False}
    )
    off_item = rich_off["items"][0]
    assert rich_off["runnable"] == 0 and off_item["skipped"] is True
    assert rich_off["expectedGain"] == 0
    assert any(
        "已关闭富内容生成（allowRichContent=false）" in gap["reason"]
        for gap in off_item["blocked"]
    )

    # 已有有效富内容：默认保留；显式“替换已有副内容”才可生成新草稿
    valid_base = score_optimize.plan_products(db_session, ["p_valid_rich"])
    assert valid_base["runnable"] == 0
    valid_keep = score_optimize.plan_products(
        db_session, ["p_valid_rich"], options={"allowRichContent": True}
    )
    keep_item = valid_keep["items"][0]
    assert valid_keep["runnable"] == 0 and keep_item["skipped"] is True
    assert any(
        "已有有效富内容，默认保留不覆盖" in gap["reason"] and "已有副内容也替换" in gap["reason"]
        for gap in keep_item["blocked"]
    )
    valid_replace = score_optimize.plan_products(
        db_session,
        ["p_valid_rich"],
        options={"allowRichContent": True, "allowReplaceRichContent": True},
    )
    replace_item = valid_replace["items"][0]
    assert valid_replace["runnable"] == 1 and replace_item["skipped"] is False
    assert replace_item["actions"] == ["replace_rich_content"]
    assert replace_item["plannedGain"] == 0
    assert replace_item["itemOptions"]["allowRichContent"] is True
    assert replace_item["itemOptions"]["allowReplaceRichContent"] is True

    # dryRun 全程不建任务、不改商品
    db_session.expire_all()
    assert _job_count(db_session) == 0
    assert catalog_service.find_by_id(db_session, "p_valid_rich")["richContent"]

    # HTTP dryRun 透传显式选项
    resp = api_client.post(
        "/api/catalog/score-optimize",
        json={
            "productIds": ["p_valid_rich"],
            "dryRun": True,
            "options": {"allowRichContent": True, "allowReplaceRichContent": True},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["runnable"] == 1
    assert body["items"][0]["actions"] == ["replace_rich_content"]
    assert body["items"][0]["itemOptions"]["allowReplaceRichContent"] is True


def test_score_optimize_job_explicit_options_not_skipped_and_no_auto_apply(
    db_session, api_client, monkeypatch
):
    _create_with_valid_rich(db_session, "p_valid_job")
    _patch_models(monkeypatch)
    _patch_generate(monkeypatch)
    monkeypatch.setattr(
        enrichment_jobs, "spawn_job_thread", lambda job_id: enrichment_jobs.run_job(job_id)
    )

    resp = api_client.post(
        "/api/catalog/score-optimize",
        json={
            "productIds": ["p_valid_job"],
            "dryRun": False,
            "options": {"allowRichContent": True, "allowReplaceRichContent": True},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["started"] is True and body["jobId"]
    job = api_client.get(f"/api/catalog/enrichment/jobs/{body['jobId']}").json()
    assert job["options"]["allowRichContent"] is True
    assert job["options"]["allowReplaceRichContent"] is True
    item = job["items"][0]
    assert item["status"] == "success"
    rich = next(s for s in item["suggestions"] if s["key"] == "richContent")
    assert rich.get("replacement") is True
    assert rich["safe"] is False and rich["source"] == "ai"
    # 不自动应用：商品仍是旧富内容
    stored = catalog_service.find_by_id(db_session, "p_valid_job")
    old_doc = _valid_text_doc()
    assert json.loads(stored["richContent"]) == json.loads(
        enrichment_rich.validate_rich_content_value(json.dumps(old_doc, ensure_ascii=False))
    )


# ============================================================================
# 2. 统一 manual job：显式富内容/替换选项、job options 持久化与 retry
# ============================================================================


def test_generation_replacement_option_and_job_persistence(db_session, api_client, monkeypatch):
    _create_with_valid_rich(db_session, "p_rep_valid")
    _create_product(db_session, "p_no_rich", description=LONG_DESC)
    _patch_models(monkeypatch)
    fetch_calls: list[str] = []

    def fake_fetch(url):
        fetch_calls.append(url)
        from PIL import Image
        import io

        image = Image.new("RGB", (16, 16), (10, 20, 30))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    monkeypatch.setattr(enrichment_rich, "_safe_fetch_image_bytes", fake_fetch)
    monkeypatch.setattr(
        enrichment_service.ai_service,
        "deliver_images",
        lambda urls, **kwargs: {
            "delivered": [
                {
                    "image_id": f"p{i + 1}", "index": i + 1, "originalUrl": url, "url": url,
                    "thumbSha256": f"t{i}", "thumbBytes": 10, "sha256": f"s{i}",
                    "bytes": 100, "mime": "image/png", "source": "inline",
                    "thumbUrl": "data:image/png;base64,AA==",
                }
                for i, url in enumerate(urls[:4])
            ],
            "parts": [],
            "excluded": [],
        },
    )
    _patch_generate(monkeypatch)
    monkeypatch.setattr(
        enrichment_jobs, "spawn_job_thread", lambda job_id: enrichment_jobs.run_job(job_id)
    )

    # 默认关闭替换：已有有效富内容跳过且写 note
    default_result = enrichment_service.generate_suggestions(
        db_session,
        catalog_service.find_by_id(db_session, "p_rep_valid"),
        options={"allowRichContent": True, "allowReplaceRichContent": False, "allowAi": True},
    )
    assert _rich_suggestion(default_result) is None
    assert any(
        n.get("scope") == "richContent" and "已有有效富内容，默认保留不覆盖" in n.get("reason", "")
        for n in default_result["notes"]
    )
    assert default_result["requestedOptions"]["allowReplaceRichContent"] is False

    # 开启替换：已有有效富内容也生成新 richContent 建议，并标记 replacement / 原摘要
    old_product = catalog_service.find_by_id(db_session, "p_rep_valid")
    old_state = enrichment_rich.collector_rich_state(old_product)
    replace_result = enrichment_service.generate_suggestions(
        db_session,
        old_product,
        options={"allowRichContent": True, "allowReplaceRichContent": True, "allowAi": True},
    )
    rich = _rich_suggestion(replace_result)
    assert rich is not None, replace_result["notes"]
    assert rich["source"] == "ai" and rich["safe"] is False
    assert rich["replacement"] is True
    assert "将替换已有有效富内容" in rich["before"]
    assert "将替换已有有效富内容" in rich["reason"]
    assert rich["richMeta"]["replacement"] is True
    assert rich["richMeta"]["replaced"]["digest"] == old_state["digest"]
    assert rich["richMeta"]["replaced"]["blockCount"] == 1
    assert any("将替换" in w for w in rich["preview"]["warnings"])
    assert json.loads(rich["value"])["version"] == 0.3
    assert replace_result["requestedOptions"]["allowReplaceRichContent"] is True

    # 通过 API 创建 job 时选项落库，retry 仍保持该选项
    created = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={
            "productIds": ["p_rep_valid", "p_no_rich"],
            "options": {
                "allowRichContent": True,
                "allowReplaceRichContent": True,
                "richTemplateId": "builtin_text_only",
            },
        },
    )
    assert created.status_code == 200, created.text
    job_id = created.json()["jobId"]
    job = api_client.get(f"/api/catalog/enrichment/jobs/{job_id}").json()
    assert job["options"]["allowRichContent"] is True
    assert job["options"]["allowReplaceRichContent"] is True
    by_pid = {item["productId"]: item for item in job["items"]}
    rep_item = by_pid["p_rep_valid"]
    assert rep_item["status"] == "success"
    rep_rich = next(s for s in rep_item["suggestions"] if s["key"] == "richContent")
    assert rep_rich["replacement"] is True
    plain_rich = next(
        s for s in by_pid["p_no_rich"]["suggestions"] if s["key"] == "richContent"
    )
    assert not plain_rich.get("replacement")
    db_session.expire_all()
    stored_job = db_session.get(CatalogEnrichmentJob, job_id)
    assert stored_job.options["allowReplaceRichContent"] is True
    assert stored_job.options["allowRichContent"] is True

    # 默认关闭的 job options 也持久化 false
    created_off = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={
            "productIds": ["p_rep_valid"],
            "options": {"allowRichContent": True, "allowReplaceRichContent": False},
        },
    )
    job_off = api_client.get(f"/api/catalog/enrichment/jobs/{created_off.json()['jobId']}").json()
    assert job_off["options"]["allowReplaceRichContent"] is False
    assert all(
        s["key"] != "richContent" for s in job_off["items"][0]["suggestions"]
    )


def test_replacement_option_survives_retry(db_session, api_client, monkeypatch):
    _create_with_valid_rich(db_session, "p_rep_retry")
    _patch_models(monkeypatch)
    _patch_generate(monkeypatch)
    # 首次创建不实际执行线程 → get_job 惰性核对为中断，随后重试时真正执行
    monkeypatch.setattr(enrichment_jobs, "spawn_job_thread", lambda job_id: None)

    created = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={
            "productIds": ["p_rep_retry"],
            "options": {
                "allowRichContent": True,
                "allowReplaceRichContent": True,
                "richTemplateId": "builtin_text_only",
            },
        },
    )
    job_id = created.json()["jobId"]
    first = api_client.get(f"/api/catalog/enrichment/jobs/{job_id}").json()
    assert first["status"] == "interrupted"
    assert first["options"]["allowReplaceRichContent"] is True
    assert first["items"][0]["status"] == "interrupted"
    assert all(s["key"] != "richContent" for s in first["items"][0]["suggestions"])

    monkeypatch.setattr(
        enrichment_jobs, "spawn_job_thread", lambda job_id: enrichment_jobs.run_job(job_id)
    )
    retried = api_client.post(
        f"/api/catalog/enrichment/jobs/{job_id}/retry", json={"includeSkipped": False}
    )
    assert retried.status_code == 200, retried.text
    second = api_client.get(f"/api/catalog/enrichment/jobs/{job_id}").json()
    assert second["options"]["allowReplaceRichContent"] is True
    assert second["items"][0]["status"] == "success"
    rich = next(s for s in second["items"][0]["suggestions"] if s["key"] == "richContent")
    assert rich["replacement"] is True
    assert rich["richMeta"]["replacement"] is True


# ============================================================================
# 3. apply：授权替换成功 / 未授权 409 / 冲突与校验保护
# ============================================================================


def test_apply_replacement_requires_authorization_and_records_audit(db_session, api_client):
    old_doc = _create_with_valid_rich(db_session, "p_apply_rep")
    product = catalog_service.find_by_id(db_session, "p_apply_rep")
    old_hash = enrichment_service.product_hash(product)
    old_state = enrichment_rich.collector_rich_state(product)
    new_doc = _valid_text_doc(title="Новое описание", text="Другое описание игрушки из металла.")
    new_value = json.dumps(new_doc, ensure_ascii=False)

    # 未携带授权标记：仍 409 rich_content_locked（不回归）
    denied = enrichment_service.apply_batch(db_session, [{
        "productId": "p_apply_rep",
        "baseHash": old_hash,
        "selections": [{"key": "richContent", "value": new_value}],
    }])["results"][0]
    assert denied["ok"] is False
    assert denied["code"] == "rich_content_locked" and denied["httpStatus"] == 409
    still_old = catalog_service.find_by_id(db_session, "p_apply_rep")
    assert still_old["richContent"] == product["richContent"]

    # 授权替换：通过校验并覆盖，返回新 baseHash/score，审计记录替换摘要
    applied = enrichment_service.apply_batch(db_session, [{
        "productId": "p_apply_rep",
        "baseHash": old_hash,
        "selections": [{"key": "richContent", "value": new_value}],
        "allowReplaceRichContent": True,
    }])["results"][0]
    assert applied["ok"] is True
    assert applied["replacedRichContent"] is True
    assert applied["appliedKeys"] == ["richContent"]
    assert applied["baseHash"] != old_hash
    assert applied["scoreBefore"] == 25.0
    assert applied["scoreAfter"] == 25.0
    assert applied["audit"]["replacedRichContent"] is True
    change = applied["audit"]["changes"][0]
    assert change["key"] == "richContent"
    assert change["replacedExisting"] is True
    assert change["before"]["valid"] is True
    assert change["before"]["digest"] == old_state["digest"]
    assert change["after"]["valid"] is True
    assert change["after"]["digest"] == enrichment_rich.rich_document_digest(new_doc)
    assert change["after"]["digest"] != change["before"]["digest"]
    audit_blob = json.dumps(applied["audit"], ensure_ascii=False)
    assert "raTextBlock" not in audit_blob and len(audit_blob) < 3000

    stored = catalog_service.find_by_id(db_session, "p_apply_rep")
    assert json.loads(stored["richContent"]) == json.loads(
        enrichment_rich.validate_rich_content_value(new_value)
    )
    rich_rows = [a for a in stored["attributes"] if str(a.get("id")) == "11254"]
    assert len(rich_rows) == 1 and rich_rows[0]["value"] == stored["richContent"]
    assert stored["status"] == "unpublished" and not stored.get("ozonProductId")
    assert db_session.query(OnlineProduct).count() == 0
    assert stored["enrichmentAudit"][-1]["replacedRichContent"] is True

    # baseHash 冲突：即使带替换授权也 409 conflict，不覆盖已变化商品
    stale = enrichment_service.apply_batch(db_session, [{
        "productId": "p_apply_rep",
        "baseHash": old_hash,
        "selections": [{"key": "richContent", "value": new_value}],
        "allowReplaceRichContent": True,
    }])["results"][0]
    assert stale["ok"] is False
    assert stale["code"] == "conflict" and stale["httpStatus"] == 409
    assert stale["currentBaseHash"] == applied["baseHash"]

    # HTTP API 接受 allowReplaceRichContent 字段（单商品新商品验证）
    _create_with_valid_rich(db_session, "p_apply_api")
    api_product = catalog_service.find_by_id(db_session, "p_apply_api")
    api_resp = api_client.post(
        "/api/catalog/enrichment/apply",
        json={
            "items": [{
                "productId": "p_apply_api",
                "baseHash": enrichment_service.product_hash(api_product),
                "selections": [{"key": "richContent", "value": new_value}],
                "allowReplaceRichContent": True,
            }],
        },
    )
    assert api_resp.status_code == 200, api_resp.text
    api_result = api_resp.json()["results"][0]
    assert api_result["ok"] is True and api_result["replacedRichContent"] is True


def test_apply_replacement_keeps_validation_and_platform_guards(db_session):
    _create_with_valid_rich(db_session, "p_bad_v03")
    _create_product(
        db_session,
        "p_plain_guard",
        description=LONG_DESC,
        contentEvidence={"mode": "plain_description", "source": "plain_description_dom"},
    )
    _create_with_valid_rich(db_session, "p_non_ozon_guard", platform="1688")
    valid_value = json.dumps(_valid_text_doc(), ensure_ascii=False)
    legacy_value = json.dumps(
        {"version": 0.3, "content": [{"widgetName": "raImageList", "images": []}]},
        ensure_ascii=False,
    )

    def _apply(pid: str, value: str, marker: bool = True):
        product = catalog_service.find_by_id(db_session, pid)
        return enrichment_service.apply_batch(db_session, [{
            "productId": pid,
            "baseHash": enrichment_service.product_hash(product),
            "selections": [{"key": "richContent", "value": value}],
            "allowReplaceRichContent": marker,
        }])["results"][0]

    invalid = _apply("p_bad_v03", legacy_value)
    assert invalid["ok"] is False and invalid["code"] == "invalid_rich_content"
    assert invalid["httpStatus"] == 422
    assert "raImageList" in invalid["error"]
    plain = _apply("p_plain_guard", valid_value)
    assert plain["ok"] is False and plain["code"] == "plain_description_locked"
    assert plain["httpStatus"] == 422
    non_ozon = _apply("p_non_ozon_guard", valid_value)
    assert non_ozon["ok"] is False and non_ozon["code"] == "platform_not_supported"
    assert non_ozon["httpStatus"] == 422
    # 均未覆盖原富内容
    for pid in ("p_bad_v03", "p_non_ozon_guard"):
        stored = catalog_service.find_by_id(db_session, pid)
        assert json.loads(stored["richContent"]) == _valid_text_doc()
    plain_stored = catalog_service.find_by_id(db_session, "p_plain_guard")
    assert not (plain_stored.get("richContent") or "").strip()


def test_batch_apply_passes_replacement_authorization_and_isolates_results(db_session):
    _create_with_valid_rich(db_session, "p_batch_a")
    _create_with_valid_rich(db_session, "p_batch_b")
    _create_with_valid_rich(db_session, "p_batch_c")
    new_doc = _valid_text_doc(title="Новое описание", text="Другое описание игрушки из металла.")
    new_value = json.dumps(new_doc, ensure_ascii=False)

    def _hash(pid: str) -> str:
        return enrichment_service.product_hash(catalog_service.find_by_id(db_session, pid))

    results = enrichment_service.apply_batch(db_session, [
        {
            "productId": "p_batch_a",
            "baseHash": _hash("p_batch_a"),
            "selections": [{"key": "richContent", "value": new_value}],
            "allowReplaceRichContent": True,
        },
        {
            "productId": "p_batch_b",
            "baseHash": _hash("p_batch_b"),
            "selections": [{"key": "richContent", "value": new_value}],
            "allowReplaceRichContent": False,
        },
        {
            "productId": "p_batch_c",
            "baseHash": "stale-hash",
            "selections": [{"key": "richContent", "value": new_value}],
            "allowReplaceRichContent": True,
        },
    ])
    by_pid = {row["productId"]: row for row in results["results"]}
    assert by_pid["p_batch_a"]["ok"] is True
    assert by_pid["p_batch_a"]["replacedRichContent"] is True
    assert by_pid["p_batch_b"]["ok"] is False
    assert by_pid["p_batch_b"]["code"] == "rich_content_locked"
    assert by_pid["p_batch_b"]["httpStatus"] == 409
    assert by_pid["p_batch_c"]["ok"] is False
    assert by_pid["p_batch_c"]["code"] == "conflict"
    assert by_pid["p_batch_c"]["httpStatus"] == 409
    assert results["applied"] == 1 and results["failed"] == 2

    stored_a = catalog_service.find_by_id(db_session, "p_batch_a")
    stored_b = catalog_service.find_by_id(db_session, "p_batch_b")
    stored_c = catalog_service.find_by_id(db_session, "p_batch_c")
    assert json.loads(stored_a["richContent"]) == json.loads(
        enrichment_rich.validate_rich_content_value(new_value)
    )
    assert json.loads(stored_b["richContent"]) == _valid_text_doc()
    assert json.loads(stored_c["richContent"]) == _valid_text_doc()
