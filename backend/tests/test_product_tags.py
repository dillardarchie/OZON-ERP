"""统一标签（hashtags/tags/attributes[23171]）与两条入口落库回归测试。

覆盖：
1. 统一 helper：normalize / format / parse / sync（替换、清空、幂等）
2. 导入采集箱 payload：hashtags/tags + 格式化 23171 + entrySource
3. 直接上架：补全完整写回、payload 与 DB 一致、Ozon 提交失败仍保留草稿
4. 编辑保存 update_product：同步 23171、回显、清空
5. 重新导入 _merge_existing：新标签刷新并覆盖旧值/手工标签
6. 发布 payload：新 hashtags 优先，旧商品仅 23171 可回退，persist 不留重复
7. 历史回填：只读 mock 响应、dry-run/apply/幂等、不动发布任务

全部使用内存 SQLite；Ozon 读写接口均被 mock，不访问外网/主库。
"""
from __future__ import annotations

import copy
from contextlib import contextmanager

from erp.modules.catalog import service as catalog_service
from erp.modules.catalog import tags as tag_rules
from erp.modules.publish import backfill_tags
from erp.modules.publish import payload as payload_assembly
from erp.modules.publish import service as publish_service
from erp.modules.publish.models import PublishTask
from erp.modules.selection import service as selection_service
from erp.shared.ozon_client import OzonAPIError
from tests.test_attribute_status import (
    _create_selection_asset,
    _enriched_payload,
    _forbid_network,
)
from tests.test_publish_attributes_pipeline import (
    PRODUCT_ID,
    REAL_DESCRIPTION,
    _create_product,
    _seed_category,
)

OBSERVED_TAGS = [
    "Сквиш",
    "Йо йо",
    "Шар-трансформер",
    "Ферромагнитная жидкость",
    "Симпл димпл",
    "Поп иты",
    "Снаперс",
    "Скейт парк",
    "Сквиши",
    "Yo Yo",
]
OBSERVED_HASHTAG_TEXT = (
    "#Сквиш #Йо #йо #Шар_трансформер #Ферромагнитная #жидкость #Симпл #димпл "
    "#Поп #иты #Снаперс #Скейт #парк #Сквиши #Yo"
)
OZON_TAG_STRING = "#антистресс #EDC #Шар_трансформер #Йо #йо #Yo"
OZON_TAG_ENTRIES = ["антистресс", "EDC", "Шар_трансформер", "Йо", "йо", "Yo"]


def _tag_attrs(attributes):
    return [attr for attr in (attributes or []) if tag_rules.is_tag_attribute(attr)]


# ===== 1. 统一 helper =====


def test_normalize_tags_strips_prefix_dedupes_and_truncates():
    assert tag_rules.normalize_tags(None) == []
    assert tag_rules.normalize_tags("") == []
    assert tag_rules.normalize_tags("  #Сквиш   Йо йо , Шар-трансформер；Сквиш ") == [
        "Сквиш",
        "Йо",
        "йо",
        "Шар-трансформер",
    ]
    # 列表元素保持原始词条形式，仅去前导 #、合并空白、按出现顺序去重（大小写敏感）
    assert tag_rules.normalize_tags([
        "#Сквиш",
        "Йо йо",
        " Йо   йо ",
        "Шар-трансформер",
        "Сквиш",
        "",
        None,
        "A",
        "a",
    ]) == ["Сквиш", "Йо йо", "Шар-трансформер", "A", "a"]
    many = [f"tag{i}" for i in range(45)]
    assert tag_rules.normalize_tags(many) == many[:30]
    assert tag_rules.normalize_tags({"value": "#a #b"}) == ["a", "b"]


def test_format_ozon_hashtags_matches_observed_output():
    assert tag_rules.format_ozon_hashtags(OBSERVED_TAGS) == OBSERVED_HASHTAG_TEXT
    # 兼容旧入口也走同一实现
    assert payload_assembly._format_ozon_hashtags(OBSERVED_TAGS) == OBSERVED_HASHTAG_TEXT
    # 去重（#Йо / #йо 大小写不同均保留）、- → _、最多 30 个 token
    assert tag_rules.format_ozon_hashtags(["Йо", "йо", "Йо"]) == "#Йо #йо"
    assert tag_rules.format_ozon_hashtags(["#a-b", "a b"]) == "#a_b #a #b"
    many = [f"t{i}" for i in range(40)]
    formatted = tag_rules.format_ozon_hashtags(many).split()
    assert len(formatted) == 30
    assert formatted[0] == "#t0" and formatted[-1] == "#t29"


def test_format_ozon_hashtags_cleans_fixture_73_quotes_parentheses_and_punctuation():
    formatted = tag_rules.format_ozon_hashtags([
        'Сувениры "подкова"',
        "Антистресс (жидкие часы)!",
        '!!!',
        'Йо,йо',
    ])
    assert formatted == '#Сувениры #подкова #Антистресс #жидкие #часы #Йойо'
    assert all(
        char == '#' or char == '_' or char.isalnum() or char.isspace()
        for char in formatted
    )


def test_parse_ozon_hashtags_roundtrips_and_handles_legacy():
    assert tag_rules.parse_ozon_hashtags(OZON_TAG_STRING) == OZON_TAG_ENTRIES
    assert tag_rules.parse_ozon_hashtags("#Шар_трансформер") == ["Шар_трансформер"]
    # 再格式化与 Ozon 23171 逐字符一致
    assert tag_rules.format_ozon_hashtags(
        tag_rules.parse_ozon_hashtags(OZON_TAG_STRING)
    ) == OZON_TAG_STRING
    # 属性 dict / values（历史回填真实结构）
    assert tag_rules.parse_ozon_hashtags({"value": "#a #b"}) == ["a", "b"]
    assert tag_rules.parse_ozon_hashtags(
        {"values": [{"value": "#a #b"}]}
    ) == ["a", "b"]
    # 历史未格式化裸词串：解析后再格式化补上 # 并保持 - → _
    legacy = "Сквиш Йо йо Шар-трансформер"
    assert tag_rules.parse_ozon_hashtags(legacy) == [
        "Сквиш",
        "Йо",
        "йо",
        "Шар-трансформер",
    ]
    assert tag_rules.format_ozon_hashtags(
        tag_rules.parse_ozon_hashtags(legacy)
    ) == "#Сквиш #Йо #йо #Шар_трансформер"


def test_sync_product_tags_replaces_clears_and_is_idempotent():
    product = {
        "attributes": [
            {"id": 85, "name": "Бренд", "dictionary_value_id": 126745801},
            {"id": 23171, "name": "Хештеги", "value": "#старый"},
            {"id": 4191, "name": "Описание", "value": "desc"},
            {"id": "23171", "name": "Хештеги", "value": "#дубль"},
        ],
        "tagList": ["old"],
    }

    clean = tag_rules.sync_product_tags(product, ["#Сквиш", "Йо йо", "Сквиш"])
    assert clean == ["Сквиш", "Йо йо"]
    assert product["hashtags"] == ["Сквиш", "Йо йо"]
    assert product["tags"] == ["Сквиш", "Йо йо"]
    assert product["tagList"] == ["Сквиш", "Йо йо"]
    tag_attrs = _tag_attrs(product["attributes"])
    assert len(tag_attrs) == 1
    expected = "#Сквиш #Йо #йо"
    assert tag_attrs[0] == {
        "id": 23171,
        "name": "Хештеги",
        "value": expected,
        "values": [{"value": expected}],
    }
    # 保留原 23171 位置，其余属性顺序不变
    assert [a["id"] for a in product["attributes"]] == [85, 23171, 4191]

    snapshot = copy.deepcopy(product)
    tag_rules.sync_product_tags(product, product["hashtags"])
    assert product == snapshot

    tag_rules.sync_product_tags(product, [])
    assert product["hashtags"] == []
    assert product["tags"] == []
    assert product["tagList"] == []
    assert _tag_attrs(product["attributes"]) == []
    assert [a["id"] for a in product["attributes"]] == [85, 4191]


def test_ozon_hashtag_attribute_values_structure():
    attr = tag_rules.ozon_hashtag_attribute(["Шар-трансформер", "Йо йо"])
    assert attr["id"] == 23171
    assert attr["name"] == "Хештеги"
    assert attr["value"] == "#Шар_трансформер #Йо #йо"
    assert attr["values"] == [{"value": "#Шар_трансформер #Йо #йо"}]
    assert tag_rules.ozon_hashtag_attribute([]) is None


# ===== 2. 导入采集箱路径 =====


def test_selection_import_payload_writes_tags_and_formatted_23171(
    api_env, db_session, monkeypatch
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(
        db_session,
        asset_id="asset-tags-import",
        sku="5068825599",
        offer_id="777000199",
    )
    db_session.commit()
    enriched = {
        "5068825599": {
            **_enriched_payload(),
            "tags": ["#Сквиш", "Йо йо", "Шар-трансформер", "Йо йо"],
        }
    }

    converted = selection_service.assets_to_catalog(
        db_session, [asset.id], enrich=False, enriched_by_sku=enriched
    )
    assert converted["converted"] == 1
    product_id = converted["products"][0]["productId"]
    db_session.commit()

    stored = catalog_service.find_by_id(db_session, product_id)
    expected_tags = ["Сквиш", "Йо йо", "Шар-трансформер"]
    assert stored["hashtags"] == expected_tags
    assert stored["tags"] == expected_tags
    assert stored["entrySource"] == "selection_import"

    tag_attrs = _tag_attrs(stored["attributes"])
    assert len(tag_attrs) == 1
    expected_text = "#Сквиш #Йо #йо #Шар_трансформер"
    assert tag_attrs[0]["value"] == expected_text
    assert tag_attrs[0]["values"] == [{"value": expected_text}]

    # 导入采集箱路径不自动发布、不创建发布任务
    assert stored["status"] == "unpublished"
    assert db_session.query(PublishTask).filter_by(product_id=product_id).count() == 0


def test_asset_to_catalog_payload_tags_are_normalized_without_duplicates(api_env, db_session):
    asset = _create_selection_asset(db_session)
    payload = selection_service._asset_to_catalog_payload(
        None,
        asset,
        source=None,
        enriched={
            "title": "t",
            "tags": ["#a", "Йо йо", "a", "Шар-трансформер"],
        },
    )
    assert payload["hashtags"] == ["a", "Йо йо", "Шар-трансформер"]
    assert payload["tags"] == ["a", "Йо йо", "Шар-трансформер"]
    assert payload["entrySource"] == "selection_import"
    tag_attrs = _tag_attrs(payload["attributes"])
    assert len(tag_attrs) == 1
    assert tag_attrs[0]["value"] == "#a #Йо #йо #Шар_трансформер"
    assert tag_attrs[0]["values"] == [{"value": "#a #Йо #йо #Шар_трансформер"}]


# ===== 3. 直接上架路径 =====


def _enricher_payload():
    return {
        "images": [
            "https://cdn.example/1.jpg",
            "https://cdn.example/2.jpg",
            "https://cdn.example/3.jpg",
        ],
        "description": REAL_DESCRIPTION,
        "richContent": (
            '{"content":[{"widgetName":"raTextBlock",'
            '"text":{"content":["Привет из rich"]}}]}'
        ),
        "videos": [
            "https://cdn.example/v1.mp4",
            "https://cdn.example/v2.mp4",
        ],
        "tags": list(OBSERVED_TAGS),
        "title": "Антистресс игрушка EDC",
        "characteristics": [
            {"title": "Вид антистресс-игрушки", "value": "Пенспиннинг"},
            {"title": "Материал", "value": "Металл"},
            {"title": "Цвет", "value": "Рисунок в клетку , 1 шт."},
        ],
        "categoryPath": "玩具 / 抗压玩具 / 测试",
    }


def test_direct_publish_writes_full_enriched_draft_and_payload_matches_db(
    api_env, db_session, monkeypatch
):
    _seed_category(db_session)
    _create_product(
        db_session,
        description="",
        images=["https://cdn.example/1.jpg"],
        attributes=[{
            "id": 9048,
            "name": "型号名称",
            "value": "AI-2739478196",
            "values": [{"value": "AI-2739478196"}],
        }],
        hashtags=[],
        tags=[],
    )
    enr = _enricher_payload()
    calls = []

    def fake_fetch(sku):
        calls.append(sku)
        return enr

    monkeypatch.setattr(
        "erp.shared.ozon_enricher.fetch_product_full_detail", fake_fetch
    )
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)

    items, diagnostics = publish_service._prepare_product_for_publish(
        db_session, product, publish_mode="merge", price_offset=0
    )
    assert diagnostics["valid"], diagnostics.get("errors")
    assert calls == ["2739478196"]

    stored = catalog_service.find_by_id(db_session, PRODUCT_ID)
    expected_tags = tag_rules.normalize_tags(OBSERVED_TAGS)
    assert stored["hashtags"] == expected_tags
    assert stored["tags"] == expected_tags
    assert stored["entrySource"] == "direct_publish"

    assert stored["images"] == enr["images"]
    assert stored["detailImages"] == enr["images"][1:]
    assert stored["description"] == REAL_DESCRIPTION
    assert stored["richContent"] and "Привет из rich" in stored["richContent"]
    assert stored["videos"] == enr["videos"]
    assert stored["coverVideoUrl"] == enr["videos"][0]
    assert stored["videoList"] == enr["videos"][1:]
    assert stored["categoryPath"] == enr["categoryPath"]
    assert stored["characteristics"]
    assert any(c.get("title") == "Материал" for c in stored["characteristics"])

    stored_attrs = {attr["id"]: attr for attr in stored["attributes"]}
    tag_attrs = _tag_attrs(stored["attributes"])
    assert len(tag_attrs) == 1
    assert tag_attrs[0]["value"] == OBSERVED_HASHTAG_TEXT
    assert tag_attrs[0]["values"] == [{"value": OBSERVED_HASHTAG_TEXT}]
    # v1.4.0 映射结果继续保留
    assert stored_attrs[22576]["dictionary_value_id"] == 971890856
    assert stored_attrs[4975]["dictionary_value_ids"] == [61936]
    assert stored_attrs[10097]["value"] == "Рисунок в клетку"
    assert stored_attrs[7188]["value"] == "1"
    assert stored_attrs[85]["dictionary_value_id"] == 126745801
    assert stored_attrs[8229]["dictionary_value_id"] == 972055032
    assert stored_attrs[4389]["dictionary_value_id"] == 90296
    assert 10096 not in stored_attrs

    # payload 与 DB 是同一份同步后的字段
    item_attrs = {attr["id"]: attr["values"] for attr in items[0]["attributes"]}
    assert item_attrs[23171] == [{"value": OBSERVED_HASHTAG_TEXT}]
    assert product["hashtags"] == expected_tags
    product_tag_attrs = _tag_attrs(product["attributes"])
    assert len(product_tag_attrs) == 1
    assert product_tag_attrs[0]["value"] == OBSERVED_HASHTAG_TEXT

def test_direct_publish_triggers_enrichment_when_only_tags_missing(
    api_env, db_session, monkeypatch
):
    _seed_category(db_session)
    _create_product(db_session, hashtags=[], tags=[])
    calls = []

    def fake_fetch(sku):
        calls.append(sku)
        return {"tags": ["#EDC", "Антистресс"]}

    monkeypatch.setattr(
        "erp.shared.ozon_enricher.fetch_product_full_detail", fake_fetch
    )
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)
    items, diagnostics = publish_service._prepare_product_for_publish(
        db_session, product, publish_mode="merge", price_offset=0
    )
    assert diagnostics["valid"], diagnostics.get("errors")
    # 图/描述已齐全，仅标签为空也必须触发补全
    assert calls == ["2739478196"]

    stored = catalog_service.find_by_id(db_session, PRODUCT_ID)
    assert stored["hashtags"] == ["EDC", "Антистресс"]
    assert stored["tags"] == ["EDC", "Антистресс"]
    assert stored["description"] == REAL_DESCRIPTION
    assert len(stored["images"]) == 2
    tag_attrs = _tag_attrs(stored["attributes"])
    assert len(tag_attrs) == 1
    assert tag_attrs[0]["value"] == "#EDC #Антистресс"
    item_attrs = {attr["id"]: attr["values"] for attr in items[0]["attributes"]}
    assert item_attrs[23171] == [{"value": "#EDC #Антистресс"}]


def test_execute_task_ozon_failure_keeps_enriched_draft(api_env, db_session, monkeypatch):
    _seed_category(db_session)
    _create_product(
        db_session,
        description="",
        images=["https://cdn.example/1.jpg"],
        attributes=[{
            "id": 9048,
            "name": "型号名称",
            "value": "AI-2739478196",
            "values": [{"value": "AI-2739478196"}],
        }],
        hashtags=[],
        tags=[],
    )
    enr = _enricher_payload()
    monkeypatch.setattr(
        "erp.shared.ozon_enricher.fetch_product_full_detail", lambda sku: enr
    )
    monkeypatch.setattr(
        publish_service, "_store_creds", lambda session, store_id: ("cid-test", "key-test", "")
    )
    submitted = []

    def fake_import(items, client_id=None, api_key=None):
        submitted.append(items)
        raise OzonAPIError("mock Ozon submit failure", 400)

    monkeypatch.setattr(publish_service.ozon_client, "import_products", fake_import)

    from erp.modules.store.models import Store
    db_session.add(Store(id=1, store_id="tag-test"))
    task = PublishTask(
        id="task-tag-fail-1",
        product_id=PRODUCT_ID,
        store_id=1,
        platform="ozon",
        status="pending",
        publish_mode="merge",
        price_offset=0,
        progress={},
    )
    db_session.add(task)
    db_session.flush()

    @contextmanager
    def test_scope():
        yield db_session

    monkeypatch.setattr(publish_service, "session_scope", test_scope)
    publish_service._execute_task(task.id)

    assert task.status == "failed"
    assert "mock Ozon submit failure" in (task.error or "")
    assert len(submitted) == 1

    stored = catalog_service.find_by_id(db_session, PRODUCT_ID)
    # 发布失败状态保持原逻辑
    assert stored["status"] == "unpublished"
    assert stored["publishStatus"] == "failed"
    assert stored["publishTaskId"] == task.id
    # 但补全草稿已完整落库（提交 Ozon 之前写回）
    assert stored["entrySource"] == "direct_publish"
    assert stored["hashtags"] == tag_rules.normalize_tags(OBSERVED_TAGS)
    assert stored["tags"] == tag_rules.normalize_tags(OBSERVED_TAGS)
    assert stored["images"] == enr["images"]
    assert stored["detailImages"] == enr["images"][1:]
    assert stored["description"] == REAL_DESCRIPTION
    assert stored["richContent"] and "Привет из rich" in stored["richContent"]
    assert stored["videos"] == enr["videos"]
    assert stored["coverVideoUrl"] == enr["videos"][0]
    assert stored["videoList"] == enr["videos"][1:]
    assert stored["categoryPath"] == enr["categoryPath"]
    tag_attrs = _tag_attrs(stored["attributes"])
    assert len(tag_attrs) == 1
    assert tag_attrs[0]["value"] == OBSERVED_HASHTAG_TEXT
    assert stored_attrs_has_mapped(stored)


def stored_attrs_has_mapped(stored):
    attrs = {attr["id"]: attr for attr in stored["attributes"] if attr.get("id")}
    return attrs.get(22576, {}).get("dictionary_value_id") == 971890856


# ===== 4. 编辑保存 update_product =====


def test_update_product_persists_tags_syncs_23171_and_echoes(api_client, db_session):
    _seed_category(db_session)
    _create_product(db_session)
    # 历史遗留重复/过期 23171
    _create_product(
        db_session,
        id="id_edit_tags",
        sku="2739478100",
        attributes=[
            {"id": 23171, "name": "Хештеги", "value": "#старый"},
            {"id": 23171, "name": "Хештеги", "value": "#старый2"},
            {"id": 9048, "name": "型号名称", "value": "AI-2739478100",
             "values": [{"value": "AI-2739478100"}]},
        ],
    )
    db_session.commit()

    response = api_client.put(
        "/api/products/id_edit_tags",
        json={"hashtags": ["#Новый тег", "Йо йо", "Новый тег"], "tags": ["ignored"]},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["hashtags"] == ["Новый тег", "Йо йо"]
    assert data["tags"] == ["Новый тег", "Йо йо"]
    tag_attrs = _tag_attrs(data["attributes"])
    assert len(tag_attrs) == 1
    expected = "#Новый #тег #Йо #йо"
    assert tag_attrs[0]["value"] == expected
    assert tag_attrs[0]["values"] == [{"value": expected}]

    detail = api_client.get("/api/products/id_edit_tags").json()
    assert detail["hashtags"] == ["Новый тег", "Йо йо"]
    assert detail["tags"] == ["Новый тег", "Йо йо"]
    detail_tags = _tag_attrs(detail["attributes"])
    assert len(detail_tags) == 1
    assert detail_tags[0]["value"] == expected
    assert detail_tags[0]["values"] == [{"value": expected}]

    # 兼容字段 tagList 也可更新并统一镜像
    response = api_client.put(
        "/api/products/id_edit_tags", json={"tagList": ["#edc"]}
    )
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["hashtags"] == ["edc"] == updated["tags"]
    assert _tag_attrs(updated["attributes"])[0]["value"] == "#edc"

    # 清空标签必须移除 23171
    cleared = api_client.put(
        "/api/products/id_edit_tags", json={"hashtags": [], "tags": []}
    )
    assert cleared.status_code == 200, cleared.text
    cleared_data = cleared.json()
    assert cleared_data["hashtags"] == [] == cleared_data["tags"]
    assert _tag_attrs(cleared_data["attributes"]) == []
    stored = catalog_service.find_by_id(db_session, "id_edit_tags")
    assert _tag_attrs(stored["attributes"]) == []


# ===== 5. 重新导入 _merge_existing =====


def test_reimport_refreshes_tags_and_old_value_does_not_win(api_env, db_session):
    _seed_category(db_session)
    _create_product(
        db_session,
        originalUrl="https://www.ozon.ru/product/2739478196/",
    )
    # 模拟用户在编辑页手工改过标签
    catalog_service.update_product(
        db_session, PRODUCT_ID, {"hashtags": ["手工旧标签", "保留我"]}
    )
    db_session.flush()
    before = catalog_service.find_by_id(db_session, PRODUCT_ID)
    assert _tag_attrs(before["attributes"])[0]["value"] == "#手工旧标签 #保留我"

    incoming = {
        "title": "Антистресс игрушка EDC",
        "sku": "2739478196",
        "originalUrl": "https://www.ozon.ru/product/2739478196/",
        "scanVersion": "selection-asset",
        "hashtags": ["#Новый тег", "Шар-трансформер", "Новый тег"],
        "tags": ["Шар-трансформер", "Новый тег"],
    }
    merged = catalog_service._merge_existing(before, incoming)
    assert merged["hashtags"] == ["Новый тег", "Шар-трансформер"]
    assert merged["tags"] == ["Новый тег", "Шар-трансформер"]
    merged_tags = _tag_attrs(merged["attributes"])
    assert len(merged_tags) == 1
    assert merged_tags[0]["value"] == "#Новый #тег #Шар_трансформер"

    # 走完整 collect_product 入库后同样生效，且旧 23171 不覆盖新编辑
    stored, existed = catalog_service.collect_product(db_session, incoming)
    assert existed is True
    assert stored["id"] == PRODUCT_ID
    assert stored["hashtags"] == ["Новый тег", "Шар-трансформер"]
    assert stored["tags"] == ["Новый тег", "Шар-трансформер"]
    stored_tags = _tag_attrs(stored["attributes"])
    assert len(stored_tags) == 1
    assert stored_tags[0]["value"] == "#Новый #тег #Шар_трансформер"

    # 新补全标签为空时不冲掉已有标签
    empty_incoming = {
        **incoming,
        "hashtags": [],
        "tags": [],
    }
    after_empty = catalog_service.collect_product(db_session, empty_incoming)
    stored_after = catalog_service.find_by_id(db_session, PRODUCT_ID)
    assert stored_after["hashtags"] == ["Новый тег", "Шар-трансформер"]
    assert stored_after["tags"] == ["Новый тег", "Шар-трансформер"]
    assert _tag_attrs(stored_after["attributes"])[0]["value"] == "#Новый #тег #Шар_трансформер"
    assert after_empty[0]["hashtags"] == ["Новый тег", "Шар-трансформер"]


def test_reimport_non_selection_fills_empty_tags_without_overwriting_manual(
    api_env, db_session
):
    _seed_category(db_session)
    _create_product(
        db_session,
        originalUrl="https://www.ozon.ru/product/2739478197/",
        sku="2739478197",
    )
    # 现有标签为空 → 普通采集补全可填充并同步 23171
    merged = catalog_service._merge_existing(
        catalog_service.find_by_id(db_session, PRODUCT_ID),
        {"tags": ["#补全标签", "Йо йо"]},
    )
    assert merged["hashtags"] == ["补全标签", "Йо йо"]
    assert _tag_attrs(merged["attributes"])[0]["value"] == "#补全标签 #Йо #йо"
    # 已有非空标签 → 普通采集不覆盖（保持现有 user_fields 语义）
    merged_again = catalog_service._merge_existing(
        merged,
        {"hashtags": ["另一个"], "tags": ["另一个"]},
    )
    assert merged_again["hashtags"] == ["补全标签", "Йо йо"]
    assert _tag_attrs(merged_again["attributes"])[0]["value"] == "#补全标签 #Йо #йо"


# ===== 6. 发布 payload 优先级与回退 =====


def _payload_product(**overrides):
    product = {
        "id": "id_payload_tags",
        "title": "Антистресс игрушка EDC",
        "price": 60.72,
        "oldPrice": 78.94,
        "weight": 100,
        "length": 101,
        "width": 101,
        "height": 101,
        "images": ["https://cdn.example/1.jpg"],
        "attributes": [
            {
                "id": 23171,
                "name": "Хештеги",
                "value": "#старый #тег",
                "values": [{"value": "#старый #тег"}],
            },
            {
                "id": 9048,
                "name": "型号名称",
                "value": "AI-2739478196",
                "values": [{"value": "AI-2739478196"}],
            },
        ],
        "description": "Описание",
        "descriptionCategoryId": 17028973,
        "typeId": 972055032,
        "skus": [],
        "skuAttrs": [],
        "brand": "",
    }
    product.update(overrides)
    return product


def test_build_item_prefers_new_hashtags_over_stale_23171(api_env, db_session):
    _seed_category(db_session)
    product = _payload_product(
        hashtags=["Новый тег", "Шар-трансформер"],
        tags=["Новый тег", "Шар-трансформер"],
    )
    item = payload_assembly.build_ozon_product_item(
        product, schema=payload_assembly.CategorySchema(db_session)
    )
    tag_attrs = _tag_attrs(item["attributes"])
    assert len(tag_attrs) == 1
    assert tag_attrs[0]["id"] == 23171
    assert tag_attrs[0]["values"] == [{"value": "#Новый #тег #Шар_трансформер"}]


def test_build_item_falls_back_to_existing_23171_for_legacy_product(api_env, db_session):
    _seed_category(db_session)
    product = _payload_product()  # 无 hashtags/tags/tagList/labels
    item = payload_assembly.build_ozon_product_item(
        product, schema=payload_assembly.CategorySchema(db_session)
    )
    tag_attrs = _tag_attrs(item["attributes"])
    assert len(tag_attrs) == 1
    assert tag_attrs[0]["values"] == [{"value": "#старый #тег"}]

    # 重复旧 23171 也只会输出一个，不合并出脏值
    duplicate = _payload_product(
        attributes=[
            {"id": 23171, "name": "Хештеги", "value": "#a"},
            {"id": "23171", "name": "Хештеги", "values": [{"value": "#b"}]},
            {"id": 9048, "name": "型号名称", "value": "AI-2739478196"},
        ]
    )
    item2 = payload_assembly.build_ozon_product_item(
        duplicate, schema=payload_assembly.CategorySchema(db_session)
    )
    tag_attrs2 = _tag_attrs(item2["attributes"])
    assert len(tag_attrs2) == 1
    assert tag_attrs2[0]["values"] == [{"value": "#a"}]


def test_persist_product_attributes_replaces_stale_and_dedupes_legacy(api_env, db_session):
    _seed_category(db_session)
    _create_product(
        db_session,
        id="id_persist_tags",
        sku="2739478101",
        hashtags=["新标签", "Шар-трансформер"],
        tags=["新标签", "Шар-трансформер"],
        attributes=[
            {"id": 23171, "name": "Хештеги", "value": "#过期"},
            {"id": 23171, "name": "Хештеги", "value": "#过期2"},
            {"id": 9048, "name": "型号名称", "value": "AI-2739478101",
             "values": [{"value": "AI-2739478101"}]},
        ],
    )
    product = catalog_service.find_by_id(db_session, "id_persist_tags")
    payload_assembly.persist_product_attributes(db_session, product)
    stored = catalog_service.find_by_id(db_session, "id_persist_tags")
    stored_tags = _tag_attrs(stored["attributes"])
    assert len(stored_tags) == 1
    expected = "#新标签 #Шар_трансформер"
    assert stored_tags[0]["value"] == expected
    assert stored_tags[0]["values"] == [{"value": expected}]
    assert stored["hashtags"] == ["新标签", "Шар-трансформер"]
    assert stored["tags"] == ["新标签", "Шар-трансформер"]

    # 旧商品无业务标签：仅保留单个历史 23171 供发布回退
    _create_product(
        db_session,
        id="id_persist_legacy",
        sku="2739478102",
        hashtags=[],
        tags=[],
        attributes=[
            {"id": 23171, "name": "Хештеги", "value": "#legacy"},
            {"id": 23171, "name": "Хештеги", "value": "#legacy2"},
            {"id": 9048, "name": "型号名称", "value": "AI-2739478102"},
        ],
    )
    legacy = catalog_service.find_by_id(db_session, "id_persist_legacy")
    payload_assembly.persist_product_attributes(db_session, legacy)
    stored_legacy = catalog_service.find_by_id(db_session, "id_persist_legacy")
    legacy_tags = _tag_attrs(stored_legacy["attributes"])
    assert len(legacy_tags) == 1
    assert legacy_tags[0]["value"] == "#legacy"


# ===== 7. 历史回填 =====


def _mock_ozon_attributes(monkeypatch, rows, *, calls=None):
    def fake_get_products_attributes(product_ids, client_id=None, api_key=None):
        if calls is not None:
            calls.append({"productIds": list(product_ids)})
        return rows

    monkeypatch.setattr(
        backfill_tags.ozon_client, "get_products_attributes", fake_get_products_attributes
    )
    # 只返回占位凭据，不涉及真实密钥
    monkeypatch.setattr(
        backfill_tags.store_service,
        "get_store_credentials",
        lambda session, store_ref: ("mock-client", "mock-key"),
    )


def _seed_backfill_product(session, **overrides):
    data = {
        "id": "id_bf_target",
        "sku": "2739478196",
        "status": "published",
        "publishStatus": "published",
        "ozonProductId": "7470180845",
        "description": REAL_DESCRIPTION,
        "hashtags": [],
        "tags": [],
        "attributes": [{
            "id": 9048,
            "name": "型号名称",
            "value": "AI-2739478196",
            "values": [{"value": "AI-2739478196"}],
        }],
    }
    data.update(overrides)
    _create_product(session, **data)


def test_backfill_dry_run_apply_and_idempotent(api_env, db_session, monkeypatch):
    _seed_category(db_session)
    _seed_backfill_product(db_session)
    task = PublishTask(
        id="task-bf-existing-1",
        product_id="id_bf_target",
        store_id=None,
        status="failed",
        error="old error",
        progress={"step": "failed"},
    )
    db_session.add(task)
    db_session.flush()

    calls = []
    rows = [{
        "id": 7470180845,
        "attributes": [
            {"id": 85, "values": [{"dictionary_value_id": 126745801}]},
            {"id": 23171, "name": "Хештеги", "values": [{"value": OZON_TAG_STRING}]},
        ],
    }]
    _mock_ozon_attributes(monkeypatch, rows, calls=calls)

    before = catalog_service.find_by_id(db_session, "id_bf_target")
    dry = backfill_tags.backfill_product_tags(
        db_session, "id_bf_target", dry_run=True
    )
    assert dry["status"] == "would_update"
    assert dry["dryRun"] is True
    assert dry["updated"] is False
    assert dry["wouldUpdate"] is True
    assert dry["previousTags"] == []
    assert dry["tags"] == OZON_TAG_ENTRIES
    assert dry["tagCount"] == len(OZON_TAG_ENTRIES)

    after_dry = catalog_service.find_by_id(db_session, "id_bf_target")
    assert after_dry["hashtags"] == before["hashtags"] == []
    assert after_dry["tags"] == before["tags"] == []
    assert _tag_attrs(after_dry["attributes"]) == []

    applied = backfill_tags.backfill_product_tags(
        db_session, "id_bf_target", dry_run=False
    )
    assert applied["status"] == "updated"
    assert applied["updated"] is True
    stored = catalog_service.find_by_id(db_session, "id_bf_target")
    assert stored["hashtags"] == OZON_TAG_ENTRIES
    assert stored["tags"] == OZON_TAG_ENTRIES
    # 解析策略：#Шар_трансформер → "Шар_трансформер"，再格式化保持同一 Ozon 字符串
    assert "Шар_трансформер" in stored["hashtags"]
    tag_attrs = _tag_attrs(stored["attributes"])
    assert len(tag_attrs) == 1
    assert tag_attrs[0]["value"] == OZON_TAG_STRING
    assert tag_attrs[0]["values"] == [{"value": OZON_TAG_STRING}]
    # 不改发布状态、不自动重发、不动 publish_tasks
    assert stored["status"] == "published"
    assert stored["publishStatus"] == "published"
    assert stored["ozonProductId"] == "7470180845"
    task_after = db_session.get(PublishTask, "task-bf-existing-1")
    assert task_after.status == "failed"
    assert task_after.error == "old error"
    assert task_after.progress == {"step": "failed"}

    second = backfill_tags.backfill_product_tags(
        db_session, "id_bf_target", dry_run=False
    )
    assert second["status"] == "unchanged"
    assert second["updated"] is False
    assert second["wouldUpdate"] is False
    stored_again = catalog_service.find_by_id(db_session, "id_bf_target")
    assert stored_again["hashtags"] == stored["hashtags"]
    assert stored_again["tags"] == stored["tags"]
    assert _tag_attrs(stored_again["attributes"]) == tag_attrs
    assert len(calls) == 3


def test_backfill_skips_missing_ozon_id_and_missing_tags(api_env, db_session, monkeypatch):
    _seed_category(db_session)
    _seed_backfill_product(
        db_session,
        id="id_bf_no_ozon",
        sku="2739478201",
        ozonProductId=None,
    )
    calls = []
    _mock_ozon_attributes(monkeypatch, [], calls=calls)

    no_id = backfill_tags.backfill_product_tags(
        db_session, "id_bf_no_ozon", dry_run=True
    )
    assert no_id["status"] == "skipped_no_ozon_id"
    assert calls == []

    _seed_backfill_product(
        db_session,
        id="id_bf_no_tags",
        sku="2739478202",
        ozonProductId="7470180555",
    )
    rows = [{"id": 7470180555, "attributes": [{"id": 85, "values": [{"dictionary_value_id": 126745801}]}]}]
    _mock_ozon_attributes(monkeypatch, rows, calls=calls)
    no_tags = backfill_tags.backfill_product_tags(
        db_session, "id_bf_no_tags", dry_run=False
    )
    assert no_tags["status"] == "skipped_no_ozon_tags"
    assert no_tags["updated"] is False
    stored = catalog_service.find_by_id(db_session, "id_bf_no_tags")
    assert stored["hashtags"] == []
    assert _tag_attrs(stored["attributes"]) == []


def test_backfill_all_only_published_products_with_ozon_id(api_env, db_session, monkeypatch):
    _seed_category(db_session)
    _seed_backfill_product(db_session, id="id_bf_all_yes")
    _seed_backfill_product(
        db_session,
        id="id_bf_all_no_ozon",
        sku="2739478211",
        ozonProductId=None,
    )
    _seed_backfill_product(
        db_session,
        id="id_bf_all_unpublished",
        sku="2739478212",
        status="unpublished",
        publishStatus=None,
        ozonProductId="7470180999",
    )
    _seed_backfill_product(
        db_session,
        id="id_bf_all_ozon_no_tags",
        sku="2739478213",
        ozonProductId="7470180555",
    )
    rows = [
        {
            "id": 7470180845,
            "attributes": [{"id": 23171, "values": [{"value": OZON_TAG_STRING}]}],
        },
        {
            "id": 7470180555,
            "attributes": [{"id": 85, "values": [{"dictionary_value_id": 126745801}]}],
        },
    ]
    calls = []
    _mock_ozon_attributes(monkeypatch, rows, calls=calls)

    results = backfill_tags.backfill_all(db_session, dry_run=True)
    by_id = {item["productId"]: item for item in results}
    assert set(by_id) == {"id_bf_all_yes", "id_bf_all_ozon_no_tags"}
    assert by_id["id_bf_all_yes"]["status"] == "would_update"
    assert by_id["id_bf_all_yes"]["tags"] == OZON_TAG_ENTRIES
    assert by_id["id_bf_all_ozon_no_tags"]["status"] == "skipped_no_ozon_tags"
    assert len(calls) == 2


# ===== 8. 营销/促销标签过滤回归（2026-12-28 上架失败商品）=====


FAILED_PRODUCT_TAGS = [
    "ящерицы",
    "игрушкидлямальчиков",
    "игрушки",
    "3d",
    "3д игрушка",
    "дракон",
    "фигурки",
    "фигурка",
    "антистресс",
    "подарок",
    "подарокнаденьрождения",
    "подарок на новый год",
    "подарокмальчику",
    "подарокребенку",
    "Фингерборды",
    "Йойо игрушка",
    "Шар-трансформер",
    "Фингерспорт",
    "Орбизы",
    "Антистресс прыщи",
    "Фиджет куб",
    "Кнопка Enter антистресс",
    "Мялка антистресс",
    "Антистресс для рук",
]


def test_marketing_hashtags_are_filtered_from_failed_product():
    cleaned = tag_rules.normalize_tags(FAILED_PRODUCT_TAGS)
    assert len(cleaned) == 19
    assert cleaned == [
        "ящерицы",
        "игрушкидлямальчиков",
        "игрушки",
        "3d",
        "3д игрушка",
        "дракон",
        "фигурки",
        "фигурка",
        "антистресс",
        "Фингерборды",
        "Йойо игрушка",
        "Шар-трансформер",
        "Фингерспорт",
        "Орбизы",
        "Антистресс прыщи",
        "Фиджет куб",
        "Кнопка Enter антистресс",
        "Мялка антистресс",
        "Антистресс для рук",
    ]
    assert not any("подар" in tag.lower() for tag in cleaned)
    assert "подарок на новый год" not in cleaned
    assert "новый" not in [tag.lower() for tag in cleaned]
    assert "год" not in [tag.lower() for tag in cleaned]

    formatted = tag_rules.format_ozon_hashtags(FAILED_PRODUCT_TAGS)
    tokens = formatted.split()
    lowered = {token.lower() for token in tokens}
    assert "#ящерицы" in tokens
    assert "#антистресс" in tokens
    assert "#Шар_трансформер" in tokens
    assert "#3d" in tokens and "#игрушка" in tokens
    assert "#подарок" not in lowered
    assert "#подарокнаденьрождения" not in lowered
    assert "#подарокмальчику" not in lowered
    assert "#подарокребенку" not in lowered
    for noise in ("#на", "#для", "#новый", "#год", "#с"):
        assert noise not in lowered
    assert tag_rules.find_marketing_terms(FAILED_PRODUCT_TAGS)
    assert "подарок" in tag_rules.find_marketing_terms(FAILED_PRODUCT_TAGS)


def test_marketing_word_rules_cover_required_roots_and_preserve_normal_tags():
    offending = [
        "подарок", "подарокнаденьрождения", "подарок на новый год",
        "подарокмальчику", "подарокребенку", "ПОДАРОК", "подароки",
        "новый год", "Новогодний", "новогодние", "скидка", "скидки",
        "распродажа", "акция", "акции", "купить", "хит", "лучший",
        "дешево", "дёшево", "бесплатно", "sale", "SALE", "discount",
        "best", "cheap", "promo", "промокод",
    ]
    for raw in offending:
        assert tag_rules.normalize_tags([raw]) == [], raw
        assert tag_rules.format_ozon_hashtags([raw]) == "", raw
        assert tag_rules.is_marketing_tag(raw), raw

    normal = ["ящерицы", "3d", "3д игрушка", "Шар-трансформер",
              "Фиджет куб", "Антистресс для рук", "игрушкидлямальчиков"]
    assert tag_rules.normalize_tags(normal) == normal
    assert tag_rules.format_ozon_hashtags(["#новый", "#год", "игрушки"]) == "#игрушки"
    assert tag_rules.format_ozon_hashtags(["подарок на новый год"]) == ""
    assert tag_rules.format_ozon_hashtags(["Антистресс для рук"]) == "#Антистресс #рук"
    assert "#на" not in tag_rules.format_ozon_hashtags(["для", "на"]).lower()


def test_tag_dedupe_and_truncate_happen_after_marketing_cleaning():
    raw = ["подарок", "новый год", "скидка"] * 3 + [f"t{i}" for i in range(35)]
    cleaned = tag_rules.normalize_tags(raw)
    assert cleaned == [f"t{i}" for i in range(30)]
    formatted = tag_rules.format_ozon_hashtags(raw).split()
    assert len(formatted) == 30
    assert formatted[0] == "#t0" and formatted[-1] == "#t29"
