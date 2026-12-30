"""上架前预检修复回归：单值属性、品牌去重、营销标签、翻译与持久化去重。"""
from __future__ import annotations

import copy
from unittest.mock import patch

from erp.modules.catalog import service as catalog_service
from erp.modules.publish import payload as payload_assembly
from erp.modules.publish import service as publish_service
from erp.shared.ozon_error_translator import translate_error_items, translate_ozon_error
from tests.test_publish_attributes_pipeline import DESC_CAT_ID, TYPE_ID, _create_product, _seed_category


def _base_item(attrs=None, **overrides):
    item = {
        "name": "测试商品",
        "offer_id": "offer-1",
        "description_category_id": 1,
        "type_id": 2,
        "price": "10",
        "images": ["https://cdn.example/a.jpg"],
        "weight": 10,
        "width": 10,
        "height": 10,
        "depth": 10,
        "attributes": attrs if attrs is not None else [],
    }
    item.update(overrides)
    return item


def _product(attrs=None, **overrides):
    product = {
        "id": "id_precheck",
        "title": "测试商品",
        "description": "desc",
        "platform": "ozon",
        "price": 100,
        "oldPrice": 150,
        "weight": 100,
        "length": 100,
        "width": 100,
        "height": 100,
        "images": ["https://cdn.example/a.jpg"],
        "attributes": attrs if attrs is not None else [],
        "skuAttrs": [],
        "skus": [],
        "descriptionCategoryId": 1,
        "typeId": 2,
        "vatRate": "",
        "brand": "无品牌",
    }
    product.update(overrides)
    return product


# ===== 1. 单值属性 / schemaPending / 营销标签校验 =====


def test_validation_rejects_multi_value_on_single_value_attribute_85():
    product = _product()
    item = _base_item([
        {"id": 85, "values": [
            {"dictionary_value_id": 126745801},
            {"dictionary_value_id": 970943731},
        ]},
        {"id": 501, "values": [
            {"dictionary_value_id": 10},
            {"dictionary_value_id": 11},
        ]},
    ])
    category_attrs = [
        {"id": 85, "name": "Бренд", "name_zh": "品牌", "is_collection": 0,
         "dictionary_id": 28732849},
        {"id": 501, "name": "Color", "name_zh": "颜色", "is_collection": 1,
         "dictionary_id": 9001, "max_value_count": 3},
    ]
    with patch.object(payload_assembly.CategorySchema, "bilingual_attributes", return_value=category_attrs):
        result = payload_assembly.validate_ozon_product_items(product, [item])

    assert result["valid"] is False
    assert result["schemaPending"] is False
    single_errors = [e for e in result["errors"] if "单值属性超限" in e and "85" in e]
    assert len(single_errors) == 1
    err = single_errors[0]
    assert "Бренд" in err and "品牌" in err
    assert "126745801" in err and "970943731" in err
    assert "仅允许填写 1 个值" in err
    # 多值属性 501 不触发单值错误
    assert not any("501" in e and "单值属性超限" in e for e in result["errors"])


def test_validation_marks_schema_pending_and_rejects_marketing_hashtags():
    product = _product()
    item = _base_item([
        {"id": 23171, "values": [{"value": "#ящерицы #подарок #на #новый #год"}]},
    ])
    with patch.object(payload_assembly.CategorySchema, "bilingual_attributes", return_value=[]):
        result = payload_assembly.validate_ozon_product_items(product, [item])

    # 保留既有 skipped/valid 契约，但显式标记待补类目数据；营销词仍阻断提交
    assert result["skipped"] is True
    assert result["schemaPending"] is True
    assert result["valid"] is False
    assert any("待补类目数据" in warning for warning in result["warnings"])
    assert any(
        "BR_hashtag_marketing" in error and "подарок" in error and "новый год" in error
        for error in result["errors"]
    )

    # schema 正常时同样检测 23171 营销词
    category_attrs = [{"id": 23171, "name": "Хештеги", "name_zh": "标签", "is_collection": 1}]
    with patch.object(payload_assembly.CategorySchema, "bilingual_attributes", return_value=category_attrs):
        result2 = payload_assembly.validate_ozon_product_items(product, [item])
    assert result2["valid"] is False
    assert any("BR_hashtag_marketing" in error for error in result2["errors"])


def test_build_ozon_attributes_reports_single_value_conflict():
    conflicts = []
    attrs = payload_assembly.build_ozon_attributes(
        [
            {"id": 85, "dictionary_value_id": 126745801},
            {"id": 85, "dictionary_value_id": 970943731},
            {"id": 501, "dictionary_value_id": 10},
            {"id": 501, "dictionary_value_id": 11},
        ],
        single_value_ids={85},
        conflicts=conflicts,
    )
    by_id = {attr["id"]: attr for attr in attrs}
    assert by_id[85]["values"] == [
        {"dictionary_value_id": 126745801},
        {"dictionary_value_id": 970943731},
    ]
    assert len(by_id[501]["values"]) == 2
    assert conflicts == [{
        "attributeId": 85,
        "values": [
            {"dictionary_value_id": 126745801},
            {"dictionary_value_id": 970943731},
        ],
    }]


# ===== 2. 品牌候选合并 / 同义词 / 单值匹配 =====


def test_prepare_characteristics_maps_brand_no_brand_and_reports_conflict():
    product = _product(attrs=[
        {
            "id": 85, "name": "品牌", "value": "Smart Solutions",
            "values": [{"dictionary_value_id": 970943731}],
            "sourceValue": "Smart Solutions", "dictionary_value_id": 970943731,
        },
    ], characteristics=[{"title": "Бренд", "value": "Нет бренда"}])
    diagnostics = []
    payload_assembly.prepare_characteristics_attributes(product, diagnostics=diagnostics)

    brands = [a for a in product["attributes"] if str(a.get("id")) == "85"]
    assert len(brands) == 1
    assert brands[0]["dictionary_value_id"] == 970943731
    assert not any(not a.get("id") for a in product["attributes"])
    assert any(d["code"] == "brand_conflict" and d.get("attributeId") == 85 for d in diagnostics)

    # 无已有品牌时，Бренд/品牌 特征映射为 85；无品牌直接写标准字典值 126745801
    product2 = _product(attrs=[], characteristics=[{"title": "品牌", "value": "无品牌"}])
    diagnostics2 = []
    payload_assembly.prepare_characteristics_attributes(product2, diagnostics=diagnostics2)
    brands2 = [a for a in product2["attributes"] if str(a.get("id")) == "85"]
    assert len(brands2) == 1
    assert brands2[0]["dictionary_value_id"] == 126745801
    assert not any(d["code"] == "brand_conflict" for d in diagnostics2)


def test_attr_name_synonyms_include_russian_and_chinese_brand_titles():
    assert payload_assembly._match_attr_name("Бренд", "Brand", "品牌")
    assert payload_assembly._match_attr_name("Бренд", "Бренд", "品牌")
    assert payload_assembly._match_attr_name("品牌", "Бренд", "品牌")
    assert payload_assembly._match_attr_name("brand", "Бренд", "品牌")
    assert payload_assembly._match_attr_name("производитель", "Бренд", "品牌")


@patch.object(payload_assembly, "_fetch_bilingual_attributes_from_api")
def test_match_attributes_brand_synonym_maps_to_85(fetch_attrs):
    fetch_attrs.return_value = [{
        "id": 85, "name": "Бренд", "name_zh": "品牌",
        "is_collection": 0, "dictionary_id": 28732849,
    }]
    product = _product(attrs=[{"name": "Бренд", "value": "TestBrand"}])
    schema = payload_assembly.CategorySchema(session=None)
    with patch.object(schema, "attribute_values", return_value=[{"id": 4242, "value": "TestBrand"}]):
        payload_assembly.match_attributes_by_name(product, schema)
    assert product["attributes"][0]["id"] == 85
    assert product["attributes"][0]["dictionary_value_id"] == 4242


@patch.object(payload_assembly, "_fetch_bilingual_attributes_from_api")
def test_match_attributes_does_not_append_duplicate_no_id_brand(fetch_attrs):
    fetch_attrs.return_value = [{
        "id": 85, "name": "Бренд", "name_zh": "品牌",
        "is_collection": 0, "dictionary_id": 28732849,
    }]
    product = _product(attrs=[
        {
            "id": 85, "name": "品牌", "value": "Smart Solutions",
            "values": [{"dictionary_value_id": 970943731}],
            "sourceValue": "Smart Solutions", "dictionary_value_id": 970943731,
        },
        {"name": "品牌", "value": "Нет бренда"},
    ])
    schema = payload_assembly.CategorySchema(session=None)
    diagnostics = []
    payload_assembly.match_attributes_by_name(product, schema, diagnostics=diagnostics)

    brands = [a for a in product["attributes"] if str(a.get("id")) == "85"]
    assert len(brands) == 1
    assert brands[0]["dictionary_value_id"] == 970943731
    assert len(product["attributes"]) == 1
    assert any(d["code"] == "brand_conflict" and d.get("attributeId") == 85 for d in diagnostics)


@patch.object(payload_assembly, "_fetch_bilingual_attributes_from_api")
def test_match_attributes_single_value_keeps_first_dictionary_value(fetch_attrs):
    fetch_attrs.return_value = [{
        "id": 501, "name": "Color", "name_zh": "颜色",
        "is_collection": 0, "dictionary_id": 9001,
    }]
    product = _product(attrs=[{"name": "Color", "value": "black, white"}])
    schema = payload_assembly.CategorySchema(session=None)
    with patch.object(schema, "attribute_values", return_value=[
        {"id": 10, "value": "black"},
        {"id": 11, "value": "white"},
    ]):
        payload_assembly.match_attributes_by_name(product, schema)
    attr = product["attributes"][0]
    assert attr["id"] == 501
    assert attr["dictionary_value_id"] == 10
    assert attr["values"] == [{"dictionary_value_id": 10}]
    assert "dictionary_value_ids" not in attr


# ===== 3. 持久化按 id 去重 / 单值收敛 =====


def test_normalize_attributes_storage_dedupes_ids_and_truncates_single_value():
    attrs = payload_assembly.normalize_attributes_for_storage([
        {
            "id": 85, "name": "品牌", "value": "Нет бренда",
            "values": [{"dictionary_value_id": 126745801}],
            "sourceValue": "Нет бренда", "dictionary_value_id": 126745801,
        },
        {
            "id": 85, "name": "品牌", "value": "Smart Solutions",
            "values": [{"dictionary_value_id": 970943731}],
            "sourceValue": "Smart Solutions", "dictionary_value_id": 970943731,
        },
        {
            "id": 85, "name": "品牌", "value": "Нет бренда",
            "values": [{"dictionary_value_id": 126745801}],
            "sourceValue": "Нет бренда", "dictionary_value_id": 126745801,
        },
        {
            "id": 6383, "name": "材料", "value": "Нержавеющая сталь",
            "values": [{"dictionary_value_id": 61969}],
            "sourceValue": "Нержавеющая сталь", "dictionary_value_ids": [61969],
        },
        {
            "id": 6383, "name": "材料", "value": "Нержавеющая сталь",
            "values": [{"dictionary_value_id": 61969}, {"dictionary_value_id": 61970}],
            "sourceValue": "Нержавеющая сталь",
            "dictionary_value_ids": [61969, 61970],
        },
        {"id": 4383, "name": "重量", "value": "175", "values": [{"value": "175"}]},
        {"id": 4383, "name": "重量", "value": "175", "values": [{"value": "175"}]},
        {"id": 9048, "name": "型号", "value": "MOD-1", "values": [{"value": "MOD-1"}]},
    ], single_value_ids={85, 4383})

    ids = [a["id"] for a in attrs]
    assert ids == [85, 6383, 4383, 9048]
    by_id = {a["id"]: a for a in attrs}
    assert by_id[85]["values"] == [{"dictionary_value_id": 126745801}]
    assert by_id[85]["dictionary_value_id"] == 126745801
    assert "dictionary_value_ids" not in by_id[85]
    assert by_id[85]["value"] == "Нет бренда"
    assert by_id[85]["sourceValue"] == "Нет бренда"
    assert by_id[6383]["values"] == [
        {"dictionary_value_id": 61969}, {"dictionary_value_id": 61970}
    ]
    assert by_id[6383]["dictionary_value_ids"] == [61969, 61970]
    assert by_id[4383]["values"] == [{"value": "175"}]

    # 单条 85 自带多值也会写回收敛为 1 个值
    single = payload_assembly.normalize_attributes_for_storage([
        {
            "id": 85, "name": "品牌",
            "values": [{"dictionary_value_id": 970943731}, {"dictionary_value_id": 126745801}],
            "dictionary_value_ids": [970943731, 126745801],
            "value": "Smart Solutions",
        },
    ])
    assert single[0]["values"] == [{"dictionary_value_id": 970943731}]
    assert single[0]["dictionary_value_id"] == 970943731
    assert "dictionary_value_ids" not in single[0]


def test_repeated_publish_prep_dedupes_85_and_does_not_grow(api_env, db_session, monkeypatch):
    _seed_category(db_session)
    monkeypatch.setattr("erp.shared.ozon_enricher.fetch_product_full_detail", lambda sku: {})
    brand_attr = {
        "id": 85, "name": "品牌", "value": "Нет бренда",
        "values": [{"dictionary_value_id": 126745801}],
        "sourceValue": "Нет бренда", "dictionary_value_id": 126745801,
    }
    product_id = "id_precheck_85_keep"
    _create_product(
        db_session,
        id=product_id,
        sku="2739478196",
        brand="无品牌",
        attributes=[copy.deepcopy(brand_attr), copy.deepcopy(brand_attr), copy.deepcopy(brand_attr), {
            "id": 9048, "name": "Название модели", "value": "AI-2739478196",
            "values": [{"value": "AI-2739478196"}],
        }],
    )
    for _ in range(3):
        product = catalog_service.find_by_id(db_session, product_id)
        items, diagnostics = publish_service._prepare_product_for_publish(
            db_session, product, publish_mode="merge", price_offset=0
        )
        assert diagnostics["valid"], diagnostics.get("errors")
        item_attrs = {attr["id"]: attr["values"] for attr in items[0]["attributes"]}
        assert item_attrs[85] == [{"dictionary_value_id": 126745801}]
        stored = catalog_service.find_by_id(db_session, product_id)
        stored_85 = [a for a in stored["attributes"] if str(a.get("id")) == "85"]
        assert len(stored_85) == 1
        assert stored_85[0]["values"] == [{"dictionary_value_id": 126745801}]
        assert stored_85[0]["dictionary_value_id"] == 126745801
        assert "dictionary_value_ids" not in stored_85[0]


# ===== 4. 错误翻译与原始错误保留 =====


def test_translate_single_value_error_uses_dynamic_attribute_context():
    expected = "单值属性超限：属性 Бренд（ID 85）仅允许填写 1 个值，不能填写多个"
    assert translate_ozon_error(
        "ERROR_ATTRIBUTE_IS_NOT_COLLECTION",
        attribute_name="Бренд",
        attribute_id=85,
    ) == expected
    assert translate_ozon_error(
        "В поле можно выбрать только одно значение. Удалите лишние значения",
        attribute_name="Бренд",
        attribute_id=85,
    ) == expected
    assert translate_error_items([{
        "code": "ERROR_ATTRIBUTE_IS_NOT_COLLECTION",
        "attribute_id": 85,
        "attribute_name": "Бренд",
        "description": "В поле можно выбрать только одно значение. Удалите лишние значения",
        "level": "error",
    }]) == [expected]

    fallback = translate_ozon_error("ERROR_ATTRIBUTE_IS_NOT_COLLECTION")
    assert "单值属性超限" in fallback
    assert "产品描述视频" not in fallback
    assert "视频" not in fallback


def test_translate_marketing_hashtag_error():
    msg = translate_ozon_error("BR_hashtag_marketing")
    assert "BR_hashtag_marketing" in msg
    assert "标签" in msg and "营销" in msg
    assert "广告" in msg
    msg2 = translate_ozon_error(
        "Хештег: уберите рекламные выражения или названия маркетинговых акций"
    )
    assert msg2 == msg
    assert translate_error_items([{
        "code": "BR_hashtag_marketing",
        "description": "Хештег: уберите рекламные выражения или названия маркетинговых акций",
        "level": "error",
    }]) == [msg]


def test_other_translation_rules_still_work():
    assert translate_ozon_error("Product is not moderated") == (
        "商品尚未通过 Ozon 审核，审核通过后将自动设置库存"
    )
    assert translate_ozon_error("Price is not sent") == (
        "商品价格尚未同步到 Ozon，待价格生效后将自动设置库存"
    )
    assert translate_ozon_error("Цена должна быть больше нуля.") == "售价必须大于 0"


def test_prepare_publish_blocks_conflicting_85_and_writeback_does_not_grow(api_env, db_session, monkeypatch):
    import pytest

    _seed_category(db_session)
    monkeypatch.setattr("erp.shared.ozon_enricher.fetch_product_full_detail", lambda sku: {})
    no_brand = {
        "id": 85, "name": "品牌", "value": "Нет бренда",
        "values": [{"dictionary_value_id": 126745801}],
        "sourceValue": "Нет бренда", "dictionary_value_id": 126745801,
    }
    smart = {
        "id": 85, "name": "品牌", "value": "Smart Solutions",
        "values": [{"dictionary_value_id": 970943731}],
        "sourceValue": "Smart Solutions", "dictionary_value_id": 970943731,
    }
    product_id = "id_precheck_85_conflict"
    _create_product(
        db_session,
        id=product_id,
        sku="2739478196",
        brand="无品牌",
        attributes=[copy.deepcopy(no_brand), copy.deepcopy(smart), copy.deepcopy(smart), {
            "id": 9048, "name": "Название модели", "value": "AI-2739478196",
            "values": [{"value": "AI-2739478196"}],
        }],
    )
    product = catalog_service.find_by_id(db_session, product_id)
    with pytest.raises(ValueError) as exc_info:
        publish_service._prepare_product_for_publish(
            db_session, product, publish_mode="merge", price_offset=0
        )
    message = str(exc_info.value)
    assert "Payload校验失败" in message
    assert "单值属性超限" in message
    assert "85" in message
    assert "126745801" in message and "970943731" in message

    # 写回已按单值属性收敛为 1 条 85 / 1 个值，重复准备不会继续增长
    stored = catalog_service.find_by_id(db_session, product_id)
    stored_85 = [a for a in stored["attributes"] if str(a.get("id")) == "85"]
    assert len(stored_85) == 1
    assert stored_85[0]["values"] == [{"dictionary_value_id": 126745801}]
    assert stored_85[0]["dictionary_value_id"] == 126745801


def test_translator_prefers_nested_video_duration_and_duplicate_limit_codes():
    video = translate_error_items([{
        "code": "VIDEO_DOWNLOAD_ERROR",
        "message": "Не удалось загрузить видео по ссылке",
        "texts": {"message": "vpl_duration_too_big"},
    }])
    assert len(video) == 1
    assert "超过 30 秒" in video[0]
    assert "直链" not in video[0]

    duplicate = translate_error_items([{
        "code": "crossborder_duplicate_limit",
        "texts": {"message": "Одинаковых товаров уже достаточно, товар недоступен к созданию"},
    }])
    assert "重复商品" in duplicate[0]

    brand = translate_ozon_error("BR_wrong_name")
    assert "认证材料要求" in brand
    assert "无品牌" not in brand
