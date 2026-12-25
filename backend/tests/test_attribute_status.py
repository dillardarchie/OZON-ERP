"""采集箱「属性状态」规则、只读评估、导入持久化与列表/详情 API 测试。

全部使用内存 SQLite + 本地类目/字典 fixture；Ozon 客户端函数被替换为抛错断言，
确保评估与列表接口绝不访问外网。
"""
from __future__ import annotations

import copy
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from erp.modules.catalog import attribute_status as attr_status
from erp.modules.catalog import service as catalog_service
from erp.modules.catalog.attribute_status import (
    AttributeStatusEvaluator,
    AttributeStatusRulesError,
    load_attribute_status_rules,
    validate_attribute_status_rules,
)
from erp.modules.catalog.models import Product
from erp.modules.category import service as category_service
from erp.modules.category.models import AttributeDictionaryValue, CategoryAttribute
from erp.modules.publish import backfill_attributes
from erp.modules.publish import payload as payload_assembly
from erp.modules.selection import service as selection_service
from erp.modules.selection.models import SelectionAsset, SelectionSource
from tests.test_publish_attributes_pipeline import (
    DESC_CAT_ID,
    PRODUCT_ID,
    REAL_DESCRIPTION,
    TYPE_ID,
    _create_product,
    _seed_category,
)


# ============================================================================
# 辅助
# ============================================================================


def _backfilled_product(session, product_id=PRODUCT_ID, **overrides):
    _seed_category(session)
    _create_product(session, id=product_id, **overrides)
    backfill_attributes.backfill_product_attributes(session, product_id, quiet=True)
    session.commit()
    return catalog_service.find_by_id(session, product_id)


def _rules_with(mutator):
    rules = copy.deepcopy(load_attribute_status_rules())
    mutator(rules)
    return rules


def _forbid_network(monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("属性状态评估/列表接口不得访问 Ozon 网络接口")

    monkeypatch.setattr(payload_assembly.ozon_client, "get_attribute_values_full", _boom)
    monkeypatch.setattr(payload_assembly.ozon_client, "get_category_attributes", _boom)
    monkeypatch.setattr(payload_assembly.ozon_client, "get_attribute_values", _boom)
    monkeypatch.setattr(payload_assembly, "_match_large_dictionary_values", _boom)


def _add_category_attribute(session, **overrides):
    data = {
        "description_category_id": DESC_CAT_ID,
        "type_id": TYPE_ID,
        "attribute_id": 55555,
        "name": "Обязательный атрибут",
        "name_zh": "必填测试属性",
        "name_ru": "Обязательный атрибут",
        "attr_type": "String",
        "is_required": True,
        "is_collection": False,
        "is_aspect": False,
        "dictionary_id": 0,
        "max_value_count": 0,
    }
    data.update(overrides)
    session.add(CategoryAttribute(**data))
    session.flush()


# ============================================================================
# 1. 规则文件加载 / 校验 / 配置扩展
# ============================================================================


def test_rules_file_loads_and_validates():
    rules = load_attribute_status_rules()
    validate_attribute_status_rules(rules)

    assert rules["version"] >= 1
    assert rules["statuses"]["complete"]["label"] == "已补全"
    assert rules["statuses"]["supplement"]["label"] == "待补充"
    assert rules["statuses"]["action"]["label"] == "需处理"
    assert rules["evaluation"]["priority"] == ["action", "supplement", "complete"]

    slot_keys = {slot["key"] for slot in rules["standard_slots"]}
    assert {"material", "color", "quantity", "antistress_type"} <= slot_keys
    targets = {
        target["id"]
        for slot in rules["standard_slots"]
        for target in slot["targets"]
    }
    assert {4975, 10097, 10096, 7188, 22576} <= targets
    assert "characteristic_unmapped" in rules["diagnostics"]["gapCodes"]
    assert "dictionary_value_unmatched" in rules["diagnostics"]["gapCodes"]


def test_rules_validation_rejects_invalid_config():
    invalid_cases = []

    case = _rules_with(lambda r: r.update(version=0))
    invalid_cases.append(case)

    case = _rules_with(lambda r: r["statuses"]["action"].update(label=""))
    invalid_cases.append(case)

    case = _rules_with(lambda r: r["blockers"][0].update(type="unknown_type"))
    invalid_cases.append(case)

    case = _rules_with(lambda r: r["blockers"][1].pop("reason"))
    invalid_cases.append(case)

    case = _rules_with(lambda r: r["standard_slots"][0]["targets"][0].update(id=0))
    invalid_cases.append(case)

    case = _rules_with(lambda r: r["standard_slots"][0].update(trigger={"type": "bad"}))
    invalid_cases.append(case)

    case = _rules_with(lambda r: r["standard_slots"][0]["trigger"].update(aliases=[]))
    invalid_cases.append(case)

    case = _rules_with(lambda r: r["evaluation"].update(priority=["action"]))
    invalid_cases.append(case)

    for rules in invalid_cases:
        with pytest.raises(AttributeStatusRulesError):
            validate_attribute_status_rules(rules)


def test_rules_file_hot_reload_from_path(tmp_path):
    rules = copy.deepcopy(load_attribute_status_rules())
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    first = load_attribute_status_rules(path)
    assert [slot["key"] for slot in first["standard_slots"]] == [
        slot["key"] for slot in rules["standard_slots"]
    ]

    updated = copy.deepcopy(rules)
    updated["standard_slots"].append({
        "key": "extra_hot_slot",
        "label": "热更新测试槽位",
        "enabled": True,
        "trigger": {"type": "always"},
        "targets": [{"id": 12345, "label": "热更新属性", "required": True}],
    })
    path.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
    second = load_attribute_status_rules(path)
    assert "extra_hot_slot" in {slot["key"] for slot in second["standard_slots"]}


def test_adding_standard_slot_requires_only_config_entry(api_env, db_session):
    product = _backfilled_product(db_session)
    base = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert base["attributeStatus"] == "complete", base

    # 1) 仅新增一条 always 目标 12345，不改评估器代码即应判定待补充
    rules_always = _rules_with(lambda r: r["standard_slots"].append({
        "key": "custom_12345",
        "label": "自定义属性",
        "enabled": True,
        "trigger": {"type": "always"},
        "targets": [{"id": 12345, "label": "自定义属性", "required": True}],
    }))
    result = attr_status.evaluate_product_attribute_status(
        product, session=db_session, rules=rules_always
    )
    assert result["attributeStatus"] == "supplement"
    assert any("12345" in reason and "未填入" in reason for reason in result["attributeStatusReasons"]), result

    # 2) 仅新增带别名的槽位（Материал 已存在于来源特征）
    rules_alias = _rules_with(lambda r: r["standard_slots"].append({
        "key": "custom_material_alias",
        "label": "材质扩展",
        "enabled": True,
        "trigger": {"type": "characteristic_aliases", "aliases": ["Материал"]},
        "targets": [{"id": 12346, "label": "扩展材质", "required": True}],
    }))
    alias_result = attr_status.evaluate_product_attribute_status(
        product, session=db_session, rules=rules_alias
    )
    assert alias_result["attributeStatus"] == "supplement"
    assert any(
        "12346" in reason and "Материал" in reason
        for reason in alias_result["attributeStatusReasons"]
    ), alias_result

    # 3) 商品已有该属性后，新增标准被满足 → 恢复已补全
    product_with_attr = copy.deepcopy(product)
    product_with_attr["attributes"].append({
        "id": 12346, "name": "扩展材质", "value": "x",
        "values": [{"value": "x"}],
    })
    fulfilled = attr_status.evaluate_product_attribute_status(
        product_with_attr, session=db_session, rules=rules_alias
    )
    assert fulfilled["attributeStatus"] == "complete", fulfilled


def test_optional_10096_can_be_made_required_by_config(api_env, db_session):
    product = _backfilled_product(db_session)
    assert attr_status.evaluate_product_attribute_status(
        product, session=db_session
    )["attributeStatus"] == "complete"

    def require_10096(rules):
        for slot in rules["standard_slots"]:
            if slot["key"] == "color":
                for target in slot["targets"]:
                    if target["id"] == 10096:
                        target["required"] = True
                        target["dictionary"] = True

    result = attr_status.evaluate_product_attribute_status(
        product, session=db_session, rules=_rules_with(require_10096)
    )
    assert result["attributeStatus"] == "supplement"
    assert any("10096" in reason and "未填入" in reason for reason in result["attributeStatusReasons"]), result


# ============================================================================
# 2. 阻断条件（→ action）
# ============================================================================


def test_light_blockers_category_title_images_detail():
    evaluator = AttributeStatusEvaluator(session=None)
    base = {
        "title": "商品标题",
        "images": ["https://cdn.example/1.jpg"],
        "description": "商品描述",
        "descriptionCategoryId": DESC_CAT_ID,
        "typeId": TYPE_ID,
        "categoryMatch": {"matched": True},
    }

    no_category_ids = {**base, "descriptionCategoryId": None, "typeId": None}
    result = evaluator.evaluate(no_category_ids)
    assert result["attributeStatus"] == "action"
    assert result["attributeStatusLabel"] == "需处理"
    assert any("缺少类目 ID" in reason for reason in result["attributeStatusReasons"])

    match_false = {**base, "categoryMatch": {"matched": False, "reason": "no"}}
    result = evaluator.evaluate(match_false)
    assert result["attributeStatus"] == "action"
    assert any("自动类目匹配未通过" in reason for reason in result["attributeStatusReasons"])

    no_title = {**base, "title": ""}
    result = evaluator.evaluate(no_title)
    assert result["attributeStatus"] == "action"
    assert result["attributeStatusReasons"] == ["缺少商品标题"]

    no_images = {**base, "images": []}
    result = evaluator.evaluate(no_images)
    assert result["attributeStatus"] == "action"
    assert result["attributeStatusReasons"] == ["缺少商品图片"]

    no_detail = {
        **base,
        "description": "",
        "richContent": "",
        "tags": [],
        "hashtags": [],
        "characteristics": [],
    }
    result = evaluator.evaluate(no_detail)
    assert result["attributeStatus"] == "action"
    assert any("缺少商品详情" in reason for reason in result["attributeStatusReasons"])


def test_blockers_take_priority_over_supplement_gaps(api_env, db_session):
    _seed_category(db_session)
    _create_product(
        db_session,
        id="id_action_priority",
        title="有标题",
        images=[],
        description=REAL_DESCRIPTION,
    )
    product = catalog_service.find_by_id(db_session, "id_action_priority")
    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "action"
    # 缺图片是阻断；未填入 4975 等补充缺口不应掩盖阻断
    assert result["attributeStatusReasons"] == ["缺少商品图片"]


def test_category_match_missing_but_ids_present_is_not_blocked():
    evaluator = AttributeStatusEvaluator(session=None)
    product = {
        "title": "商品标题",
        "images": ["https://cdn.example/1.jpg"],
        "description": "商品描述",
        "descriptionCategoryId": DESC_CAT_ID,
        "typeId": TYPE_ID,
        "categoryMatch": None,
    }
    result = evaluator.evaluate(product)
    assert result["attributeStatus"] != "action" or not any(
        "类目" in reason for reason in result["attributeStatusReasons"]
    )


def test_required_attributes_missing_triggers_action(api_env, db_session):
    _seed_category(db_session)
    _add_category_attribute(db_session)
    _create_product(db_session)
    db_session.commit()
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)

    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "action"
    assert any(
        "类目必填属性缺失" in reason and "55555" in reason
        for reason in result["attributeStatusReasons"]
    ), result


def test_invalid_required_dictionary_attribute_triggers_action(api_env, db_session):
    _seed_category(db_session)
    _add_category_attribute(
        db_session,
        attribute_id=55556,
        name="Тестовый словарь",
        name_zh="测试字典",
        dictionary_id=1503,
    )
    _create_product(
        db_session,
        attributes=[
            {"id": 9048, "name": "型号名称", "value": "AI-2739478196",
             "values": [{"value": "AI-2739478196"}]},
            {"id": 55556, "name": "测试字典", "value": "Неизвестное значение",
             "values": [{"value": "Неизвестное значение"}]},
        ],
    )
    db_session.commit()
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)

    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "action"
    assert any(
        "类目必填属性缺失" in reason and "55556" in reason
        for reason in result["attributeStatusReasons"]
    ), result


def test_publish_validation_blocker_triggers_action(api_env, db_session):
    _seed_category(db_session)
    _create_product(db_session, price=0)
    db_session.commit()
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)

    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "action"
    assert any(
        "发布校验未通过" in reason and "price" in reason
        for reason in result["attributeStatusReasons"]
    ), result


def test_publish_baseline_auto_injection_avoids_false_action(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    _create_product(db_session)  # 仅存 9048，8229/85/4191/4389/标准属性由发布链路/映射补齐
    db_session.commit()
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)

    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    # RE_: 基础必填 8229/85 等发布链路会自动注入，不应误判需处理；尚未落库的标准属性算待补充
    assert result["attributeStatus"] == "supplement", result
    assert not any("类目必填属性缺失" in reason for reason in result["attributeStatusReasons"])
    assert not any("发布校验未通过" in reason for reason in result["attributeStatusReasons"])


# ============================================================================
# 3. 补充缺口（→ supplement）与映射规则复用
# ============================================================================


def test_unbackfilled_product_supplement_then_backfilled_complete(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    _create_product(db_session)
    db_session.commit()
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)

    before = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert before["attributeStatus"] == "supplement"
    reasons = before["attributeStatusReasons"]
    assert any("材质 4975 未填入" in r and "Материал" in r for r in reasons), reasons
    assert any("颜色名称 10097 未填入" in r and "Цвет" in r for r in reasons), reasons
    assert any("元件数量 7188 未填入" in r and "Цвет" in r for r in reasons), reasons
    assert any("抗压玩具类型 22576 未填入" in r for r in reasons), reasons

    result = backfill_attributes.backfill_product_attributes(db_session, PRODUCT_ID, quiet=True)
    assert result["updated"] is True
    db_session.commit()
    stored = catalog_service.find_by_id(db_session, PRODUCT_ID)
    attrs = {attr["id"]: attr for attr in stored["attributes"]}
    # 复用既有映射规则：10097 拆数量后缀、10096 无匹配不落库、7188/4975/22576/8229/85/4389 正确
    assert attrs[10097]["value"] == "Рисунок в клетку"
    assert attrs[7188]["value"] == "1"
    assert attrs[4975]["dictionary_value_ids"] == [61936]
    assert attrs[22576]["dictionary_value_id"] == 971890856
    assert 10096 not in attrs
    assert attrs[8229]["dictionary_value_id"] == TYPE_ID
    assert attrs[85]["dictionary_value_id"] == 126745801
    assert attrs[4389]["dictionary_value_id"] == 90296

    after = attr_status.evaluate_product_attribute_status(stored, session=db_session)
    assert after["attributeStatus"] == "complete", after
    assert after["attributeStatusLabel"] == "已补全"
    assert after["attributeStatusReasons"] == []


def test_10097_color_name_filled_with_10096_unmatched_is_complete(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    product = _backfilled_product(db_session)
    attrs = {attr["id"]: attr for attr in product["attributes"]}
    assert 10097 in attrs and attrs[10097]["value"] == "Рисунок в клетку"
    assert 10096 not in attrs

    evaluator = AttributeStatusEvaluator(db_session)
    result = evaluator.evaluate(product)
    assert result["attributeStatus"] == "complete"
    assert not any("10096" in reason for reason in result["attributeStatusReasons"])


def test_unmapped_characteristic_and_stored_idless_attributes(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    product = _backfilled_product(db_session)
    base_attrs = copy.deepcopy(product["attributes"])
    base_chars = copy.deepcopy(product["characteristics"])

    # 1) 新增未映射特征 → 诊断 characteristic_unmapped 计为待补充
    catalog_service.update_product(db_session, PRODUCT_ID, {
        "characteristics": base_chars + [{"title": "Объем, мл", "value": "450"}],
    })
    db_session.commit()
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)
    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "supplement"
    assert result["attributeStatusReasons"] == ["特征「Объем, мл」未匹配到类目属性"], result

    # 2) 已存的无 id 属性也算缺口；与特征同名时不重复；skipTitles 里的货号/原产国忽略
    stored_unmapped = base_attrs + [
        {"id": None, "name": "Объем, мл", "value": "450", "values": [{"value": "450"}]},
        {"id": None, "name": "Неизвестный атрибут", "value": "x", "values": [{"value": "x"}]},
        {"id": None, "name": "Артикул", "value": "123456", "values": [{"value": "123456"}]},
        {"id": None, "name": "Страна-изготовитель", "value": "Китай",
         "values": [{"value": "Китай"}]},
    ]
    catalog_service.update_product(db_session, PRODUCT_ID, {"attributes": stored_unmapped})
    db_session.commit()
    product = catalog_service.find_by_id(db_session, PRODUCT_ID)
    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "supplement"
    reasons = result["attributeStatusReasons"]
    assert "特征「Объем, мл」未匹配到类目属性" in reasons
    assert reasons.count("特征「Объем, мл」未匹配到类目属性") == 1
    assert "属性「Неизвестный атрибут: x」未映射到类目属性（id 为空）" in reasons
    assert not any("Артикул" in reason for reason in reasons)
    assert not any("Страна-изготовитель" in reason for reason in reasons)


def test_type_conflict_and_material_truncation_are_not_gaps(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    # REAL_DESCRIPTION 含 Тип: Игрушка-антистресс，与类目 type_id 冲突会记 type_conflict，但不计缺口
    product = _backfilled_product(db_session)
    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "complete", result


def test_dictionary_value_unmatched_for_required_slot_is_supplement(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    product = _backfilled_product(
        db_session,
        description="Описание\n\nХарактеристики товара: Материал: ABS пластик, "
                    "Цвет: черный, 2 шт., Вид антистресс-игрушки: Спиннер.",
    )
    # 4975 在本地字典里只有 Металл，ABS пластик 无法匹配 → 诊断 + 槽位缺失
    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "supplement"
    reasons = result["attributeStatusReasons"]
    assert any("材质 4975 未填入" in reason for reason in reasons), reasons
    assert any(
        "Материал: ABS пластик" in reason and "4975" in reason
        for reason in reasons
    ), reasons


def test_color_quantity_and_antistress_slots_supplement_when_missing(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    _create_product(
        db_session,
        id="id_slot_supp",
        description="",
        characteristics=[
            {"title": "Цвет", "value": "черный, 2 шт."},
            {"title": "Вид антистресс-игрушки", "value": "Спиннер"},
        ],
        attributes=[
            {"id": 9048, "name": "型号名称", "value": "AI-x", "values": [{"value": "AI-x"}]},
            {"id": 10097, "name": "颜色名称", "value": "черный",
             "values": [{"value": "черный"}]},
        ],
    )
    db_session.commit()
    product = catalog_service.find_by_id(db_session, "id_slot_supp")
    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    reasons = result["attributeStatusReasons"]
    assert result["attributeStatus"] == "supplement"
    assert any("元件数量 7188 未填入" in r and "Цвет" in r for r in reasons), reasons
    assert any("抗压玩具类型 22576 未填入" in r for r in reasons), reasons
    # 10097 已有值 → 不应报颜色名称缺失
    assert not any("10097" in r for r in reasons), reasons


def test_missing_local_dictionary_degrades_without_network(api_env, db_session, monkeypatch):
    _seed_category(db_session)
    for row in db_session.query(AttributeDictionaryValue).filter_by(dictionary_id=1503).all():
        db_session.delete(row)
    db_session.flush()
    _create_product(
        db_session,
        id="id_no_dict",
        description="Описание\n\nХарактеристики товара: Материал: Металл.",
    )
    db_session.commit()
    _forbid_network(monkeypatch)
    product = catalog_service.find_by_id(db_session, "id_no_dict")
    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    # 本地缺字典：不误报“字典值未匹配”，但材质槽位仍未填入
    assert result["attributeStatus"] == "supplement"
    reasons = result["attributeStatusReasons"]
    assert any("材质 4975 未填入" in reason for reason in reasons), reasons
    assert not any("未匹配到属性 4975 的合法字典值" in reason for reason in reasons), reasons


def test_missing_category_schema_degrades_safely(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _create_product(
        db_session,
        id="id_missing_schema",
        descriptionCategoryId=999999,
        typeId=888888,
        categoryMatch={"matched": True, "confidence": "high"},
        characteristics=[{"title": "Материал", "value": "Металл"}],
        attributes=[
            {"id": 9048, "name": "型号名称", "value": "AI-x", "values": [{"value": "AI-x"}]},
        ],
    )
    db_session.commit()
    product = catalog_service.find_by_id(db_session, "id_missing_schema")

    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "supplement"
    assert any("材质 4975 未填入" in reason for reason in result["attributeStatusReasons"])
    # 本地缺 schema 时映射诊断不误报为缺口（只保留可判断的标准槽位缺口）
    assert not any("未匹配到属性 4975 的合法字典值" in reason for reason in result["attributeStatusReasons"])

    # 本地缺 schema 时发布校验跳过，不应误报缺必填或发布校验失败
    assert not any("类目必填属性缺失" in reason for reason in result["attributeStatusReasons"])
    assert not any("发布校验未通过" in reason for reason in result["attributeStatusReasons"])


def test_missing_category_schema_with_satisfied_slots_is_complete(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _create_product(
        db_session,
        id="id_missing_schema_ok",
        description="Простое описание без характеристик",
        descriptionCategoryId=999999,
        typeId=888888,
        categoryMatch={"matched": True},
        characteristics=[],
        attributes=[
            {"id": 9048, "name": "型号名称", "value": "AI-x", "values": [{"value": "AI-x"}]},
        ],
    )
    db_session.commit()
    product = catalog_service.find_by_id(db_session, "id_missing_schema_ok")
    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "complete", result


# ============================================================================
# 4. 只读 / 幂等 / 确定性 / schema 缓存
# ============================================================================


def test_evaluation_is_read_only_and_deterministic(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    _create_product(db_session)
    db_session.commit()
    before = catalog_service.find_by_id(db_session, PRODUCT_ID)
    snapshot = copy.deepcopy(before)
    raw_row = db_session.get(Product, PRODUCT_ID)
    db_attrs_before = copy.deepcopy(raw_row.attributes)
    db_extra_before = copy.deepcopy(raw_row.extra)

    evaluator = AttributeStatusEvaluator(db_session)
    first = evaluator.evaluate(before)
    second = evaluator.evaluate(before)
    attached = attr_status.attach_attribute_status(before, evaluator)

    assert first == second
    assert first == {key: attached[key] for key in first}
    assert before == snapshot
    db_session.expire_all()
    row = db_session.get(Product, PRODUCT_ID)
    assert row.attributes == db_attrs_before
    assert row.extra == db_extra_before
    assert before.get("attributeStatus") is None


def test_evaluation_handles_placeholder_attributes_read_only(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    product = _create_product(
        db_session,
        id="id_placeholder",
        characteristics=[
            {"title": "Материал", "value": "Металл"},
            {"title": "Цвет", "value": "черный, 2 шт."},
        ],
        attributes=[
            {"id": None, "name": "Материал", "value": "Металл", "values": [{"value": "Металл"}]},
            {"id": None, "name": "Цвет", "value": "черный, 2 шт.",
             "values": [{"value": "черный, 2 шт."}]},
            {"id": 9048, "name": "型号名称", "value": "AI-x", "values": [{"value": "AI-x"}]},
        ],
    )
    db_session.commit()
    product = catalog_service.find_by_id(db_session, "id_placeholder")
    snapshot = copy.deepcopy(product)

    result = attr_status.evaluate_product_attribute_status(product, session=db_session)
    assert result["attributeStatus"] == "supplement"
    assert product == snapshot
    # 占位脏属性不应作为“已填 4975/10097/7188”来误判已补全
    reasons = result["attributeStatusReasons"]
    assert any("4975" in reason and "未填入" in reason for reason in reasons), reasons
    assert any("10097" in reason and "未填入" in reason for reason in reasons), reasons
    assert any("7188" in reason and "未填入" in reason for reason in reasons), reasons


def test_schema_cache_reused_across_products(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    _create_product(db_session, id="p1", sourceId="s1")
    _create_product(db_session, id="p2", sourceId="s2")
    db_session.commit()

    calls = []
    original = category_service.get_attributes_with_dict

    def counting(session, description_category_id, type_id):
        calls.append((int(description_category_id), int(type_id)))
        return original(session, description_category_id, type_id)

    monkeypatch.setattr(category_service, "get_attributes_with_dict", counting)
    evaluator = AttributeStatusEvaluator(db_session)
    p1 = catalog_service.find_by_id(db_session, "p1")
    p2 = catalog_service.find_by_id(db_session, "p2")
    evaluator.evaluate(p1)
    evaluator.evaluate(p2)

    assert calls == [(DESC_CAT_ID, TYPE_ID)]


# ============================================================================
# 5. 导入阶段（导入采集箱 / 上架至 Ozon）持久化属性
# ============================================================================


def _create_selection_asset(session, *, asset_id="asset-attr-1", sku="5068825422",
                            offer_id="777000111", category="测试源类目-属性状态"):
    asset = SelectionAsset(
        id=asset_id,
        platform="ozon",
        competitor_sku=sku,
        title="Антистресс игрушка EDC",
        category=category,
        product_url=f"https://www.ozon.ru/product/{sku}/",
        image_url="https://cdn.example/cover.jpg",
        selected_source_key="src-1",
        competitor_dimensions={
            "weight_g": 100, "length_mm": 101, "width_mm": 101, "height_mm": 101,
        },
        suggested_price_rub=750,
        cny_to_rub=12.5,
        observed_at=datetime.now(timezone.utc),
    )
    session.add(asset)
    session.add(SelectionSource(
        id=f"{asset_id}-source",
        asset_id=asset_id,
        source_key="src-1",
        offer_id=offer_id,
        title="货源标题",
        price_cny=10,
    ))
    category_service.set_mapping_cached(session, category, "ozon", {
        "matched": True,
        "confidence": "high",
        "description_category_id": DESC_CAT_ID,
        "type_id": TYPE_ID,
        "label": "玩具 / 抗压玩具 / 测试",
    })
    session.flush()
    return asset


def _enriched_payload(category="测试源类目-属性状态"):
    return {
        "status": "success",
        "title": "Антистресс игрушка EDC",
        "categoryPath": category,
        "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
        "description": REAL_DESCRIPTION,
        "characteristics": [
            {"title": "Вид антистресс-игрушки", "value": "Пенспиннинг"},
            {"title": "Материал", "value": "Металл"},
            {"title": "Цвет", "value": "Рисунок в клетку, 1 шт."},
        ],
        "tags": ["#edc"],
    }


def test_selection_import_persists_mapped_attributes_and_is_idempotent(
    api_env, db_session, monkeypatch
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(db_session)
    db_session.commit()
    enriched = {"5068825422": _enriched_payload()}

    converted = selection_service.assets_to_catalog(
        db_session, [asset.id], enrich=False, enriched_by_sku=enriched
    )
    assert converted["converted"] == 1
    product_id = converted["products"][0]["productId"]
    db_session.commit()

    stored = catalog_service.find_by_id(db_session, product_id)
    attrs = {attr["id"]: attr for attr in stored["attributes"]}
    ids = [attr.get("id") for attr in stored["attributes"]]
    assert all(attr_id is not None for attr_id in ids), stored["attributes"]
    assert len(ids) == len(set(ids))
    assert attrs[22576]["dictionary_value_id"] == 971890856
    assert attrs[4975]["dictionary_value_ids"] == [61936]
    assert attrs[10097]["value"] == "Рисунок в клетку"
    assert attrs[7188]["value"] == "1"
    assert attrs[9048]["value"].startswith("AI-5068825422")
    assert attrs[85]["dictionary_value_id"] == 126745801
    assert attrs[8229]["dictionary_value_id"] == TYPE_ID
    assert attrs[4389]["dictionary_value_id"] == 90296
    assert 10096 not in attrs
    assert stored["characteristics"], stored

    detail = catalog_service.get_product_detail(db_session, product_id)
    assert detail["attributeStatus"] == "complete", detail

    # 保留已有有效属性：修改 22576/10097 后重复导入不得覆盖
    modified_attrs = copy.deepcopy(stored["attributes"])
    for attr in modified_attrs:
        if attr.get("id") == 22576:
            attr.clear()
            attr.update({
                "id": 22576, "name": "抗压玩具类型",
                "dictionary_value_id": 971890863,
                "values": [{"dictionary_value_id": 971890863}],
            })
        if attr.get("id") == 10097:
            attr.clear()
            attr.update({
                "id": 10097, "name": "颜色名称", "value": "人工颜色",
                "values": [{"value": "人工颜色"}],
            })
    catalog_service.update_product(db_session, product_id, {"attributes": modified_attrs})
    db_session.commit()
    before_repeat = catalog_service.find_by_id(db_session, product_id)

    second = selection_service.assets_to_catalog(
        db_session, [asset.id], enrich=False, enriched_by_sku=enriched
    )
    assert second["converted"] == 1
    assert second["products"][0]["productId"] == product_id
    db_session.commit()

    after_repeat = catalog_service.find_by_id(db_session, product_id)
    attrs_after = {attr["id"]: attr for attr in after_repeat["attributes"]}
    assert all(attr.get("id") is not None for attr in after_repeat["attributes"])
    assert len(after_repeat["attributes"]) == len({a["id"] for a in after_repeat["attributes"]})
    assert attrs_after[22576]["dictionary_value_id"] == 971890863
    assert attrs_after[10097]["value"] == "人工颜色"
    assert attrs_after[4975]["dictionary_value_ids"] == [61936]
    assert after_repeat["characteristics"] == before_repeat["characteristics"]
    # 重复导入后属性仍是已补全（人工有效值未被覆盖，无 id=None 占位残留）
    detail_after = catalog_service.get_product_detail(db_session, product_id)
    assert detail_after["attributeStatus"] == "complete", detail_after


def test_selection_import_without_characteristics_still_persists_baseline(
    api_env, db_session, monkeypatch
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(
        db_session, asset_id="asset-no-char", sku="5068825423", offer_id="777000112"
    )
    db_session.commit()

    # 补全结果有效（有图/描述/标签）但没有 characteristics：仍应入库并注入发布基线
    enriched_without_characteristics = {
        "5068825423": {
            "status": "success",
            "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
            "description": REAL_DESCRIPTION,
            "tags": ["#edc"],
        }
    }
    converted = selection_service.assets_to_catalog(
        db_session, [asset.id], enrich=False,
        enriched_by_sku=enriched_without_characteristics,
    )
    assert converted["converted"] == 1
    product_id = converted["products"][0]["productId"]
    db_session.commit()
    stored = catalog_service.find_by_id(db_session, product_id)
    attrs = {attr["id"]: attr for attr in stored["attributes"]}
    # 仅发布基线自动注入并落库；缺描述/特征详情 → 需处理，状态与列表派生口径一致
    assert attrs[85]["dictionary_value_id"] == 126745801
    assert attrs[8229]["dictionary_value_id"] == TYPE_ID
    assert attrs[4389]["dictionary_value_id"] == 90296
    assert attrs[9048]["value"].startswith("AI-5068825423")
    assert all(attr.get("id") is not None for attr in stored["attributes"])

    detail = catalog_service.get_product_detail(db_session, product_id)
    # 有效补全（有图/描述/标签）但无 characteristics：仍落库并注入发布基线；
    # 完全无详情的底稿已由导入拦截挡住，不再进入采集箱（见 test_selection_import_guard）。
    assert detail["attributeStatus"] == "complete", detail


def test_assets_publish_import_applies_same_mapping_persistence(
    api_env, db_session, monkeypatch
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(
        db_session, asset_id="asset-publish", sku="5068825424", offer_id="777000113"
    )
    db_session.commit()

    captured = []

    def fake_create_task(session, product_id, store_id, *args, **kwargs):
        captured.append((product_id, store_id, args, kwargs))
        return SimpleNamespace(id=f"task-{len(captured)}"), None

    monkeypatch.setattr(
        "erp.modules.publish.service.create_task", fake_create_task
    )
    result = selection_service.assets_publish(
        db_session,
        [asset.id],
        targets=[{"storeId": "store-1", "assetIds": [asset.id]}],
        mode="single",
    )
    assert result["taskIds"] == ["task-1"]
    assert len(captured) == 1
    product_id = captured[0][0]
    db_session.commit()
    stored = catalog_service.find_by_id(db_session, product_id)
    attrs = {attr["id"]: attr for attr in stored["attributes"]}
    assert attrs[9048]["value"].startswith("AI-5068825424")
    assert attrs[85]["dictionary_value_id"] == 126745801
    assert attrs[8229]["dictionary_value_id"] == TYPE_ID
    assert attrs[4389]["dictionary_value_id"] == 90296
    assert all(attr.get("id") is not None for attr in stored["attributes"])
    # 属性状态评估与导入路径一致（同一 evaluator / 规则）
    detail = catalog_service.get_product_detail(db_session, product_id)
    direct = attr_status.evaluate_product_attribute_status(stored, session=db_session)
    assert detail["attributeStatus"] == direct["attributeStatus"] == "action"
    assert detail["attributeStatusReasons"] == direct["attributeStatusReasons"]


# ============================================================================
# 6. 列表 / 详情 API
# ============================================================================


def _seed_api_products(db_session):
    _seed_category(db_session)
    # 两个已补全
    _create_product(db_session, id="id_complete_1", title="已补全商品一",
                    sourceId="src-c1", group="重点", sku="c1",
                    originalUrl="https://ozon.ru/product/c1")
    _create_product(db_session, id="id_complete_2", title="已补全商品二",
                    sourceId="src-c2", group="普通", sku="c2",
                    originalUrl="https://ozon.ru/product/c2")
    for pid in ("id_complete_1", "id_complete_2"):
        backfill_attributes.backfill_product_attributes(db_session, pid, quiet=True)
    # 一个待补充（已补全基础属性后新增未映射特征）
    _create_product(db_session, id="id_supplement", title="待补充商品",
                    sourceId="src-s1", group="重点", sku="s1",
                    originalUrl="https://ozon.ru/product/s1")
    backfill_attributes.backfill_product_attributes(db_session, "id_supplement", quiet=True)
    supp = catalog_service.find_by_id(db_session, "id_supplement")
    catalog_service.update_product(db_session, "id_supplement", {
        "characteristics": list(supp["characteristics"]) + [
            {"title": "Объем, мл", "value": "450"},
        ],
    })
    # 一个需处理（未匹配类目 + 缺图）
    _create_product(db_session, id="id_action", title="需处理商品",
                    sourceId="src-a1", group="重点", sku="a1",
                    originalUrl="https://ozon.ru/product/a1",
                    descriptionCategoryId=None, typeId=None,
                    categoryMatch={"matched": False, "reason": "无匹配"},
                    images=[])
    catalog_service.update_product(db_session, "id_complete_1", {"status": "unpublished"})
    catalog_service.update_product(db_session, "id_complete_2", {"status": "scheduled"})
    catalog_service.update_product(db_session, "id_supplement", {"status": "unpublished"})
    catalog_service.update_product(db_session, "id_action", {"status": "scheduled"})
    db_session.commit()
    return {
        "complete_1": "id_complete_1",
        "complete_2": "id_complete_2",
        "supplement": "id_supplement",
        "action": "id_action",
    }


def test_products_list_detail_return_status_and_filter(api_env, api_client, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    ids = _seed_api_products(db_session)
    raw_before = {
        pid: copy.deepcopy(db_session.get(Product, pid).attributes)
        for pid in ids.values()
    }

    response = api_client.get("/api/products", params={"page": 1, "pageSize": 50})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 4
    by_id = {item["id"]: item for item in body["list"]}
    for pid in ids.values():
        item = by_id[pid]
        assert item["attributeStatus"] in {"complete", "supplement", "action"}
        assert item["attributeStatusLabel"] == {
            "complete": "已补全", "supplement": "待补充", "action": "需处理",
        }[item["attributeStatus"]]
        assert isinstance(item["attributeStatusReasons"], list)

    assert by_id[ids["complete_1"]]["attributeStatus"] == "complete"
    assert by_id[ids["complete_1"]]["attributeStatusReasons"] == []
    assert by_id[ids["supplement"]]["attributeStatus"] == "supplement"
    assert by_id[ids["supplement"]]["attributeStatusReasons"] == ["特征「Объем, мл」未匹配到类目属性"]
    assert by_id[ids["action"]]["attributeStatus"] == "action"
    assert any("缺少类目 ID" in r for r in by_id[ids["action"]]["attributeStatusReasons"])

    # 详情返回一致字段
    for pid, expected in (
        (ids["complete_1"], "complete"),
        (ids["supplement"], "supplement"),
        (ids["action"], "action"),
    ):
        detail = api_client.get(f"/api/products/{pid}").json()
        assert detail["attributeStatus"] == expected
        assert detail["attributeStatusReasons"] == by_id[pid]["attributeStatusReasons"]

    # 三层筛选 + total
    for code, expected_ids in (
        ("complete", {ids["complete_1"], ids["complete_2"]}),
        ("supplement", {ids["supplement"]}),
        ("action", {ids["action"]}),
    ):
        filtered = api_client.get("/api/products", params={"attributeStatus": code}).json()
        assert filtered["total"] == len(expected_ids)
        assert {item["id"] for item in filtered["list"]} == expected_ids
        assert all(item["attributeStatus"] == code for item in filtered["list"])

    # 分页：已补全 2 条，pageSize=1 分两页且 total 稳定
    page1 = api_client.get(
        "/api/products", params={"attributeStatus": "complete", "page": 1, "pageSize": 1}
    ).json()
    page2 = api_client.get(
        "/api/products", params={"attributeStatus": "complete", "page": 2, "pageSize": 1}
    ).json()
    assert page1["total"] == page2["total"] == 2
    assert len(page1["list"]) == len(page2["list"]) == 1
    assert page1["list"][0]["id"] != page2["list"][0]["id"]

    # 与状态 tab / keyword / group 组合
    combo = api_client.get(
        "/api/products", params={"attributeStatus": "supplement", "status": "unpublished"}
    ).json()
    assert combo["total"] == 1 and combo["list"][0]["id"] == ids["supplement"]
    combo_none = api_client.get(
        "/api/products", params={"attributeStatus": "supplement", "status": "scheduled"}
    ).json()
    assert combo_none["total"] == 0 and combo_none["list"] == []
    combo_keyword = api_client.get(
        "/api/products", params={"attributeStatus": "complete", "keyword": "商品二"}
    ).json()
    assert combo_keyword["total"] == 1 and combo_keyword["list"][0]["id"] == ids["complete_2"]
    combo_group = api_client.get(
        "/api/products", params={"attributeStatus": "action", "group": "重点"}
    ).json()
    assert combo_group["total"] == 1 and combo_group["list"][0]["id"] == ids["action"]
    combo_group_none = api_client.get(
        "/api/products", params={"attributeStatus": "action", "group": "普通"}
    ).json()
    assert combo_group_none["total"] == 0

    # 列表/详情只读：不改数据库属性
    for pid, attrs in raw_before.items():
        db_session.expire_all()
        assert db_session.get(Product, pid).attributes == attrs


def test_derived_status_reflects_attribute_changes_without_cache(api_env, api_client, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    _create_product(db_session, id="id_live", title="动态状态商品")
    db_session.commit()

    before = api_client.get("/api/products/id_live").json()
    assert before["attributeStatus"] == "supplement"

    backfill_attributes.backfill_product_attributes(db_session, "id_live", quiet=True)
    db_session.commit()
    after = api_client.get("/api/products/id_live").json()
    assert after["attributeStatus"] == "complete"
    assert after["attributeStatusReasons"] == []
    filtered = api_client.get("/api/products", params={"attributeStatus": "complete"}).json()
    assert [item["id"] for item in filtered["list"]] == ["id_live"]


def test_list_invalid_status_filter_returns_empty(api_client, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    _create_product(db_session)
    db_session.commit()
    body = api_client.get("/api/products", params={"attributeStatus": "unknown"}).json()
    assert body["total"] == 0 and body["list"] == []
