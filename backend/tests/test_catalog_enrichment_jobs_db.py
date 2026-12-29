"""采集箱 enrichment job 持久化（迁移 0044 / 中断 / 重试 / 清理 / 载荷上限）测试。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select

from erp.modules.catalog import enrichment_jobs
from erp.modules.catalog import service as catalog_service
from erp.modules.catalog.models import CatalogEnrichmentJob, CatalogEnrichmentJobItem, Product
from erp.modules.category.models import AttributeDictionaryValue, CategoryAttribute

DESC_CAT_ID = 17028973
TYPE_ID = 972055032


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
        "description": (
            "Мягкая антистресс игрушка из металла с черным покрытием. Подходит для снятия стресса "
            "и развития мелкой моторики."
        ),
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


def _sync_spawn(monkeypatch):
    monkeypatch.setattr(
        enrichment_jobs,
        "spawn_job_thread",
        lambda job_id: enrichment_jobs.run_job(job_id),
    )


@pytest.fixture(autouse=True)
def _clean_jobs():
    enrichment_jobs.reset_registry_for_tests()
    yield
    enrichment_jobs.reset_registry_for_tests()


def _revision(name):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_enrichment_jobs_migration_upgrade_downgrade_restore():
    revision = _revision("0044_catalog_enrichment_jobs")
    assert revision.revision == "0044_catalog_enrichment_jobs"
    assert revision.down_revision == "0043_patrol_tables"
    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        revision.upgrade()
        tables = set(inspect(conn).get_table_names())
        assert {"catalog_enrichment_jobs", "catalog_enrichment_job_items"}.issubset(tables)
        job_columns = {c["name"] for c in inspect(conn).get_columns("catalog_enrichment_jobs")}
        assert {"id", "status", "mode", "options", "enrich_version", "preview_version",
                "expected_gain", "note", "created_at", "updated_at", "started_at", "finished_at"}.issubset(job_columns)
        item_columns = {c["name"] for c in inspect(conn).get_columns("catalog_enrichment_job_items")}
        assert {"id", "job_id", "position", "product_id", "status", "reason", "error", "error_code",
                "title", "base_hash", "score_before", "score_after_estimate", "estimated_gain",
                "schema_status", "schema_note", "enrich_version", "actions", "item_options",
                "suggestions", "notes", "started_at", "finished_at"}.issubset(item_columns)
        unique = {c["name"]: c["column_names"]
                  for c in inspect(conn).get_unique_constraints("catalog_enrichment_job_items")}
        assert unique["uq_catalog_enrichment_job_item_position"] == ["job_id", "position"]
        fk, = [k for k in inspect(conn).get_foreign_keys("catalog_enrichment_job_items")
               if k["constrained_columns"] == ["job_id"]]
        assert fk["referred_table"] == "catalog_enrichment_jobs"
        indexes = {i["name"] for i in inspect(conn).get_indexes("catalog_enrichment_jobs")}
        assert "ix_catalog_enrichment_jobs_status_created" in indexes
        assert "ix_catalog_enrichment_job_items_job" in {
            i["name"] for i in inspect(conn).get_indexes("catalog_enrichment_job_items")
        }

        conn.exec_driver_sql(
            "INSERT INTO catalog_enrichment_jobs(id, status, options, expected_gain) VALUES ('enr_old', 'completed', '{}', 7.5)"
        )
        conn.exec_driver_sql(
            "INSERT INTO catalog_enrichment_job_items(job_id, position, product_id, status, actions, suggestions, notes) "
            "VALUES ('enr_old', 0, 'p1', 'success', '[]', '[{\"key\":\"attribute:4975\"}]', '[]')"
        )
        conn.exec_driver_sql("DELETE FROM catalog_enrichment_jobs WHERE id='enr_old'")
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM catalog_enrichment_job_items").scalar_one() == 0

        revision.downgrade()
        tables = set(inspect(conn).get_table_names())
        assert "catalog_enrichment_jobs" not in tables
        assert "catalog_enrichment_job_items" not in tables

        revision.upgrade()
        assert "catalog_enrichment_jobs" in set(inspect(conn).get_table_names())


def test_job_persisted_in_db_and_lazy_marks_stale_pending_interrupted(db_session, api_client, monkeypatch):
    _seed_category(db_session)
    _create_product(
        db_session,
        "p_persist",
        characteristics=[{"title": "Материал", "value": "Металл"}],
        attributes=[{"id": 9048, "value": "AI-1", "values": [{"value": "AI-1"}]}],
    )
    _sync_spawn(monkeypatch)

    created = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={"productIds": ["p_persist"], "options": {"allowAi": False}},
    )
    assert created.status_code == 200
    job_id = created.json()["jobId"]
    job = created.json()["job"]
    assert job["persistence"] == "db"
    assert job["persistence"] != "memory"
    assert job["summary"]["interrupted"] == 0
    completed = api_client.get(f"/api/catalog/enrichment/jobs/{job_id}").json()
    assert completed["persistence"] == "db"
    assert completed["status"] == "completed"
    assert completed["summary"] == {
        "total": 1, "pending": 0, "running": 0, "success": 1, "failed": 0, "skipped": 0, "interrupted": 0,
    }

    db_session.expire_all()
    row = db_session.get(CatalogEnrichmentJob, job_id)
    assert row is not None and row.status == "completed"
    items = list(db_session.scalars(
        select(CatalogEnrichmentJobItem).where(CatalogEnrichmentJobItem.job_id == job_id)
    ))
    assert len(items) == 1
    assert items[0].product_id == "p_persist"
    assert any(row.get("key") == "attribute:4975" for row in (items[0].suggestions or []))

    # 模拟服务重启遗留：数据库仍是 pending/running，但本进程无执行线程 → 首次访问即如实标中断
    stale = CatalogEnrichmentJob(
        id="enr_stale_pending",
        status="pending",
        mode="manual",
        options=enrichment_jobs.normalize_options({"allowAi": False}),
        enrich_version="collect-enrich/v1",
        preview_version="collect-content-score/v1",
        expected_gain=0.0,
        note="",
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    db_session.add(stale)
    db_session.add(CatalogEnrichmentJobItem(
        job_id="enr_stale_pending", position=0, product_id="p_persist",
        status="running", suggestions=[], notes=[],
    ))
    db_session.commit()
    enrichment_jobs.reset_registry_for_tests()

    fetched = api_client.get("/api/catalog/enrichment/jobs/enr_stale_pending").json()
    assert fetched["status"] == "interrupted"
    assert fetched["summary"]["interrupted"] == 1
    assert fetched["items"][0]["status"] == "interrupted"
    assert "中断" in fetched["items"][0]["reason"]
    assert fetched["finishedAt"]

    # 重试中断任务：全部项重新 pending 并执行完成
    retried = api_client.post("/api/catalog/enrichment/jobs/enr_stale_pending/retry", json={})
    assert retried.status_code == 200
    after = api_client.get("/api/catalog/enrichment/jobs/enr_stale_pending").json()
    assert after["status"] == "completed"
    assert after["summary"]["success"] == 1 and after["summary"]["interrupted"] == 0
    assert after["items"][0]["status"] == "success"
    assert any(row.get("key") == "attribute:4975" for row in after["items"][0]["suggestions"])


def test_startup_mark_interrupted_handles_pending_and_running(db_session, api_env, api_client, monkeypatch):
    _seed_category(db_session)
    _create_product(db_session, "p_startup")
    now = datetime.now()
    for job_id, status in (("enr_up_pending", "pending"), ("enr_up_running", "running")):
        db_session.add(CatalogEnrichmentJob(
            id=job_id,
            status=status,
            mode="manual",
            options=enrichment_jobs.normalize_options({"allowAi": False}),
            enrich_version="collect-enrich/v1",
            preview_version="collect-content-score/v1",
            expected_gain=0.0,
            note="",
            created_at=now,
            updated_at=now,
            started_at=now if status == "running" else None,
        ))
        db_session.add(CatalogEnrichmentJobItem(
            job_id=job_id, position=0, product_id="p_startup",
            status=status, suggestions=[], notes=[],
        ))
    # 已完成的旧任务不应被改写
    db_session.add(CatalogEnrichmentJob(
        id="enr_up_done", status="completed", mode="manual", options={},
        enrich_version="collect-enrich/v1", preview_version="collect-content-score/v1",
        expected_gain=0.0, note="", created_at=now, updated_at=now, finished_at=now,
    ))
    db_session.add(CatalogEnrichmentJobItem(
        job_id="enr_up_done", position=0, product_id="p_startup",
        status="success", suggestions=[], notes=[],
    ))
    db_session.commit()

    count = enrichment_jobs.mark_interrupted(api_env["factory"])
    assert count == 2

    db_session.expire_all()
    for job_id in ("enr_up_pending", "enr_up_running"):
        job = db_session.get(CatalogEnrichmentJob, job_id)
        assert job.status == "interrupted" and job.finished_at is not None
        item = db_session.scalar(
            select(CatalogEnrichmentJobItem).where(CatalogEnrichmentJobItem.job_id == job_id)
        )
        assert item.status == "interrupted" and "中断" in item.reason
    done = db_session.get(CatalogEnrichmentJob, "enr_up_done")
    assert done.status == "completed"

    # 再次启动核对幂等
    assert enrichment_jobs.mark_interrupted(api_env["factory"]) == 0
    # 未完成任务仍可按 jobId 查询为 interrupted，并支持重试
    fetched = api_client.get("/api/catalog/enrichment/jobs/enr_up_running").json()
    assert fetched["status"] == "interrupted"
    _sync_spawn(monkeypatch)
    retry = api_client.post("/api/catalog/enrichment/jobs/enr_up_running/retry", json={})
    assert retry.status_code == 200
    completed = api_client.get("/api/catalog/enrichment/jobs/enr_up_running").json()
    assert completed["status"] == "completed"


def test_job_ttl_and_max_jobs_prune_terminal_jobs(db_session, api_env, monkeypatch):
    _seed_category(db_session)
    _create_product(db_session, "p_prune")
    now = datetime.now()
    old = now - timedelta(seconds=enrichment_jobs.JOB_TTL_SECONDS + 60)
    db_session.add(CatalogEnrichmentJob(
        id="enr_expired", status="completed", mode="manual", options={},
        enrich_version="collect-enrich/v1", preview_version="collect-content-score/v1",
        expected_gain=0.0, note="", created_at=old, updated_at=old, finished_at=old,
    ))
    db_session.add(CatalogEnrichmentJobItem(
        job_id="enr_expired", position=0, product_id="p_prune",
        status="success", suggestions=[], notes=[],
    ))
    for idx, minutes in enumerate((10, 5, 1)):
        created = now - timedelta(minutes=minutes)
        db_session.add(CatalogEnrichmentJob(
            id=f"enr_recent_{idx}", status="completed", mode="manual", options={},
            enrich_version="collect-enrich/v1", preview_version="collect-content-score/v1",
            expected_gain=0.0, note="", created_at=created, updated_at=created, finished_at=created,
        ))
        db_session.add(CatalogEnrichmentJobItem(
            job_id=f"enr_recent_{idx}", position=0, product_id="p_prune",
            status="success", suggestions=[], notes=[],
        ))
    # 活动任务不参与清理
    db_session.add(CatalogEnrichmentJob(
        id="enr_active_keep", status="running", mode="manual", options={},
        enrich_version="collect-enrich/v1", preview_version="collect-content-score/v1",
        expected_gain=0.0, note="", created_at=old, updated_at=old,
    ))
    db_session.commit()
    monkeypatch.setattr(enrichment_jobs, "MAX_JOBS", 3)

    job = enrichment_jobs.create_job(["p_prune"], {"allowAi": False})
    assert job["persistence"] == "db"
    db_session.expire_all()
    remaining = {row.id for row in db_session.scalars(select(CatalogEnrichmentJob))}
    assert "enr_expired" not in remaining
    assert "enr_recent_0" not in remaining  # 总数超限，最旧的终态任务被清理
    assert "enr_recent_1" not in remaining and "enr_recent_2" in remaining
    assert "enr_active_keep" in remaining
    assert job["id"] in remaining
    assert db_session.scalar(
        select(CatalogEnrichmentJobItem).where(CatalogEnrichmentJobItem.job_id == "enr_expired")
    ) is None
    # 清理后总任务数不超过 MAX_JOBS（含新建与活动任务）
    assert len(remaining) <= 3


def test_suggestions_payload_cap_trims_largest_and_notes(monkeypatch):
    monkeypatch.setattr(enrichment_jobs, "MAX_ITEM_SUGGESTIONS_BYTES", 120)
    small = {"key": "hashtags", "value": ["a"]}
    huge = {"key": "richContent", "value": "x" * 500}
    kept, note = enrichment_jobs._fit_suggestions([small, huge])
    assert kept == [small]
    assert "上限" in note and "1 项" in note
    kept_all, note_empty = enrichment_jobs._fit_suggestions([small])
    assert kept_all == [small] and note_empty == ""


def test_retry_only_retries_failed_interrupted_skipped(db_session, api_client, monkeypatch):
    _seed_category(db_session)
    now = datetime.now()
    db_session.add(CatalogEnrichmentJob(
        id="enr_nothing", status="completed", mode="manual", options={},
        enrich_version="collect-enrich/v1", preview_version="collect-content-score/v1",
        expected_gain=0.0, note="", created_at=now, updated_at=now, finished_at=now,
    ))
    db_session.add(CatalogEnrichmentJobItem(
        job_id="enr_nothing", position=0, product_id="p_any",
        status="success", suggestions=[], notes=[],
    ))
    db_session.commit()
    resp = api_client.post("/api/catalog/enrichment/jobs/enr_nothing/retry", json={})
    assert resp.status_code == 400 and "没有可重试" in resp.json()["detail"]
    missing = api_client.post("/api/catalog/enrichment/jobs/enr_not_found/retry", json={})
    assert missing.status_code == 404

    # 跳过任务不重跑失败/成功项，仅 includeSkipped 才重跑跳过项
    _create_product(db_session, "p_skip_retry")
    _sync_spawn(monkeypatch)
    created = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={"productIds": ["p_skip_retry"], "options": {"allowAi": False, "allowRichContent": False}},
    )
    job_id = created.json()["jobId"]
    # 该商品无确定性可补全内容时项为 skipped；强制置 skipped 用例不依赖字段细节
    db_session.expire_all()
    item = db_session.scalar(
        select(CatalogEnrichmentJobItem).where(CatalogEnrichmentJobItem.job_id == job_id)
    )
    if item.status != "skipped":
        item.status = "skipped"
        item.reason = "测试跳过"
        db_session.commit()
    assert api_client.post(f"/api/catalog/enrichment/jobs/{job_id}/retry", json={"includeSkipped": False}).status_code == 400
    assert api_client.post(f"/api/catalog/enrichment/jobs/{job_id}/retry", json={"includeSkipped": True}).status_code == 200


# ===== 全局任务列表接口（GET /api/catalog/enrichment/jobs） =====


def _add_job(
    db_session,
    job_id: str,
    *,
    status: str = "completed",
    mode: str = "manual",
    created_at: datetime | None = None,
    finished_at: datetime | None = None,
    expected_gain: float = 0.0,
    note: str = "",
    items: list[dict] | None = None,
):
    now = datetime.now()
    created = created_at or now
    db_session.add(CatalogEnrichmentJob(
        id=job_id,
        status=status,
        mode=mode,
        options=enrichment_jobs.normalize_options({"allowAi": False}),
        enrich_version="collect-enrich/v1",
        preview_version="collect-content-score/v1",
        expected_gain=expected_gain,
        note=note,
        created_at=created,
        updated_at=created,
        started_at=created if status in ("running", "completed", "interrupted") else None,
        finished_at=finished_at,
    ))
    for pos, spec in enumerate(items or []):
        db_session.add(CatalogEnrichmentJobItem(
            job_id=job_id,
            position=pos,
            product_id=spec.get("product_id", f"p_{pos}"),
            status=spec.get("status", "success"),
            title=spec.get("title", ""),
            reason=spec.get("reason", ""),
            error=spec.get("error", ""),
            error_code=spec.get("error_code", ""),
            score_before=spec.get("score_before"),
            score_after_estimate=spec.get("score_after_estimate"),
            estimated_gain=spec.get("estimated_gain", 0.0),
            actions=spec.get("actions", []),
            suggestions=spec.get("suggestions", []),
            notes=spec.get("notes", []),
            started_at=spec.get("started_at"),
            finished_at=spec.get("finished_at"),
        ))
    db_session.flush()


def _live_job_thread(monkeypatch):
    """让列表查询看到一个本进程正在执行的任务（不真正跑 AI）。"""
    import threading

    release = threading.Event()
    original = enrichment_jobs.run_job

    def _blocking_run(job_id):
        release.wait(3)

    monkeypatch.setattr(enrichment_jobs, "run_job", _blocking_run)
    thread = enrichment_jobs.spawn_job_thread("enr_live")
    return release, thread, original


def test_list_jobs_empty(api_client):
    res = api_client.get("/api/catalog/enrichment/jobs")
    assert res.status_code == 200
    data = res.json()
    assert data["list"] == []
    assert data["total"] == 0
    assert data["counts"] == {
        "total": 0, "active": 0, "pending": 0, "running": 0,
        "completed": 0, "interrupted": 0, "failed": 0, "completedToday": 0,
    }


def test_list_jobs_order_limit_summary_and_no_big_payload(db_session, api_client):
    now = datetime.now()
    huge_marker = "超大富内容标记"
    _add_job(
        db_session,
        "enr_old",
        status="completed",
        created_at=now - timedelta(minutes=10),
        finished_at=now - timedelta(minutes=10),
        note="n" * 400,
        items=[{
            "product_id": "p_old",
            "status": "success",
            "title": "标题" * 200,
            "score_before": 40.0,
            "score_after_estimate": 44.5,
            "estimated_gain": 4.5,
            "suggestions": [{"key": "richContent", "value": huge_marker + "x" * 100_000}],
            "notes": [{"reason": huge_marker}],
            "base_hash": "secret-base-hash",
        }],
    )
    _add_job(
        db_session,
        "enr_mid",
        status="interrupted",
        mode="score_optimize",
        expected_gain=12.0,
        created_at=now - timedelta(minutes=5),
        finished_at=now - timedelta(minutes=5),
        items=[{
            "product_id": "p_mid",
            "status": "interrupted",
            "reason": "服务重启时任务未完成，已标记为中断；可点击重试继续",
            "score_before": 55.0,
        }],
    )
    _add_job(
        db_session,
        "enr_new",
        status="completed",
        created_at=now - timedelta(minutes=1),
        finished_at=now - timedelta(minutes=1),
        items=[
            {"product_id": "p_new_a", "status": "success", "title": "新商品 A"},
            {
                "product_id": "p_new_b",
                "status": "failed",
                "error": "AI 调用失败",
                "error_code": "ai_error",
            },
        ],
    )
    db_session.commit()

    res = api_client.get("/api/catalog/enrichment/jobs")
    assert res.status_code == 200
    data = res.json()
    assert [job["id"] for job in data["list"]] == ["enr_new", "enr_mid", "enr_old"]
    assert data["total"] == 3
    assert data["counts"]["total"] == 3
    assert data["counts"]["completed"] == 2
    assert data["counts"]["interrupted"] == 1
    assert data["counts"]["failed"] == 1
    assert data["counts"]["completedToday"] == 2
    assert data["counts"]["active"] == 0

    newest = data["list"][0]
    assert newest["jobId"] == "enr_new" and newest["source"] == "catalog_enrichment"
    assert newest["status"] == "completed" and newest["mode"] == "manual"
    assert newest["createdAt"] and newest["startedAt"] and newest["finishedAt"]
    assert newest["summary"]["total"] == 2 and newest["summary"]["failed"] == 1
    assert newest["progress"] == {"done": 2, "total": 2, "percent": 100}
    assert newest["canRetry"] is True and newest["canRetrySkipped"] is False
    assert newest["productIds"] == ["p_new_a", "p_new_b"]
    assert [item["status"] for item in newest["items"]] == ["success", "failed"]
    assert "options" not in newest

    mid = data["list"][1]
    assert mid["mode"] == "score_optimize"
    assert mid["expectedGain"] == 12.0
    assert mid["canRetry"] is True
    assert mid["items"][0]["reason"].startswith("服务重启时任务未完成")

    old = data["list"][2]
    assert old["status"] == "completed"
    assert old["canRetry"] is False and old["canRetrySkipped"] is False
    assert len(old["note"]) <= 160 and old["note"].endswith("…")
    item = old["items"][0]
    assert set(item) <= {
        "productId", "status", "title", "reason", "error", "errorCode",
        "scoreBefore", "scoreAfterEstimate", "estimatedGain", "actions",
    }
    assert len(item["title"]) <= 120
    assert "suggestions" not in item and "notes" not in item and "baseHash" not in item
    body_text = res.text
    assert huge_marker not in body_text
    assert "secret-base-hash" not in body_text

    # limit / total 语义
    limited = api_client.get("/api/catalog/enrichment/jobs", params={"limit": 2}).json()
    assert len(limited["list"]) == 2
    assert [job["id"] for job in limited["list"]] == ["enr_new", "enr_mid"]
    assert limited["total"] == 3
    assert limited["counts"]["total"] == 3
    assert api_client.get("/api/catalog/enrichment/jobs", params={"limit": 50}).status_code == 200
    assert api_client.get("/api/catalog/enrichment/jobs", params={"limit": 0}).status_code == 422
    assert api_client.get("/api/catalog/enrichment/jobs", params={"limit": 51}).status_code == 422
    assert api_client.get("/api/catalog/enrichment/jobs", params={"limit": "abc"}).status_code == 422
    unknown = api_client.get("/api/catalog/enrichment/jobs", params={"status": "bogus"})
    assert unknown.status_code == 422 and "未知任务状态筛选" in unknown.json()["detail"]


def test_list_jobs_lazy_interrupts_stale_but_not_inprocess_active(
    db_session, api_env, api_client, monkeypatch
):
    now = datetime.now()
    _add_job(db_session, "enr_stale_pending", status="pending", created_at=now, items=[
        {"product_id": "p_a", "status": "running"},
    ])
    _add_job(db_session, "enr_stale_running", status="running", created_at=now - timedelta(seconds=1), items=[
        {"product_id": "p_b", "status": "running"},
    ])
    _add_job(db_session, "enr_live", status="running", created_at=now - timedelta(seconds=2), items=[
        {"product_id": "p_live", "status": "running"},
    ])
    _add_job(db_session, "enr_done", status="completed", created_at=now - timedelta(seconds=3),
             finished_at=now - timedelta(seconds=3), items=[
                 {"product_id": "p_done", "status": "success"},
             ])
    db_session.commit()
    release, thread, original_run = _live_job_thread(monkeypatch)
    try:
        res = api_client.get("/api/catalog/enrichment/jobs")
        assert res.status_code == 200
        data = res.json()
        by_id = {job["id"]: job for job in data["list"]}
        assert by_id["enr_live"]["status"] == "running"
        assert by_id["enr_live"]["items"][0]["status"] == "running"
        assert by_id["enr_live"]["canRetry"] is False
        for stale_id in ("enr_stale_pending", "enr_stale_running"):
            stale = by_id[stale_id]
            assert stale["status"] == "interrupted"
            assert stale["finishedAt"]
            assert stale["items"][0]["status"] == "interrupted"
            assert "中断" in stale["items"][0]["reason"]
            assert stale["canRetry"] is True
        assert by_id["enr_done"]["status"] == "completed"
        assert data["counts"]["running"] == 1
        assert data["counts"]["interrupted"] == 2
        assert data["counts"]["completed"] == 1

        db_session.expire_all()
        assert db_session.get(CatalogEnrichmentJob, "enr_stale_pending").status == "interrupted"
        assert db_session.get(CatalogEnrichmentJob, "enr_stale_running").status == "interrupted"
        assert db_session.get(CatalogEnrichmentJob, "enr_live").status == "running"
        assert db_session.get(CatalogEnrichmentJob, "enr_done").status == "completed"

        # 再次读取幂等，不重复改写
        again = api_client.get("/api/catalog/enrichment/jobs").json()
        assert again["counts"]["interrupted"] == 2
        assert again["counts"]["running"] == 1
    finally:
        release.set()
        thread.join(3)
        monkeypatch.setattr(enrichment_jobs, "run_job", original_run)


def test_list_jobs_counts_filters_and_retry_flow(
    db_session, api_env, api_client, monkeypatch
):
    _seed_category(db_session)
    _create_product(
        db_session,
        "p_retry",
        characteristics=[{"title": "Материал", "value": "Металл"}],
        attributes=[{"id": 9048, "value": "AI-1", "values": [{"value": "AI-1"}]}],
    )
    now = datetime.now()
    yesterday = now - timedelta(days=1)
    _add_job(db_session, "enr_live", status="pending", created_at=now, items=[
        {"product_id": "p_live", "status": "pending"},
    ])
    _add_job(db_session, "enr_stale", status="running", created_at=now - timedelta(minutes=6), items=[
        {"product_id": "p_retry", "status": "running"},
    ])
    _add_job(db_session, "enr_failed_today", status="completed", created_at=now - timedelta(minutes=5),
             finished_at=now - timedelta(minutes=5), items=[
                 {"product_id": "p_retry", "status": "success"},
                 {"product_id": "p_fail", "status": "failed", "error": "失败原因"},
             ])
    _add_job(db_session, "enr_ok_today", status="completed", created_at=now - timedelta(minutes=4),
             finished_at=now - timedelta(minutes=4), items=[
                 {"product_id": "p_retry", "status": "success"},
             ])
    _add_job(db_session, "enr_ok_yesterday", status="completed", created_at=yesterday,
             finished_at=yesterday, items=[
                 {"product_id": "p_retry", "status": "skipped", "reason": "无可补全内容"},
             ])
    db_session.commit()
    release, thread, original_run = _live_job_thread(monkeypatch)
    try:
        data = api_client.get("/api/catalog/enrichment/jobs").json()
        assert data["counts"] == {
            "total": 5, "active": 1, "pending": 1, "running": 0,
            "completed": 3, "interrupted": 1, "failed": 1, "completedToday": 2,
        }
        assert data["total"] == 5

        active = api_client.get("/api/catalog/enrichment/jobs", params={"activeOnly": "true"}).json()
        assert [job["id"] for job in active["list"]] == ["enr_live"]
        assert active["total"] == 1
        assert active["counts"]["total"] == 5

        failed = api_client.get("/api/catalog/enrichment/jobs", params={"status": "failed"}).json()
        assert [job["id"] for job in failed["list"]] == ["enr_failed_today"]
        assert failed["total"] == 1

        interrupted = api_client.get("/api/catalog/enrichment/jobs", params={"status": "interrupted"}).json()
        assert [job["id"] for job in interrupted["list"]] == ["enr_stale"]
        assert interrupted["list"][0]["canRetry"] is True
        assert interrupted["list"][0]["items"][0]["status"] == "interrupted"

        completed = api_client.get("/api/catalog/enrichment/jobs", params={"status": "completed"}).json()
        assert completed["total"] == 3

        skipped_job = next(
            job for job in completed["list"] if job["id"] == "enr_ok_yesterday"
        )
        assert skipped_job["canRetry"] is False
        assert skipped_job["canRetrySkipped"] is True
    finally:
        release.set()
        thread.join(3)
        monkeypatch.setattr(enrichment_jobs, "run_job", original_run)

    # 列表已把遗留活动任务核对为 interrupted；按既有 retry 语义重试后可完成
    _sync_spawn(monkeypatch)
    retried = api_client.post("/api/catalog/enrichment/jobs/enr_stale/retry", json={})
    assert retried.status_code == 200
    after = api_client.get("/api/catalog/enrichment/jobs").json()
    by_id = {job["id"]: job for job in after["list"]}
    stale = by_id["enr_stale"]
    assert stale["status"] == "completed"
    assert stale["summary"]["success"] == 1
    assert stale["items"][0]["status"] == "success"
    assert stale["canRetry"] is False

    # skipped-only 任务：includeSkipped=false 不合法，true 才可重试（遵循既有语义）
    assert api_client.post(
        "/api/catalog/enrichment/jobs/enr_ok_yesterday/retry", json={"includeSkipped": False}
    ).status_code == 400
    assert api_client.post(
        "/api/catalog/enrichment/jobs/enr_ok_yesterday/retry", json={"includeSkipped": True}
    ).status_code == 200
