"""发布属性链路回归测试：特征解析 → 类目属性映射 → payload → 本地回写 → 历史回填。

全部使用内存 SQLite + 本地类目/字典 fixture，不调用任何真实 Ozon 接口。
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from erp.modules.catalog import service as catalog_service
from erp.modules.catalog.models import Product
from erp.modules.category.models import AttributeDictionaryValue, CategoryAttribute
from erp.modules.publish import backfill_attributes
from erp.modules.publish import payload as payload_assembly
from erp.modules.publish import service as publish_service

DESC_CAT_ID = 17028973
TYPE_ID = 972055032
PRODUCT_ID = "id_58511c38b5"

REAL_DESCRIPTION = (
    "Антистресс игрушка EDC карбоновая трёхсекционная палочка металл, магнит, лёгкий вес, "
    "ручное управление, снятие стресса, высокое качество, креатив, компактность\n\n"
    "Характеристики товара: Тип: Игрушка-антистресс, Вид антистресс-игрушки: Пенспиннинг, "
    "Материал: Металл, Цвет: Рисунок в клетку , 1 шт., Страна-изготовитель: Китай, "
    "Артикул: 2739478196."
)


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
            attr_type="Integer" if attr_id in (7188, 8205) else "String",
            is_required=required,
            is_collection=collection,
            is_aspect=aspect,
            dictionary_id=dict_id,
            max_value_count=max_count,
        ))
    dict_values = [
        (1960, 8229, 92811, "Игрушка-антистресс", "抗压玩具", "Игрушка-антистресс"),
        (1960, 8229, TYPE_ID, "Неокуб", "磁力珠", "Неокуб"),
        (124412635, 22576, 971890856, "Пенспиннинг", "笔纺", "Пенспиннинг"),
        (124412635, 22576, 971890863, "Спиннер", "指尖陀螺", "Спиннер"),
        (1503, 4975, 61936, "Металл", "金属", "Металл"),
        (1494, 10096, 61574, "черный", "黑色", "черный"),
        (1835, 8378, 82353, "Нет", "不", "Нет"),
    ]
    for dict_id, attr_id, value_id, value, value_zh, value_ru in dict_values:
        session.add(AttributeDictionaryValue(
            dictionary_id=dict_id,
            attribute_id=attr_id,
            description_category_id=DESC_CAT_ID,
            type_id=TYPE_ID,
            value_id=value_id,
            value=value,
            value_zh=value_zh,
            value_ru=value_ru,
        ))
    session.flush()


def _create_product(session, **overrides):
    data = {
        "id": PRODUCT_ID,
        "title": "Антистресс игрушка EDC",
        "platform": "ozon",
        "price": 60.72,
        "oldPrice": 78.94,
        "weight": "100",
        "weightValue": 100,
        "length": 101,
        "width": 101,
        "height": 101,
        "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
        "attributes": [{
            "id": 9048,
            "name": "型号名称",
            "value": "AI-2739478196",
            "values": [{"value": "AI-2739478196"}],
        }],
        "characteristics": [],
        "description": REAL_DESCRIPTION,
        "descriptionCategoryId": DESC_CAT_ID,
        "typeId": TYPE_ID,
        "categoryMatch": {
            "matched": True,
            "confidence": "high",
            "description_category_id": DESC_CAT_ID,
            "type_id": TYPE_ID,
        },
        "brand": "",
        "sku": "2739478196",
        "skus": [],
        "skuAttrs": [],
        "vatRate": "",
    }
    data.update(overrides)
    product = catalog_service.create_product(session, data)
    session.flush()
    return product


# ===== 1. 解析 =====


def test_parse_characteristics_from_real_description_keeps_comma_in_color():
    parsed = payload_assembly.parse_characteristics_from_description(REAL_DESCRIPTION)
    by_title = {item["title"]: item["value"] for item in parsed}

    assert by_title["Тип"] == "Игрушка-антистресс"
    assert by_title["Вид антистресс-игрушки"] == "Пенспиннинг"
    assert by_title["Материал"] == "Металл"
    # 颜色值中的逗号与 "1 шт." 都保留在同一个值里
    assert by_title["Цвет"] == "Рисунок в клетку, 1 шт."
    assert by_title["Страна-изготовитель"] == "Китай"
    # 句末句号去掉，但 Артикул 不会被当成 9048
    assert by_title["Артикул"] == "2739478196"
    assert len(parsed) == 6


def test_parse_characteristics_ignores_unrelated_description():
    assert payload_assembly.parse_characteristics_from_description("普通商品描述，无特征段") == []


def test_fixture_69_comma_unit_keys_parse_as_single_characteristics():
    description = (
        "Характеристики товара: Тип: Сувенир, Количество в упаковке, шт: 1, "
        "Ширина, см: 8, Длина, см: 15, Высота, см: 6, Артикул: 1828051033."
    )
    parsed = payload_assembly.parse_characteristics_from_description(description)
    by_title = {item['title']: item['value'] for item in parsed}
    assert by_title == {
        'Тип': 'Сувенир',
        'Количество в упаковке, шт': '1',
        'Ширина, см': '8',
        'Длина, см': '15',
        'Высота, см': '6',
        'Артикул': '1828051033',
    }
    assert payload_assembly._match_attr_name('см', 'Ширина, см', '宽度') is False
    assert payload_assembly._match_attr_name('шт', 'Количество в упаковке, шт', '包装数量') is False


def test_extract_characteristics_merges_structured_and_description():
    product = {
        "characteristics": [{"title": "Материал", "value": "Пластик"}],
        "description": REAL_DESCRIPTION,
    }
    extracted = payload_assembly.extract_characteristics(product)
    by_title = {item["title"]: item["value"] for item in extracted}
    # 结构化值优先，简介补齐其余字段
    assert by_title["Материал"] == "Пластик"
    assert by_title["Вид антистресс-игрушки"] == "Пенспиннинг"
    assert by_title["Цвет"] == "Рисунок в клетку, 1 шт."


def test_split_color_value_extracts_clean_name_and_quantity():
    color, quantity = payload_assembly.split_characteristic_color_value(
        "Рисунок в клетку , 1 шт."
    )
    assert color == "Рисунок в клетку"
    assert quantity == 1
    # 无数量后缀时保持颜色名、quantity 为 None
    assert payload_assembly.split_characteristic_color_value("черный") == ("черный", None)


# ===== 2. 映射 =====


def test_backfill_maps_characteristics_and_records_diagnostics(api_env, db_session):
    _seed_category(db_session)
    _create_product(db_session)

    result = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID, dry_run=True)
    attrs = {attr["id"]: attr for attr in result["attributes"]}

    assert attrs[22576]["dictionary_value_id"] == 971890856
    assert attrs[22576]["values"] == [{"dictionary_value_id": 971890856}]
    assert attrs[4975]["dictionary_value_ids"] == [61936]
    assert attrs[4975]["values"] == [{"dictionary_value_id": 61936}]
    assert attrs[10097]["value"] == "Рисунок в клетку"
    assert attrs[10097]["values"] == [{"value": "Рисунок в клетку"}]
    assert attrs[7188]["value"] == "1"
    assert attrs[7188]["values"] == [{"value": "1"}]
    # 10096 字典 1494 无匹配颜色：不能发送非法值
    assert 10096 not in attrs
    # 8229 类型冲突：保持类目必填 type_id，不被源特征 92811 覆盖
    assert attrs[8229]["dictionary_value_id"] == TYPE_ID
    assert attrs[85]["dictionary_value_id"] == 126745801
    assert attrs[4389]["dictionary_value_id"] == 90296
    assert attrs[4191]["value"] == REAL_DESCRIPTION
    assert attrs[9048]["value"] == "AI-2739478196"

    diagnostic_codes = {(d["code"], d.get("attributeId")) for d in result["diagnostics"]}
    assert ("type_conflict", 8229) in diagnostic_codes
    assert ("dictionary_value_unmatched", 10096) in diagnostic_codes
    # 诊断里不应出现已匹配成功的 22576/4975
    assert ("dictionary_value_unmatched", 22576) not in diagnostic_codes
    assert ("dictionary_value_unmatched", 4975) not in diagnostic_codes

    assert {c["title"]: c["value"] for c in result["characteristics"]}["Цвет"] == (
        "Рисунок в клетку, 1 шт."
    )


def test_valid_color_fills_10096_and_quantity_7188(api_env, db_session):
    _seed_category(db_session)
    _create_product(
        db_session,
        description="Описание\n\nХарактеристики товара: Цвет: черный, 2 шт.",
    )

    result = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID, dry_run=True)
    attrs = {attr["id"]: attr for attr in result["attributes"]}

    assert (
        attrs[10096].get("dictionary_value_id") == 61574
        or attrs[10096].get("dictionary_value_ids") == [61574]
    )
    assert attrs[10096]["values"] == [{"dictionary_value_id": 61574}]
    assert attrs[10097]["value"] == "черный"
    assert attrs[10097]["values"] == [{"value": "черный"}]
    assert attrs[7188]["value"] == "2"
    assert attrs[7188]["values"] == [{"value": "2"}]


def test_existing_valid_attributes_are_preserved(api_env, db_session):
    _seed_category(db_session)
    _create_product(
        db_session,
        attributes=[
            {"id": 9048, "name": "型号名称", "value": "AI-2739478196",
             "values": [{"value": "AI-2739478196"}]},
            {"id": 22576, "name": "抗压玩具类型", "dictionary_value_id": 971890863,
             "values": [{"dictionary_value_id": 971890863}]},
            {"id": 10097, "name": "颜色名称", "value": "人工颜色",
             "values": [{"value": "人工颜色"}]},
        ],
    )

    result = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID, dry_run=True)
    attrs = {attr["id"]: attr for attr in result["attributes"]}

    assert attrs[22576]["dictionary_value_id"] == 971890863
    assert attrs[22576]["values"] == [{"dictionary_value_id": 971890863}]
    assert attrs[10097]["value"] == "人工颜色"
    assert attrs[10097]["values"] == [{"value": "人工颜色"}]
    # 未提供的 4975 仍从来源补齐
    assert attrs[4975]["dictionary_value_ids"] == [61936]
    assert attrs[4975]["values"] == [{"dictionary_value_id": 61936}]


# ===== 3. payload 与本地回写 =====


def test_prepare_publish_includes_mapped_attributes_and_persists(api_env, db_session, monkeypatch):
    _seed_category(db_session)
    _create_product(db_session)
    # 标签为空会按统一补全条件触发买家详情补全；本用例专注属性映射，补全返回空即可（不访问外网）
    monkeypatch.setattr("erp.shared.ozon_enricher.fetch_product_full_detail", lambda sku: {})
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)

    items, diagnostics = publish_service._prepare_product_for_publish(
        db_session, product, publish_mode="merge", price_offset=0
    )

    item_attrs = {attr["id"]: attr["values"] for attr in items[0]["attributes"]}
    assert item_attrs[22576] == [{"dictionary_value_id": 971890856}]
    assert item_attrs[4975] == [{"dictionary_value_id": 61936}]
    assert item_attrs[10097] == [{"value": "Рисунок в клетку"}]
    assert item_attrs[7188] == [{"value": "1"}]
    assert 10096 not in item_attrs
    assert item_attrs[8229] == [{"dictionary_value_id": TYPE_ID}]
    assert item_attrs[85] == [{"dictionary_value_id": 126745801}]
    assert item_attrs[4389] == [{"dictionary_value_id": 90296}]
    assert 4191 in item_attrs
    assert 9048 in item_attrs
    assert diagnostics["valid"], diagnostics.get("errors")
    assert any(d["code"] == "type_conflict" for d in diagnostics.get("attributeDiagnostics", []))
    assert any(d["code"] == "dictionary_value_unmatched" and d.get("attributeId") == 10096
               for d in diagnostics.get("attributeDiagnostics", []))

    # 本地回写：attributes 含最终归一化属性，extra.characteristics 非空，无临时字段
    stored = catalog_service.find_by_id(db_session, PRODUCT_ID)
    stored_attrs = {attr["id"]: attr for attr in stored["attributes"]}
    assert stored_attrs[22576]["dictionary_value_id"] == 971890856
    assert stored_attrs[22576]["values"] == [{"dictionary_value_id": 971890856}]
    assert stored_attrs[4975]["dictionary_value_ids"] == [61936]
    assert stored_attrs[4975]["values"] == [{"dictionary_value_id": 61936}]
    assert stored_attrs[10097]["value"] == "Рисунок в клетку"
    assert stored_attrs[10097]["values"] == [{"value": "Рисунок в клетку"}]
    assert stored_attrs[7188]["value"] == "1"
    assert stored_attrs[7188]["values"] == [{"value": "1"}]
    assert 10096 not in stored_attrs
    assert stored_attrs[8229]["dictionary_value_id"] == TYPE_ID
    assert stored_attrs[8229]["values"] == [{"dictionary_value_id": TYPE_ID}]
    assert stored_attrs[4389]["values"] == [{"dictionary_value_id": 90296}]
    assert stored_attrs[4191]["values"] == [{"value": REAL_DESCRIPTION}]
    assert stored_attrs[9048]["values"] == [{"value": "AI-2739478196"}]
    assert all(not key.startswith("_") for attr in stored["attributes"] for key in attr)
    assert len(stored["characteristics"]) == 6
    raw_row = db_session.get(Product, PRODUCT_ID)
    assert len(raw_row.extra["characteristics"]) == 6


def test_build_ozon_product_items_maps_characteristics_when_called_directly(api_env, db_session):
    _seed_category(db_session)
    product = {
        "id": PRODUCT_ID,
        "title": "Антистресс игрушка EDC",
        "price": 60.72,
        "oldPrice": 78.94,
        "weight": 100,
        "length": 101,
        "width": 101,
        "height": 101,
        "images": ["https://cdn.example/1.jpg"],
        "attributes": [{"id": 9048, "name": "型号名称", "value": "AI-2739478196"}],
        "characteristics": [
            {"title": "Вид антистресс-игрушки", "value": "Пенспиннинг"},
            {"title": "Материал", "value": "Металл"},
            {"title": "Цвет", "value": "Рисунок в клетку , 1 шт."},
        ],
        "descriptionCategoryId": DESC_CAT_ID,
        "typeId": TYPE_ID,
        "skus": [],
        "skuAttrs": [],
        "brand": "",
    }
    schema = payload_assembly.CategorySchema(db_session)
    items = payload_assembly.build_ozon_product_items(
        product, publish_mode="merge", schema=schema
    )
    attrs = {attr["id"]: attr["values"] for attr in items[0]["attributes"]}
    assert attrs[22576] == [{"dictionary_value_id": 971890856}]
    assert attrs[4975] == [{"dictionary_value_id": 61936}]
    assert attrs[10097] == [{"value": "Рисунок в клетку"}]
    assert attrs[7188] == [{"value": "1"}]
    assert 10096 not in attrs

    diagnostics = payload_assembly.validate_ozon_product_items(product, items, schema=schema)
    assert diagnostics["valid"], diagnostics.get("errors")


def test_enricher_characteristics_are_persisted_and_mapped(api_env, db_session, monkeypatch):
    _seed_category(db_session)
    _create_product(db_session, description="", images=["https://cdn.example/1.jpg"])
    enr = {
        "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
        "description": "Описание из补全",
        "title": "Антистресс игрушка EDC",
        "characteristics": [
            {"title": "Вид антистресс-игрушки", "value": "Пенспиннинг"},
            {"title": "Материал", "value": "Металл"},
            {"title": "Цвет", "value": "Рисунок в клетку , 1 шт."},
        ],
    }
    monkeypatch.setattr(
        "erp.shared.ozon_enricher.fetch_product_full_detail", lambda sku: enr
    )
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)

    items, diagnostics = publish_service._prepare_product_for_publish(
        db_session, product, publish_mode="merge", price_offset=0
    )

    raw_row = db_session.get(Product, PRODUCT_ID)
    # enricher 抓到的 characteristics 已持久化到 products.extra.characteristics
    assert {c["title"] for c in raw_row.extra["characteristics"]} == {
        "Вид антистресс-игрушки", "Материал", "Цвет"
    }
    attrs = {attr["id"]: attr["values"] for attr in items[0]["attributes"]}
    assert attrs[22576] == [{"dictionary_value_id": 971890856}]
    assert attrs[4975] == [{"dictionary_value_id": 61936}]
    assert attrs[10097] == [{"value": "Рисунок в клетку"}]
    assert attrs[7188] == [{"value": "1"}]
    assert diagnostics["valid"], diagnostics.get("errors")


def test_online_dictionary_fallback_is_used_when_local_missing(api_env, db_session, monkeypatch):
    """本地 4975 字典为空时，复用现有在线字典兜底路径（测试 mock，不访问真实 Ozon）。"""
    _seed_category(db_session)
    # 删除本地 1503 材料字典值，模拟同步缺失
    for row in db_session.query(AttributeDictionaryValue).filter_by(dictionary_id=1503).all():
        db_session.delete(row)
    db_session.flush()
    _create_product(db_session)

    calls = []

    def fake_get_attribute_values_full(description_category_id, type_id, attribute_id, language="RU", **kwargs):
        calls.append(attribute_id)
        if attribute_id == 4975:
            return {"result": [
                {"id": 61936, "value": "Металл", "value_zh": "金属", "value_ru": "Металл"}
            ]}
        return {"result": []}

    monkeypatch.setattr(
        payload_assembly.ozon_client, "get_attribute_values_full", fake_get_attribute_values_full
    )
    schema = payload_assembly.CategorySchema(db_session)
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)
    diagnostics = []
    prepared = payload_assembly.prepare_characteristics_attributes(product, schema, diagnostics)
    payload_assembly.match_attributes_by_name(product, schema)
    payload_assembly.finalize_characteristic_attributes(product, prepared["added"], diagnostics)

    attrs = {attr["id"]: attr for attr in product["attributes"]}
    assert 4975 in calls
    assert attrs[4975]["dictionary_value_ids"] == [61936]


# ===== 4. 历史回填幂等 =====


def test_backfill_is_idempotent_and_writes_local_only(api_env, db_session):
    _seed_category(db_session)
    _create_product(db_session)

    first = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID)
    assert first["updated"] is True
    assert first["dryRun"] is False

    stored_after_first = catalog_service.find_by_id(db_session, PRODUCT_ID)
    first_attrs = {attr["id"]: attr for attr in stored_after_first["attributes"]}
    assert first_attrs[22576]["dictionary_value_id"] == 971890856
    assert 10096 not in first_attrs

    second = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID)
    assert second["updated"] is False
    assert second["attributes"] == first["attributes"]
    assert second["characteristics"] == first["characteristics"]

    stored_after_second = catalog_service.find_by_id(db_session, PRODUCT_ID)
    assert stored_after_second["attributes"] == stored_after_first["attributes"]
    assert stored_after_second["characteristics"] == stored_after_first["characteristics"]
    # 不修改发布状态
    assert stored_after_second["status"] == stored_after_first["status"]


def test_backfill_dry_run_does_not_update_db(api_env, db_session):
    _seed_category(db_session)
    _create_product(db_session)
    before = catalog_service.find_by_id(db_session, PRODUCT_ID)

    result = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID, dry_run=True)

    assert result["dryRun"] is True
    assert result["updated"] is False
    after = catalog_service.find_by_id(db_session, PRODUCT_ID)
    assert after["attributes"] == before["attributes"]
    assert after.get("characteristics") == before.get("characteristics")


# ===== 5. values 数组补齐与旧数据修复 =====


def test_normalize_attributes_for_storage_adds_values_without_repacking():
    attrs = payload_assembly.normalize_attributes_for_storage([
        {"id": 10097, "name": "颜色名称", "value": "Рисунок в клетку"},
        {"id": 7188, "name": "Количество элементов, шт", "value": 1},
        {"id": 10096, "name": "Цвет товара", "dictionary_value_id": 61574},
        {"id": 4975, "name": "Материал", "dictionary_value_ids": [61936, 61937]},
        {
            "id": 22576, "name": "抗压玩具类型", "dictionary_value_id": 971890856,
            "values": [{"dictionary_value_id": 971890856}],
        },
        {
            "id": 4976, "name": "多值文本", "value": "a, b",
            "values": [{"value": "a"}, {"value": "b"}],
        },
        {"id": 9999, "name": "无值属性"},
        {"id": 85, "name": "品牌", "dictionary_value_id": 126745801, "_prefilled": True},
    ])
    by_id = {attr["id"]: attr for attr in attrs}

    assert by_id[10097]["values"] == [{"value": "Рисунок в клетку"}]
    assert by_id[7188]["values"] == [{"value": "1"}]
    assert by_id[10096]["values"] == [{"dictionary_value_id": 61574}]
    assert by_id[4975]["values"] == [
        {"dictionary_value_id": 61936}, {"dictionary_value_id": 61937}
    ]
    assert by_id[22576]["values"] == [{"dictionary_value_id": 971890856}]
    assert by_id[4976]["values"] == [{"value": "a"}, {"value": "b"}]
    assert "values" not in by_id[9999]
    assert by_id[85]["values"] == [{"dictionary_value_id": 126745801}]
    assert "_prefilled" not in by_id[85]


def test_backfill_repairs_legacy_color_name_and_values_idempotently(api_env, db_session):
    _seed_category(db_session)
    legacy_attributes = [
        {"id": 10097, "name": "颜色名称", "value": "Рисунок в клетку, 1 шт."},
        {"id": 7188, "name": "Количество элементов, шт", "value": "1"},
        {"id": 22576, "name": "抗压玩具类型", "dictionary_value_id": 971890856},
        {"id": 4975, "name": "材料", "dictionary_value_ids": [61936]},
        {"id": 8229, "name": "类型", "dictionary_value_id": TYPE_ID},
        {"id": 85, "name": "品牌", "dictionary_value_id": 126745801},
        {"id": 4389, "name": "原产国", "dictionary_value_id": 90296},
        {"id": 9048, "name": "型号名称", "value": "AI-2739478196"},
        {"id": 4191, "name": "简介", "value": REAL_DESCRIPTION},
    ]
    _create_product(db_session, attributes=legacy_attributes)

    first = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID)
    assert first["updated"] is True
    attrs = {attr["id"]: attr for attr in first["attributes"]}

    assert attrs[10097]["value"] == "Рисунок в клетку"
    assert attrs[10097]["values"] == [{"value": "Рисунок в клетку"}]
    assert attrs[7188]["value"] == "1"
    assert attrs[7188]["values"] == [{"value": "1"}]
    assert attrs[22576]["dictionary_value_id"] == 971890856
    assert attrs[22576]["values"] == [{"dictionary_value_id": 971890856}]
    assert attrs[4975]["dictionary_value_ids"] == [61936]
    assert attrs[4975]["values"] == [{"dictionary_value_id": 61936}]
    assert attrs[8229]["dictionary_value_id"] == TYPE_ID
    assert attrs[8229]["values"] == [{"dictionary_value_id": TYPE_ID}]
    assert attrs[85]["dictionary_value_id"] == 126745801
    assert attrs[4389]["dictionary_value_id"] == 90296
    assert attrs[9048]["value"] == "AI-2739478196"
    assert attrs[9048]["values"] == [{"value": "AI-2739478196"}]
    assert attrs[4191]["value"] == REAL_DESCRIPTION
    assert 10096 not in attrs

    stored = catalog_service.find_by_id(db_session, PRODUCT_ID)
    stored_attrs = {attr["id"]: attr for attr in stored["attributes"]}
    assert stored_attrs[10097]["value"] == "Рисунок в клетку"
    assert stored_attrs[10097]["values"] == [{"value": "Рисунок в клетку"}]
    assert stored_attrs[7188]["values"] == [{"value": "1"}]
    assert stored_attrs[22576]["values"] == [{"dictionary_value_id": 971890856}]
    assert 10096 not in stored_attrs

    second = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID)
    assert second["updated"] is False
    assert second["attributes"] == first["attributes"]

    dry = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID, dry_run=True)
    assert dry["updated"] is False
    assert dry["attributes"] == first["attributes"]


def test_legacy_10097_repair_moves_quantity_to_7188_when_missing():
    product = {
        "attributes": [
            {"id": 10097, "name": "颜色名称", "value": "Рисунок в клетку , 1 шт."},
        ]
    }
    payload_assembly.repair_legacy_color_name_attributes(product)
    attrs = {attr["id"]: attr for attr in product["attributes"]}
    assert attrs[10097]["value"] == "Рисунок в клетку"
    assert attrs[10097]["values"] == [{"value": "Рисунок в клетку"}]
    assert attrs[7188]["value"] == "1"

    # 幂等：再次执行不改变内容
    snapshot = [dict(attr) for attr in product["attributes"]]
    payload_assembly.repair_legacy_color_name_attributes(product)
    assert product["attributes"] == snapshot
