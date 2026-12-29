"""采集箱副内容 richContent 模板选择与可配置模板测试（item 174）。

覆盖：内置模板/CRUD/校验/持久化/恢复默认、迁移 0045、选图规则（主图/细节图/
全部/纯文字不取图不调 vision）、promptHint 注入不破坏 V03 校验、模板快照与
运行期缺失回退、score-optimize dryRun/创建任务携带模板与 422/404 边界。
所有 AI/图片下载均在测试内 monkeypatch，不联网、不调用真实 AI、不写生产库。
"""
from __future__ import annotations

import hashlib
import io
import json
from datetime import datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select

from erp.modules.catalog import (
    enrichment_jobs,
    enrichment_rich,
    enrichment_service,
    enrichment_templates,
    score_optimize,
)
from erp.modules.catalog import service as catalog_service
from erp.modules.catalog.models import (
    CatalogEnrichmentJob,
    CatalogEnrichmentJobItem,
    CatalogRichTemplate,
)
from erp.modules.rich_content import service as rich_content_service
from erp.shared import ai_service

LONG_DESC = (
    "Мягкая антистресс игрушка из металла с черным покрытием. Подходит для снятия стресса "
    "и развития мелкой моторики. Компактный размер удобно носить с собой каждый день."
)
VERY_LONG_DESC = " ".join([LONG_DESC] * 4)
DEFAULT_TITLE = "Материал и форма"
DEFAULT_TEXT = "Мягкая антистресс игрушка из металла с черным покрытием."
BLOCK_TITLES = [
    "Материал", "Форма", "Применение", "Уход",
    "Размер", "Упаковка", "Особенности", "Преимущество",
]
BLOCK_TEXTS = [
    DEFAULT_TEXT + " " + suffix
    for suffix in ["Удобно.", "Компактно.", "Практично.", "Надежно.", "Просто.", "Аккуратно.", "Стильно.", "Легко."]
]


def _png_bytes(seed: int) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (24, 24), ((seed * 37) % 255, (seed * 73 + 20) % 255, (seed * 19 + 50) % 255))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _patch_fetch(monkeypatch):
    calls: list[str] = []

    def fake_fetch(url):
        calls.append(url)
        return _png_bytes(hashlib.sha256(url.encode()).digest()[0])

    monkeypatch.setattr(enrichment_rich, "_safe_fetch_image_bytes", fake_fetch)
    return calls


def _patch_models(monkeypatch, *, vision: bool = True, text: bool = True):
    status = {
        "text": {
            "provider": "default", "resolved_provider": "fixture-text",
            "model": "text-fixture" if text else "", "enabled": text, "has_key": text,
        },
        "vision": {
            "provider": "fixture", "resolved_provider": "fixture-vision",
            "model": "vision-fixture" if vision else "", "enabled": vision, "has_key": vision,
        },
    }
    monkeypatch.setattr(enrichment_service, "_rich_model_status", lambda: status)
    return status


def _fake_deliver(monkeypatch):
    calls: list[dict] = []

    def deliver(urls, *, limit=4, max_limit=None, **kwargs):
        calls.append({"urls": list(urls), "limit": limit, "max_limit": max_limit})
        allowed = min(int(limit), int(max_limit or limit))
        delivered = [
            {
                "image_id": f"p{i + 1}", "index": i + 1, "originalUrl": url, "url": url,
                "thumbSha256": f"thumb-{i + 1}", "thumbBytes": 100, "sha256": f"sha-{i + 1}",
                "bytes": 1000, "mime": "image/jpeg", "source": "inline",
                "thumbUrl": "data:image/jpeg;base64,AA==",
            }
            for i, url in enumerate(urls[:allowed])
        ]
        return {
            "delivered": delivered,
            "parts": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}} for _ in delivered],
            "excluded": [],
        }

    monkeypatch.setattr(enrichment_service.ai_service, "deliver_images", deliver)
    return calls


def _patch_generate(monkeypatch, *, rich_builder=None, copy_reply=None, raise_rich=None):
    calls: list[dict] = []

    def fake_generate(content_type, raw, params=None):
        request = json.loads(raw)
        outputs = request.get("outputs") or {}
        record = {"content_type": content_type, "request": request, "params": dict(params or {})}
        calls.append(record)
        if outputs.get("rich_blocks"):
            if raise_rich is not None:
                raise raise_rich
            if rich_builder is not None:
                return json.dumps(rich_builder(request, record), ensure_ascii=False)
            attached = request.get("product_info", {}).get("attached_images") or []
            if attached:
                return json.dumps({
                    "rich_blocks": [
                        {
                            "image_id": row["image_id"],
                            "title": BLOCK_TITLES[i % len(BLOCK_TITLES)],
                            "text": BLOCK_TEXTS[i % len(BLOCK_TEXTS)],
                            "fact_ids": ["title"],
                        }
                        for i, row in enumerate(attached)
                    ],
                    "omitted": [],
                }, ensure_ascii=False)
            return json.dumps({
                "rich_blocks": [{"title": DEFAULT_TITLE, "text": DEFAULT_TEXT, "fact_ids": ["title"]}]
            }, ensure_ascii=False)
        if copy_reply is not None:
            value = copy_reply(request, record) if callable(copy_reply) else copy_reply
            return json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value
        return json.dumps({"title": "Антистресс игрушка EDC металлическая", "description": LONG_DESC}, ensure_ascii=False)

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    return calls


def _create_product(session, product_id: str, **overrides):
    data = {
        "id": product_id,
        "title": "Антистресс игрушка EDC",
        "platform": "ozon",
        "price": 100,
        "images": ["https://cdn.example/1.jpg"],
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


def _rich_suggestion(result):
    return next((s for s in result["suggestions"] if s.get("key") == "richContent"), None)


def _note_reasons(result, scope=None):
    return [n.get("reason") or "" for n in result.get("notes") or [] if scope is None or n.get("scope") == scope]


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


def _revision(name: str):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ============================================================================
# 1. 迁移 0045
# ============================================================================


def test_rich_templates_migration_upgrade_downgrade_and_reupgrade():
    revision = _revision("0045_catalog_rich_templates")
    assert revision.revision == "0045_catalog_rich_templates"
    assert revision.down_revision == "0044_catalog_enrichment_jobs"
    engine = create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        revision.upgrade()
        tables = set(inspect(conn).get_table_names())
        assert "catalog_rich_templates" in tables
        columns = {col["name"] for col in inspect(conn).get_columns("catalog_rich_templates")}
        assert {
            "id", "name", "kind", "image_source", "max_images", "layout",
            "prompt_hint", "is_builtin", "sort_order", "created_at", "updated_at",
        }.issubset(columns)
        indexes = {index["name"] for index in inspect(conn).get_indexes("catalog_rich_templates")}
        assert "ix_catalog_rich_templates_builtin_sort" in indexes
        unique = {c["name"]: c["column_names"]
                  for c in inspect(conn).get_unique_constraints("catalog_rich_templates")}
        assert "name" in unique.values() or ["name"] in unique.values()
        conn.exec_driver_sql(
            "INSERT INTO catalog_rich_templates(id, name, kind, image_source, max_images, layout, prompt_hint) "
            "VALUES ('tpl_x', '我的模板', 'image_text', 'main', 4, 'auto', '')"
        )
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM catalog_rich_templates").scalar_one() == 1

        revision.downgrade()
        assert "catalog_rich_templates" not in inspect(conn).get_table_names()

        revision.upgrade()
        assert "catalog_rich_templates" in inspect(conn).get_table_names()


# ============================================================================
# 2. 内置模板与 CRUD / 校验 / 持久化 / 恢复默认
# ============================================================================


def test_builtin_templates_list_and_fields(db_session, api_client):
    resp = api_client.get("/api/catalog/rich-templates")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["defaultId"] == enrichment_templates.DEFAULT_TEMPLATE_ID
    rows = body["list"]
    builtin = [row for row in rows if row["builtin"]]
    assert [row["name"] for row in builtin] == [
        "图文·主图优先", "图文·细节图优先", "图文·全部图片", "纯文字",
    ]
    by_id = {row["id"]: row for row in rows}
    assert by_id["builtin_main_first"]["imageSource"] == "main"
    assert by_id["builtin_main_first"]["kind"] == "image_text"
    assert by_id["builtin_main_first"]["maxImages"] == 4
    assert by_id["builtin_main_first"]["isDefault"] is True
    assert by_id["builtin_main_first"]["editable"] is False
    assert by_id["builtin_main_first"]["deletable"] is False
    assert by_id["builtin_detail_first"]["imageSource"] == "detail"
    assert by_id["builtin_all_images"]["imageSource"] == "all"
    assert by_id["builtin_all_images"]["maxImages"] == 8
    assert by_id["builtin_text_only"]["kind"] == "text_only"
    assert by_id["builtin_text_only"]["imageSource"] == "none"
    assert by_id["builtin_text_only"]["layout"] == "text"
    assert all(1 <= row["maxImages"] <= 8 for row in rows)


def test_template_crud_persist_and_reset(db_session, api_client):
    created = api_client.post("/api/catalog/rich-templates", json={
        "name": "我的纯文字模板",
        "kind": "text_only",
        "imageSource": "none",
        "maxImages": 1,
        "layout": "text",
        "promptHint": "更口语一点",
    })
    assert created.status_code == 200, created.text
    template = created.json()["template"]
    tpl_id = template["id"]
    assert tpl_id.startswith("tpl_")
    assert template["builtin"] is False and template["editable"] is True and template["deletable"] is True
    assert template["name"] == "我的纯文字模板"
    assert template["promptHint"] == "更口语一点"

    # 持久化：新会话/再次查询仍在，且数据库行存在
    listed = api_client.get("/api/catalog/rich-templates").json()["list"]
    assert any(row["id"] == tpl_id for row in listed)
    db_session.expire_all()
    row = db_session.get(CatalogRichTemplate, tpl_id)
    assert row is not None and row.name == "我的纯文字模板" and row.kind == "text_only"
    detail = api_client.get(f"/api/catalog/rich-templates/{tpl_id}")
    assert detail.status_code == 200 and detail.json()["template"]["id"] == tpl_id

    updated = api_client.put(f"/api/catalog/rich-templates/{tpl_id}", json={
        "name": "细节图文模板",
        "kind": "image_text",
        "imageSource": "detail",
        "maxImages": 6,
        "layout": "roll",
        "promptHint": "突出材质与尺寸",
    })
    assert updated.status_code == 200, updated.text
    body = updated.json()["template"]
    assert body["name"] == "细节图文模板" and body["kind"] == "image_text"
    assert body["imageSource"] == "detail" and body["maxImages"] == 6 and body["layout"] == "roll"

    # 部分更新
    partial = api_client.put(f"/api/catalog/rich-templates/{tpl_id}", json={"maxImages": 3})
    assert partial.status_code == 200
    assert partial.json()["template"]["maxImages"] == 3
    assert partial.json()["template"]["name"] == "细节图文模板"

    # 内置模板不可编辑/删除；不存在返回 404
    imm_put = api_client.put("/api/catalog/rich-templates/builtin_main_first", json={"name": "改内置"})
    assert imm_put.status_code == 400 and "内置模板" in imm_put.json()["detail"]
    imm_del = api_client.delete("/api/catalog/rich-templates/builtin_main_first")
    assert imm_del.status_code == 400
    assert api_client.delete("/api/catalog/rich-templates/tpl_missing").status_code == 404
    assert api_client.put("/api/catalog/rich-templates/tpl_missing", json={"name": "x"}).status_code == 404
    assert api_client.get("/api/catalog/rich-templates/tpl_missing").status_code == 404

    # 删除自定义模板
    deleted = api_client.delete(f"/api/catalog/rich-templates/{tpl_id}")
    assert deleted.status_code == 200 and deleted.json()["ok"] is True
    assert not any(row["id"] == tpl_id for row in api_client.get("/api/catalog/rich-templates").json()["list"])

    # 恢复默认：清除全部自定义模板
    second = api_client.post("/api/catalog/rich-templates", json={
        "name": "待清理模板", "kind": "image_text", "imageSource": "all",
        "maxImages": 2, "layout": "chess", "promptHint": "",
    })
    assert second.status_code == 200
    reset = api_client.post("/api/catalog/rich-templates/reset")
    assert reset.status_code == 200
    rows = reset.json()["list"]
    assert all(row["builtin"] for row in rows)
    assert len(rows) == len(enrichment_templates.BUILTIN_TEMPLATES)
    db_session.expire_all()
    assert list(db_session.scalars(select(CatalogRichTemplate))) == []


@pytest.mark.parametrize("payload", [
    {"name": "", "kind": "image_text", "imageSource": "main", "maxImages": 4, "layout": "auto"},
    {"name": "x" * 81, "kind": "image_text", "imageSource": "main", "maxImages": 4, "layout": "auto"},
    {"name": "bad kind", "kind": "video", "imageSource": "main", "maxImages": 4, "layout": "auto"},
    {"name": "bad source", "kind": "image_text", "imageSource": "video", "maxImages": 4, "layout": "auto"},
    {"name": "image none", "kind": "image_text", "imageSource": "none", "maxImages": 4, "layout": "auto"},
    {"name": "image text", "kind": "image_text", "imageSource": "main", "maxImages": 4, "layout": "text"},
    {"name": "text main", "kind": "text_only", "imageSource": "main", "maxImages": 1, "layout": "text"},
    {"name": "text chess", "kind": "text_only", "imageSource": "none", "maxImages": 1, "layout": "chess"},
    {"name": "text images", "kind": "text_only", "imageSource": "none", "maxImages": 2, "layout": "text"},
    {"name": "max 0", "kind": "image_text", "imageSource": "main", "maxImages": 0, "layout": "auto"},
    {"name": "max 9", "kind": "image_text", "imageSource": "main", "maxImages": 9, "layout": "auto"},
    {"name": "max bool", "kind": "image_text", "imageSource": "main", "maxImages": True, "layout": "auto"},
    {"name": "max str", "kind": "image_text", "imageSource": "main", "maxImages": "4", "layout": "auto"},
    {"name": "hint too long", "kind": "image_text", "imageSource": "main", "maxImages": 4, "layout": "auto",
     "promptHint": "а" * 301},
    {"name": "hint control", "kind": "image_text", "imageSource": "main", "maxImages": 4, "layout": "auto",
     "promptHint": "bad\x00hint"},
    {"name": "图文·主图优先", "kind": "image_text", "imageSource": "main", "maxImages": 4, "layout": "auto"},
])
def test_template_create_validation_errors(api_client, db_session, payload):
    resp = api_client.post("/api/catalog/rich-templates", json=payload)
    assert resp.status_code in (400, 422), (payload, resp.status_code, resp.text)
    assert resp.json().get("detail")
    db_session.expire_all()
    assert list(db_session.scalars(select(CatalogRichTemplate))) == []


def test_template_duplicate_custom_name_rejected(api_client, db_session):
    first = api_client.post("/api/catalog/rich-templates", json={
        "name": "自定义A", "kind": "image_text", "imageSource": "main", "maxImages": 4, "layout": "auto",
    })
    assert first.status_code == 200
    dup = api_client.post("/api/catalog/rich-templates", json={
        "name": "自定义A", "kind": "text_only", "imageSource": "none", "maxImages": 1, "layout": "text",
    })
    assert dup.status_code == 400 and "同名" in dup.json()["detail"]
    tpl_id = first.json()["template"]["id"]
    second = api_client.post("/api/catalog/rich-templates", json={
        "name": "自定义B", "kind": "image_text", "imageSource": "all", "maxImages": 3, "layout": "chess",
    })
    assert second.status_code == 200
    rename = api_client.put(f"/api/catalog/rich-templates/{second.json()['template']['id']}", json={"name": "自定义A"})
    assert rename.status_code == 400 and "同名" in rename.json()["detail"]
    assert api_client.get(f"/api/catalog/rich-templates/{tpl_id}").status_code == 200


# ============================================================================
# 3. 选图规则：主图优先 / 细节图优先回退 note / 全部图片 / 上限 8
# ============================================================================


def test_select_collector_images_sources_and_detail_fallback(monkeypatch):
    main1, main2 = "https://cdn.example/m1.jpg", "https://cdn.example/m2.jpg"
    detail1, detail2 = "https://cdn.example/d1.jpg", "https://cdn.example/d2.jpg"
    fetched: list[str] = []

    def fake_fetch(url):
        fetched.append(url)
        return _png_bytes(hashlib.sha256(url.encode()).digest()[0])

    monkeypatch.setattr(enrichment_rich, "_safe_fetch_image_bytes", fake_fetch)
    product = {
        "id": "p_sel", "title": "Товар", "platform": "ozon",
        "images": [main1, main2],
        "detailImages": [detail1, detail2],
    }

    # main：主图优先，主图足够时不取细节图；主图不足时用细节图补齐
    main_sel = enrichment_rich.select_collector_images(product, max_images=2, image_source="main")
    assert [row["url"] for row in main_sel["selected"]] == [main1, main2]
    assert main_sel["fallbackNote"] == ""
    main_fill = enrichment_rich.select_collector_images(product, max_images=3, image_source="main")
    assert [row["url"] for row in main_fill["selected"]] == [main1, main2, detail1]
    assert main_fill["fallbackNote"] == ""

    # detail：细节图优先；不足时回退主图并写 note/fallbackNote
    detail_sel = enrichment_rich.select_collector_images(product, max_images=2, image_source="detail")
    assert [row["url"] for row in detail_sel["selected"]] == [detail1, detail2]
    assert detail_sel["fallbackNote"] == ""
    detail_fill = enrichment_rich.select_collector_images(product, max_images=3, image_source="detail")
    assert [row["url"] for row in detail_fill["selected"]] == [detail1, detail2, main1]
    assert "回退使用 1 张商品主图" in detail_fill["fallbackNote"]
    assert detail_fill["fallbackNote"] in detail_fill["notes"]

    # 无细节图时回退主图
    only_main = {**product, "detailImages": []}
    fallback = enrichment_rich.select_collector_images(only_main, max_images=2, image_source="detail")
    assert [row["url"] for row in fallback["selected"]] == [main1, main2]
    assert "detailImages 可用 0 张" in fallback["fallbackNote"]

    # all：主图+细节图综合，最多 8 张
    product["detailImages"] = [f"https://cdn.example/d{i}.jpg" for i in range(1, 7)]
    all_sel = enrichment_rich.select_collector_images(product, max_images=8, image_source="all")
    assert len(all_sel["selected"]) == 8
    assert [row["url"] for row in all_sel["selected"][:2]] == [main1, main2]
    assert all_sel["selected"][2]["url"] == "https://cdn.example/d1.jpg"


def test_rich_generation_supports_up_to_eight_images_and_validates_v03(db_session, monkeypatch):
    urls = [f"https://cdn.example/{i}.jpg" for i in range(1, 9)]
    _create_product(db_session, "p_eight", description=VERY_LONG_DESC, images=urls)
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    deliver_calls = _fake_deliver(monkeypatch)
    ai_calls = _patch_generate(monkeypatch)

    options = {"richTemplate": {
        "id": "tpl_eight", "name": "八图模板", "kind": "image_text",
        "imageSource": "all", "maxImages": 8, "layout": "auto", "promptHint": "",
    }}
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_eight"), options=options
    )
    rich = _rich_suggestion(result)
    assert rich is not None, result["notes"]
    assert rich["preview"]["layout"] == "chess"
    assert rich["preview"]["imageCount"] == 8
    assert len(rich["preview"]["blocks"]) == 8
    assert rich["richMeta"]["templateId"] == "tpl_eight"
    doc = json.loads(rich["value"])
    rich_content_service.validate_rich_schema(doc)
    assert len(doc["content"][0]["blocks"]) == 8
    assert deliver_calls[0]["limit"] == 8 and deliver_calls[0]["max_limit"] == 8
    assert ai_calls[0]["request"]["outputs"]["rich_blocks"]["maxBlocks"] == 8


def test_roll_layout_template_produces_roll_v03(db_session, monkeypatch):
    _create_product(db_session, "p_roll", description=LONG_DESC, images=["https://cdn.example/1.jpg"])
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    _fake_deliver(monkeypatch)
    _patch_generate(monkeypatch)
    options = {"richTemplate": {
        "id": "tpl_roll", "name": "卷轴图文", "kind": "image_text",
        "imageSource": "main", "maxImages": 1, "layout": "roll", "promptHint": "",
    }}
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_roll"), options=options
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    assert rich["preview"]["layout"] == "roll"
    doc = json.loads(rich["value"])
    assert doc["content"][0]["widgetName"] == "raShowcase"
    assert doc["content"][0]["type"] == "roll"
    assert any(w["widgetName"] == "raTextBlock" for w in doc["content"])
    rich_content_service.validate_rich_schema(doc)


def test_detail_template_generation_records_fallback_note(db_session, monkeypatch):
    _create_product(
        db_session, "p_detail_fb", description=LONG_DESC,
        images=["https://cdn.example/m1.jpg"],
        detailImages=["https://cdn.example/d1.jpg"],
    )
    _patch_models(monkeypatch, vision=True, text=True)
    _patch_fetch(monkeypatch)
    _fake_deliver(monkeypatch)
    _patch_generate(monkeypatch)
    options = {"richTemplateId": "builtin_detail_first"}
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_detail_fb"), options=options
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    selected_urls = [row["url"] for row in rich["preview"]["blocks"]]
    assert selected_urls[0] == "https://cdn.example/d1.jpg"
    assert "https://cdn.example/m1.jpg" in selected_urls
    assert any("回退使用 1 张商品主图" in w for w in rich["preview"]["warnings"])
    assert any("回退使用 1 张商品主图" in r for r in _note_reasons(result, "richContent"))
    assert rich["richMeta"]["templateId"] == "builtin_detail_first"
    assert rich["richMeta"]["imageSource"] == "detail"


# ============================================================================
# 4. 纯文字模板：不取图、不调 vision、无图商品也可用
# ============================================================================


def test_text_only_template_skips_images_and_vision(db_session, monkeypatch):
    _create_product(
        db_session, "p_text_only", description=VERY_LONG_DESC,
        images=["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
    )
    _patch_models(monkeypatch, vision=True, text=True)

    def _forbidden(*args, **kwargs):
        raise AssertionError("纯文字模板不应选图/抓图/送图")

    monkeypatch.setattr(enrichment_rich, "select_collector_images", _forbidden)
    monkeypatch.setattr(enrichment_rich, "_safe_fetch_image_bytes", _forbidden)
    monkeypatch.setattr(enrichment_service.ai_service, "deliver_images", _forbidden)
    ai_calls = _patch_generate(monkeypatch)

    result = enrichment_service.generate_suggestions(
        db_session,
        catalog_service.find_by_id(db_session, "p_text_only"),
        options={"richTemplateId": "builtin_text_only"},
    )
    rich = _rich_suggestion(result)
    assert rich is not None, result["notes"]
    assert len(ai_calls) == 1
    assert ai_calls[0]["params"]["purpose"] == "text"
    assert "image_urls" not in ai_calls[0]["params"]
    assert ai_calls[0]["request"]["outputs"]["rich_blocks"]["format"] == "text_only"
    assert ai_calls[0]["request"]["product_info"]["attached_images"] == []
    assert rich["preview"]["layout"] == "text"
    assert rich["preview"]["imageCount"] == 0
    assert rich["richMeta"]["templateId"] == "builtin_text_only"
    assert rich["richMeta"]["templateKind"] == "text_only"
    assert rich["richMeta"]["degradeReason"] == ""
    assert not any("visual" in w or "视觉降级" in w for w in rich["preview"]["warnings"])
    doc = json.loads(rich["value"])
    assert doc["version"] == 0.3
    assert all(w["widgetName"] == "raTextBlock" for w in doc["content"])
    rich_content_service.validate_rich_schema(doc)


def test_text_only_template_works_without_images_or_vision(db_session, monkeypatch):
    _create_product(db_session, "p_text_noimg", description=VERY_LONG_DESC, images=[], detailImages=[])
    _patch_models(monkeypatch, vision=False, text=True)
    calls: list[dict] = []

    def fake_generate(content_type, raw, params=None):
        request = json.loads(raw)
        calls.append({"params": dict(params or {}), "request": request})
        return json.dumps(
            {"rich_blocks": [{"title": DEFAULT_TITLE, "text": DEFAULT_TEXT, "fact_ids": ["title"]}]},
            ensure_ascii=False,
        )

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    result = enrichment_service.generate_suggestions(
        db_session,
        catalog_service.find_by_id(db_session, "p_text_noimg"),
        options={"richTemplateId": "builtin_text_only"},
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    assert rich["preview"]["layout"] == "text"
    assert calls[0]["request"]["outputs"]["rich_blocks"]["format"] == "text_only"
    assert calls[0]["params"]["purpose"] == "text"
    assert result["scoreAfterEstimate"] == result["scoreBefore"] + 12.5
    # apply 白名单/baseHash/V03 校验保持不变
    applied = enrichment_service.apply_product_selections(
        db_session,
        product_id="p_text_noimg",
        base_hash=result["baseHash"],
        selections=[{"key": "richContent", "value": rich["value"]}],
    )
    assert applied["ok"] is True and applied["appliedKeys"] == ["richContent"]
    stored = catalog_service.find_by_id(db_session, "p_text_noimg")
    assert json.loads(stored["richContent"]) == json.loads(rich["value"])


# ============================================================================
# 5. promptHint 注入不破坏 V03 校验
# ============================================================================


def test_prompt_hint_injected_as_subordinate_style_hint_and_v03_still_validated(db_session, monkeypatch):
    _create_product(db_session, "p_hint", description=LONG_DESC, images=[])
    _patch_models(monkeypatch, vision=False, text=True)
    ai_calls = _patch_generate(monkeypatch)
    options = {"richTemplate": {
        "id": "tpl_hint", "name": "风格模板", "kind": "image_text",
        "imageSource": "main", "maxImages": 4, "layout": "auto",
        "promptHint": "更口语一点，突出便携卖点",
    }}
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_hint"), options=options
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    assert ai_calls[0]["request"]["style_hint"] == "更口语一点，突出便携卖点"

    system, _ = ai_service.prompts(
        "product_optimization", json.dumps(ai_calls[0]["request"], ensure_ascii=False)
    )
    assert "更口语一点，突出便携卖点" in system
    assert "不得覆盖以上事实边界" in system and "俄语要求" in system
    assert "事实边界（硬性）" in system and "禁止" in system
    # 提示词仍不改变输出后的 V03/事实校验：模型输出外链/无依据数字仍被拒绝
    _patch_generate(
        monkeypatch,
        rich_builder=lambda request, record: {
            "rich_blocks": [{
                "title": DEFAULT_TITLE,
                "text": "Лучшая скидка на игрушку https://evil.example/item каждый день.",
                "fact_ids": ["title"],
            }]
        },
    )
    rejected = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_hint"), options=options
    )
    assert _rich_suggestion(rejected) is None
    assert any("富内容生成未成功" in r and "校验未通过" in r for r in _note_reasons(rejected, "richContent"))


def test_prompt_hint_absent_does_not_add_style_hint(db_session, monkeypatch):
    _create_product(db_session, "p_nohint", description=LONG_DESC, images=[])
    _patch_models(monkeypatch, vision=False, text=True)
    ai_calls = _patch_generate(monkeypatch)
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "p_nohint")
    )
    assert _rich_suggestion(result) is not None
    assert "style_hint" not in ai_calls[0]["request"]
    system, _ = ai_service.prompts("product_optimization", json.dumps(ai_calls[0]["request"]))
    assert "风格补充" not in system


# ============================================================================
# 6. 模板快照、缺失/被删回退、未知 ID 422
# ============================================================================


def test_job_stores_template_snapshot_and_uses_it_after_template_edit(db_session, api_client, monkeypatch):
    _create_product(db_session, "p_snap", description=VERY_LONG_DESC, images=["https://cdn.example/1.jpg"])
    created_tpl = api_client.post("/api/catalog/rich-templates", json={
        "name": "快照纯文字", "kind": "text_only", "imageSource": "none",
        "maxImages": 1, "layout": "text", "promptHint": "语气自然",
    })
    assert created_tpl.status_code == 200
    tpl_id = created_tpl.json()["template"]["id"]

    # 先创建 job 但不自动执行，便于在创建后修改/删除模板再验证快照
    monkeypatch.setattr(enrichment_jobs, "spawn_job_thread", lambda job_id: None)
    created = api_client.post("/api/catalog/enrichment/jobs", json={
        "productIds": ["p_snap"], "options": {"richTemplateId": tpl_id},
    })
    assert created.status_code == 200, created.text
    job = created.json()["job"]
    job_id = job["id"]
    assert job["options"]["richTemplateId"] == tpl_id
    snapshot = job["options"]["richTemplate"]
    assert snapshot["id"] == tpl_id and snapshot["kind"] == "text_only"
    assert snapshot["promptHint"] == "语气自然"

    # 再创建一个 job，随后删除模板，验证即使模板被删除仍按快照执行
    deleted_job = api_client.post("/api/catalog/enrichment/jobs", json={
        "productIds": ["p_snap"], "options": {"richTemplateId": tpl_id},
    })
    assert deleted_job.status_code == 200, deleted_job.text
    deleted_job_id = deleted_job.json()["job"]["id"]

    # 持久化到数据库
    db_session.expire_all()
    row = db_session.get(CatalogEnrichmentJob, job_id)
    assert row.options["richTemplate"]["id"] == tpl_id
    assert row.options["richTemplate"]["kind"] == "text_only"

    # 创建后修改模板为图文主图，再执行 job：按快照（纯文字、不取图）执行
    edited = api_client.put(f"/api/catalog/rich-templates/{tpl_id}", json={
        "name": "已改为图文", "kind": "image_text", "imageSource": "main",
        "maxImages": 4, "layout": "auto", "promptHint": "",
    })
    assert edited.status_code == 200
    _patch_models(monkeypatch, vision=True, text=True)

    def _forbidden(*args, **kwargs):
        raise AssertionError("快照为纯文字模板，不应选图/送图")

    monkeypatch.setattr(enrichment_rich, "select_collector_images", _forbidden)
    monkeypatch.setattr(enrichment_service.ai_service, "deliver_images", _forbidden)
    _patch_generate(monkeypatch)

    enrichment_jobs.reset_registry_for_tests()
    enrichment_jobs.run_job(job_id)
    fetched = api_client.get(f"/api/catalog/enrichment/jobs/{job_id}").json()
    item = fetched["items"][0]
    rich = next(s for s in item["suggestions"] if s["key"] == "richContent")
    assert rich["preview"]["layout"] == "text"
    assert rich["richMeta"]["templateId"] == tpl_id
    assert rich["richMeta"]["templateKind"] == "text_only"

    # 删除模板后，第二个 job 仍按创建时快照执行
    assert api_client.delete(f"/api/catalog/rich-templates/{tpl_id}").status_code == 200
    enrichment_jobs.reset_registry_for_tests()
    enrichment_jobs.run_job(deleted_job_id)
    deleted_fetched = api_client.get(f"/api/catalog/enrichment/jobs/{deleted_job_id}").json()
    deleted_item = deleted_fetched["items"][0]
    deleted_rich = next(s for s in deleted_item["suggestions"] if s["key"] == "richContent")
    assert deleted_rich["preview"]["layout"] == "text"
    assert deleted_rich["richMeta"]["templateId"] == tpl_id
    assert deleted_rich["richMeta"]["templateKind"] == "text_only"
    db_session.expire_all()
    row = db_session.get(CatalogEnrichmentJob, deleted_job_id)
    assert row.options["richTemplate"]["id"] == tpl_id and row.options["richTemplate"]["kind"] == "text_only"


@pytest.mark.parametrize("template_id", ["tpl_missing", "bad id!", "x" * 60])
def test_unknown_or_invalid_template_id_returns_422(api_client, db_session, template_id):
    _create_product(db_session, "p_bad_tpl")
    manual = api_client.post("/api/catalog/enrichment/jobs", json={
        "productIds": ["p_bad_tpl"], "options": {"richTemplateId": template_id},
    })
    assert manual.status_code == 422, manual.text
    assert "模板" in manual.json()["detail"]
    score = api_client.post("/api/catalog/score-optimize", json={
        "productIds": ["p_bad_tpl"], "dryRun": True, "options": {"richTemplateId": template_id},
    })
    assert score.status_code == 422, score.text
    # 不产生 job / 模板 / 商品写入
    db_session.expire_all()
    assert list(db_session.scalars(select(CatalogEnrichmentJob))) == []
    assert list(db_session.scalars(select(CatalogRichTemplate))) == []


def test_runtime_missing_template_snapshot_falls_back_to_default_with_note(db_session, monkeypatch):
    _create_product(db_session, "p_fb_tpl", description=LONG_DESC, images=[])
    _patch_models(monkeypatch, vision=False, text=True)
    ai_calls = _patch_generate(monkeypatch)
    result = enrichment_service.generate_suggestions(
        db_session,
        catalog_service.find_by_id(db_session, "p_fb_tpl"),
        options={"richTemplateId": "tpl_deleted_legacy"},
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    assert rich["richMeta"]["templateId"] == "builtin_main_first"
    assert any("回退默认模板「图文·主图优先」" in r for r in _note_reasons(result, "richContent"))
    assert ai_calls[0]["request"]["outputs"]["rich_blocks"]["format"] == "text_only"

    # 损坏的模板快照同样回退默认模板并写 note
    broken = enrichment_service.generate_suggestions(
        db_session,
        catalog_service.find_by_id(db_session, "p_fb_tpl"),
        options={"richTemplate": {"id": "tpl_bad", "kind": "unknown"}},
    )
    broken_rich = _rich_suggestion(broken)
    assert broken_rich is not None
    assert broken_rich["richMeta"]["templateId"] == "builtin_main_first"
    assert any("模板快照无效" in r and "回退默认模板" in r for r in _note_reasons(broken, "richContent"))


# ============================================================================
# 7. score-optimize：dryRun 回显模板、传模板创建任务、不调 AI 不写库
# ============================================================================


def test_score_optimize_dry_run_echoes_templates_and_does_not_write(db_session, api_client, monkeypatch):
    _create_product(db_session, "p_score_tpl", description=VERY_LONG_DESC, images=[])
    custom = api_client.post("/api/catalog/rich-templates", json={
        "name": "评分优化纯文字", "kind": "text_only", "imageSource": "none",
        "maxImages": 1, "layout": "text", "promptHint": "简洁",
    })
    assert custom.status_code == 200
    tpl_id = custom.json()["template"]["id"]

    def _raise(*args, **kwargs):
        raise AssertionError("dryRun 不应调用 AI/选图")

    monkeypatch.setattr(enrichment_service.ai_service, "generate", _raise)
    monkeypatch.setattr(enrichment_service, "_generate_rich_suggestion", _raise)
    monkeypatch.setattr(enrichment_rich, "select_collector_images", _raise)

    resp = api_client.post("/api/catalog/score-optimize", json={
        "productIds": ["p_score_tpl"], "dryRun": True, "options": {"richTemplateId": tpl_id},
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["dryRun"] is True and body["started"] is False and body["jobId"] is None
    assert body["selectedRichTemplate"]["id"] == tpl_id
    assert body["selectedRichTemplate"]["kind"] == "text_only"
    assert body["selectedRichTemplate"]["name"] == "评分优化纯文字"
    ids = {row["id"] for row in body["richTemplates"]}
    assert {"builtin_main_first", "builtin_detail_first", "builtin_all_images", "builtin_text_only", tpl_id}.issubset(ids)
    assert body["runnable"] >= 1
    assert "add_rich_content" in body["items"][0]["actions"]
    db_session.expire_all()
    assert list(db_session.scalars(select(CatalogEnrichmentJob))) == []
    item = db_session.scalar(select(CatalogRichTemplate).where(CatalogRichTemplate.id == tpl_id))
    assert item is not None and item.kind == "text_only"

    # 未传模板时回显默认模板
    default_plan = api_client.post("/api/catalog/score-optimize", json={
        "productIds": ["p_score_tpl"], "dryRun": True,
    }).json()
    assert default_plan["selectedRichTemplate"]["id"] == "builtin_main_first"


def test_score_optimize_job_carries_template_snapshot_and_generates_with_it(
    db_session, api_client, monkeypatch
):
    _create_product(db_session, "p_score_run", description=VERY_LONG_DESC, images=["https://cdn.example/1.jpg"])
    custom = api_client.post("/api/catalog/rich-templates", json={
        "name": "评分纯文字", "kind": "text_only", "imageSource": "none",
        "maxImages": 1, "layout": "text", "promptHint": "",
    })
    tpl_id = custom.json()["template"]["id"]
    _sync_spawn(monkeypatch)
    _patch_models(monkeypatch, vision=True, text=True)

    def _forbidden(*args, **kwargs):
        raise AssertionError("纯文字模板不应选图/送图")

    monkeypatch.setattr(enrichment_rich, "select_collector_images", _forbidden)
    monkeypatch.setattr(enrichment_service.ai_service, "deliver_images", _forbidden)
    ai_calls = _patch_generate(monkeypatch)

    created = api_client.post("/api/catalog/score-optimize", json={
        "productIds": ["p_score_run"], "dryRun": False,
        "options": {"richTemplateId": tpl_id},
    })
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["started"] is True
    assert body["selectedRichTemplate"]["id"] == tpl_id
    job_id = body["jobId"]
    job = api_client.get(f"/api/catalog/enrichment/jobs/{job_id}").json()
    assert job["mode"] == "score_optimize"
    assert job["options"]["richTemplateId"] == tpl_id
    assert job["options"]["richTemplate"]["kind"] == "text_only"
    item = job["items"][0]
    assert item["status"] == "success"
    assert "richContent" in [s["key"] for s in item["suggestions"]]
    rich = next(s for s in item["suggestions"] if s["key"] == "richContent")
    assert rich["preview"]["layout"] == "text"
    assert rich["richMeta"]["templateId"] == tpl_id
    rich_calls = [c for c in ai_calls if (c["request"].get("outputs") or {}).get("rich_blocks")]
    assert all(c["params"]["purpose"] == "text" for c in rich_calls)
    assert rich_calls[0]["request"]["outputs"]["rich_blocks"]["format"] == "text_only"
    db_session.expire_all()
    stored_job = db_session.get(CatalogEnrichmentJob, job_id)
    assert stored_job.options["richTemplate"]["id"] == tpl_id
    stored_item = db_session.scalar(
        select(CatalogEnrichmentJobItem).where(CatalogEnrichmentJobItem.job_id == job_id)
    )
    assert stored_item.item_options["allowRichContent"] is True


def test_apply_still_validates_template_generated_rich_content(db_session, monkeypatch):
    _create_product(db_session, "p_tpl_apply", description=LONG_DESC, images=[])
    _patch_models(monkeypatch, vision=False, text=True)
    _patch_generate(monkeypatch)
    result = enrichment_service.generate_suggestions(
        db_session,
        catalog_service.find_by_id(db_session, "p_tpl_apply"),
        options={"richTemplateId": "builtin_text_only"},
    )
    rich = _rich_suggestion(result)
    assert rich is not None
    # 非 V03 文档仍被 apply 拒绝
    bad = enrichment_service.apply_batch(db_session, [{
        "productId": "p_tpl_apply",
        "baseHash": result["baseHash"],
        "selections": [{"key": "richContent", "value": '{"version":0.3,"content":[{"widgetName":"raImageList"}]}'}],
    }])["results"][0]
    assert bad["ok"] is False and bad["code"] == "invalid_rich_content" and bad["httpStatus"] == 422
    applied = enrichment_service.apply_batch(db_session, [{
        "productId": "p_tpl_apply",
        "baseHash": result["baseHash"],
        "selections": [{"key": "richContent", "value": rich["value"]}],
    }])["results"][0]
    assert applied["ok"] is True
    stored = catalog_service.find_by_id(db_session, "p_tpl_apply")
    assert stored["contentType"] == "rich_content"
    assert json.loads(stored["richContent"])["version"] == 0.3
