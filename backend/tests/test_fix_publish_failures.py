"""数据修复脚本 scripts/fix_publish_failures_20261228.py 的离线单测。

全部使用内存 SQLite 测试数据；不连接生产库、不调用 Ozon。
"""
from __future__ import annotations

import copy
import importlib.util
from pathlib import Path

from erp.modules.catalog.models import Product

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "fix_publish_failures_20261228.py"
_spec = importlib.util.spec_from_file_location("fix_publish_failures_20261228", SCRIPT_PATH)
fix_script = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(fix_script)

TAGS_24 = [
    "ящерицы", "игрушкидлямальчиков", "игрушки", "3d", "3д игрушка", "дракон",
    "фигурки", "фигурка", "антистресс", "подарок", "подарокнаденьрождения",
    "подарок на новый год", "подарокмальчику", "подарокребенку", "Фингерборды",
    "Йойо игрушка", "Шар-трансформер", "Фингерспорт", "Орбизы",
    "Антистресс прыщи", "Фиджет куб", "Кнопка Enter антистресс",
    "Мялка антистресс", "Антистресс для рук",
]
OLD_TAG_ATTR_VALUE = (
    "#ящерицы #игрушкидлямальчиков #игрушки #3d #3д #игрушка #дракон #фигурки "
    "#фигурка #антистресс #подарок #подарокнаденьрождения #на #новый #год "
    "#подарокмальчику #подарокребенку #Фингерборды #Йойо #Шар_трансформер "
    "#Фингерспорт #Орбизы #Антистресс #прыщи #Фиджет #куб #Кнопка #Enter "
    "#Мялка #для"
)


def _attrs_for_product_2():
    no_brand = {
        "id": 85, "name": "品牌", "value": "Нет бренда",
        "values": [{"dictionary_value_id": 126745801}],
        "sourceValue": "Нет бренда", "dictionary_value_id": 126745801,
    }
    smart_1 = {
        "id": 85, "name": "品牌", "value": "Smart Solutions",
        "values": [{"dictionary_value_id": 970943731}],
        "sourceValue": "Smart Solutions", "dictionary_value_id": 970943731,
    }
    smart_2 = copy.deepcopy(smart_1)
    length = {"id": 8415, "name": "长度，厘米", "value": "19.5", "values": [{"value": "19.5"}]}
    material = {
        "id": 6383, "name": "材料", "value": "Нержавеющая сталь",
        "values": [{"dictionary_value_id": 61969}], "sourceValue": "Нержавеющая сталь",
        "dictionary_value_ids": [61969],
    }
    weight = {"id": 4383, "name": "商品重量，克", "value": "175", "values": [{"value": "175"}]}
    return [
        no_brand,
        {"id": 23171, "name": "Хештеги", "value": "#старое", "values": [{"value": "#старое"}]},
        length,
        material,
        smart_1,
        weight,
        copy.deepcopy(length),
        copy.deepcopy(material),
        smart_2,
        copy.deepcopy(weight),
    ]


def _chars_for_product_2():
    return [
        {"title": "Тип", "value": "Толкушка для картофеля"},
        {"title": "Материал", "value": "Нержавеющая сталь"},
        {"title": "Бренд", "value": "Smart Solutions"},
        {"title": "Цвет", "value": "Серый"},
    ]


def _extra_for_product_1():
    return {
        "tags": copy.deepcopy(TAGS_24),
        "hashtags": copy.deepcopy(TAGS_24),
        "extra": {
            "tags": copy.deepcopy(TAGS_24),
            "hashtags": copy.deepcopy(TAGS_24),
            "entrySource": "selection_import",
        },
        "entrySource": "selection_import",
        "scanVersion": 2,
    }


def _extra_for_product_2():
    chars = _chars_for_product_2()
    return {
        "tags": ["прессдлякартофеля"],
        "hashtags": ["прессдлякартофеля"],
        "characteristics": copy.deepcopy(chars),
        "extra": {
            "characteristics": copy.deepcopy(chars),
            "domesticFreight": 12.5,
        },
        "entrySource": "selection_import",
    }


def _seed_products(db_session):
    db_session.add_all([
        Product(
            id=fix_script.PRODUCT_HASHTAGS_ID,
            title="蜥蜴玩具",
            platform="ozon",
            status="unpublished",
            brand="无品牌",
            ozon_product_id="7515624550",
            description="desc-1",
            extra=_extra_for_product_1(),
            attributes=[
                {"id": 85, "name": "Бренд", "dictionary_value_id": 126745801,
                 "values": [{"dictionary_value_id": 126745801}]},
                {"id": 23171, "name": "Хештеги", "value": OLD_TAG_ATTR_VALUE,
                 "values": [{"value": OLD_TAG_ATTR_VALUE}]},
                {"id": 9048, "name": "Название модели", "value": "MOD-1",
                 "values": [{"value": "MOD-1"}]},
            ],
        ),
        Product(
            id=fix_script.PRODUCT_ATTRIBUTES_ID,
            title="土豆泥压泥器",
            platform="ozon",
            status="unpublished",
            brand="无品牌",
            ozon_product_id="7515622772",
            description="desc-2",
            extra=_extra_for_product_2(),
            attributes=_attrs_for_product_2(),
        ),
    ])
    db_session.commit()


def test_build_tag_product_fix_cleans_only_target_fields_and_logs_original():
    product = {
        "id": fix_script.PRODUCT_HASHTAGS_ID,
        "attributes": [
            {"id": 85, "name": "Бренд", "dictionary_value_id": 126745801},
            {"id": 23171, "name": "Хештеги", "value": OLD_TAG_ATTR_VALUE},
            {"id": 9048, "name": "Название модели", "value": "MOD-1"},
        ],
        "extra": _extra_for_product_1(),
    }
    before = copy.deepcopy(product)
    plan = fix_script.build_tag_product_fix(product)

    assert product == before  # 纯函数不修改入参
    details = plan["details"]
    assert details["changed"] is True
    assert details["originalHashtags"] == TAGS_24
    assert details["originalTagAttribute"][0]["value"] == OLD_TAG_ATTR_VALUE
    assert len(details["cleanedTags"]) == 19
    assert "подарок на новый год" in details["removedTags"]
    assert "подарок" in details["removedTags"]
    assert plan["extra"]["hashtags"] == details["cleanedTags"]
    assert plan["extra"]["tags"] == details["cleanedTags"]
    assert plan["extra"]["extra"]["hashtags"] == details["cleanedTags"]
    assert plan["extra"]["extra"]["entrySource"] == "selection_import"
    assert plan["extra"]["scanVersion"] == 2
    tag_attrs = [a for a in plan["attributes"] if str(a.get("id")) == "23171"]
    assert len(tag_attrs) == 1
    tokens = tag_attrs[0]["value"].split()
    assert "#подарок" not in tokens
    assert "#на" not in tokens and "#новый" not in tokens and "#год" not in tokens
    assert "#ящерицы" in tokens
    assert tag_attrs[0]["values"] == [{"value": tag_attrs[0]["value"]}]
    assert [a["id"] for a in plan["attributes"] if a["id"] != 23171] == [85, 9048]


def test_build_attribute_product_fix_repairs_brand_duplicates_and_characteristics():
    product = {
        "id": fix_script.PRODUCT_ATTRIBUTES_ID,
        "brand": "无品牌",
        "attributes": _attrs_for_product_2(),
        "extra": _extra_for_product_2(),
    }
    before = copy.deepcopy(product)
    plan = fix_script.build_attribute_product_fix(product)
    assert product == before
    details = plan["details"]
    assert details["changed"] is True
    assert details["originalBrand"] == "无品牌"
    assert details["newBrand"] == "无品牌"

    attrs = plan["attributes"]
    brands = [a for a in attrs if str(a.get("id")) == "85"]
    assert len(brands) == 1
    assert brands[0]["value"] == "Нет бренда"
    assert brands[0]["sourceValue"] == "Нет бренда"
    assert brands[0]["dictionary_value_id"] == 126745801
    assert brands[0]["values"] == [{"dictionary_value_id": 126745801}]

    for aid in (4383, 6383, 8415):
        matched = [a for a in attrs if str(a.get("id")) == str(aid)]
        assert len(matched) == 1, aid
    material = next(a for a in attrs if str(a.get("id")) == "6383")
    assert material["values"] == [{"dictionary_value_id": 61969}]
    assert material["dictionary_value_ids"] == [61969]
    weight = next(a for a in attrs if str(a.get("id")) == "4383")
    assert weight["values"] == [{"value": "175"}]
    assert next(a for a in attrs if str(a.get("id")) == "23171")["value"] == "#старое"

    for layer in (plan["extra"], plan["extra"]["extra"]):
        brand_chars = [c for c in layer["characteristics"] if c["title"] == "Бренд"]
        assert len(brand_chars) == 1
        assert brand_chars[0]["value"] == "Нет бренда"
        # 其它特征不变
        assert {c["title"]: c["value"] for c in layer["characteristics"]}["Цвет"] == "Серый"
    assert plan["extra"]["extra"]["domesticFreight"] == 12.5


def test_run_fix_dry_run_is_read_only_and_apply_is_idempotent(api_env, db_session):
    _seed_products(db_session)
    old_attrs_1 = copy.deepcopy(db_session.get(Product, fix_script.PRODUCT_HASHTAGS_ID).attributes)
    old_extra_1 = copy.deepcopy(db_session.get(Product, fix_script.PRODUCT_HASHTAGS_ID).extra)
    old_attrs_2 = copy.deepcopy(db_session.get(Product, fix_script.PRODUCT_ATTRIBUTES_ID).attributes)
    old_updated = db_session.get(Product, fix_script.PRODUCT_HASHTAGS_ID).updated_at

    preview = fix_script.run_fix(db_session, dry_run=True)

    assert preview["mode"] == "dry-run"
    assert preview["dryRun"] is True
    assert preview["missingProductIds"] == []
    by_id = {item["productId"]: item for item in preview["products"]}
    assert by_id[fix_script.PRODUCT_HASHTAGS_ID]["changed"] is True
    assert by_id[fix_script.PRODUCT_HASHTAGS_ID]["applied"] is False
    assert by_id[fix_script.PRODUCT_ATTRIBUTES_ID]["changed"] is True
    assert by_id[fix_script.PRODUCT_ATTRIBUTES_ID]["applied"] is False
    assert by_id[fix_script.PRODUCT_ATTRIBUTES_ID]["before"]["attributeCounts"]["85"] == 3

    # dry-run 不写库
    db_session.expire_all()
    row1 = db_session.get(Product, fix_script.PRODUCT_HASHTAGS_ID)
    row2 = db_session.get(Product, fix_script.PRODUCT_ATTRIBUTES_ID)
    assert row1.attributes == old_attrs_1
    assert row1.extra == old_extra_1
    assert row2.attributes == old_attrs_2
    assert row1.updated_at == old_updated

    applied = fix_script.run_fix(db_session, dry_run=False)
    assert applied["mode"] == "apply"
    assert all(item["applied"] for item in applied["products"])
    db_session.expire_all()

    row1 = db_session.get(Product, fix_script.PRODUCT_HASHTAGS_ID)
    row2 = db_session.get(Product, fix_script.PRODUCT_ATTRIBUTES_ID)
    assert row1.brand == "无品牌" and row2.brand == "无品牌"
    assert row1.title == "蜥蜴玩具" and row2.title == "土豆泥压泥器"
    assert row1.description == "desc-1" and row2.description == "desc-2"
    assert row1.updated_at == old_updated
    assert len(row1.extra["hashtags"]) == 19
    assert "подарок" not in row1.extra["hashtags"]
    assert row1.extra["tags"] == row1.extra["hashtags"]
    tag_attrs = [a for a in row1.attributes if str(a.get("id")) == "23171"]
    assert len(tag_attrs) == 1 and "#подарок" not in tag_attrs[0]["value"]
    assert len(row2.extra["hashtags"]) == 1  # 商品2的标签未被误改
    assert len([a for a in row2.attributes if str(a.get("id")) == "85"]) == 1
    assert [a for a in row2.attributes if str(a.get("id")) == "85"][0]["dictionary_value_id"] == 126745801
    assert row2.extra["characteristics"][2]["title"] == "Бренд"
    assert row2.extra["characteristics"][2]["value"] == "Нет бренда"
    assert row2.extra["extra"]["characteristics"][2]["value"] == "Нет бренда"

    # 幂等：再次 apply 不产生变化
    again = fix_script.run_fix(db_session, dry_run=False)
    assert all(item["changed"] is False and item["applied"] is False for item in again["products"])
    db_session.expire_all()
    assert len([a for a in db_session.get(Product, fix_script.PRODUCT_ATTRIBUTES_ID).attributes
                if str(a.get("id")) == "85"]) == 1
