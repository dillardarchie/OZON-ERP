"""采集箱 AI 丰富信息（确定性补全 + 复核 AI 草稿 + 审核应用）测试。

全部使用内存 SQLite + 本地类目/字典 fixture；AI 调用全部 monkeypatch，绝不调用真实付费 AI。
"""
from __future__ import annotations

import json

import pytest

from erp.modules.catalog import enrichment_jobs, enrichment_service
from erp.modules.catalog import service as catalog_service
from erp.modules.catalog.models import Product
from erp.modules.category.models import AttributeDictionaryValue, CategoryAttribute
from erp.modules.online_products.models import OnlineProduct

DESC_CAT_ID = 17028973
TYPE_ID = 972055032
LONG_DESC = (
    "Мягкая антистресс игрушка из металла с черным покрытием. Подходит для снятия стресса "
    "и развития мелкой моторики. Компактный размер удобно носить с собой каждый день."
)


def _seed_category(session, *, brand_values: bool = False):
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
    dict_values = [
        (28732849, 85, 126745801, "NoName", "无品牌", "NoName"),
        (28732849, 85, 126745802, "OtherBrand", "其他品牌", "OtherBrand"),
        (1960, 8229, 92811, "Игрушка-антистресс", "抗压玩具", "Игрушка-антистресс"),
        (124412635, 22576, 971890856, "Пенспиннинг", "笔纺", "Пенспиннинг"),
        (1503, 4975, 61936, "Металл", "金属", "Металл"),
        (1494, 10096, 61574, "черный", "黑色", "черный"),
        (1935, 4389, 90296, "Китай", "中国", "Китай"),
    ]
    if brand_values:
        # 默认已包含两个品牌值，便于单值校验用例
        pass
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


def _find_suggestion(result, key):
    return next((s for s in result["suggestions"] if s["key"] == key), None)


@pytest.fixture(autouse=True)
def _clean_jobs():
    enrichment_jobs.reset_registry_for_tests()
    yield
    enrichment_jobs.reset_registry_for_tests()


# ============================================================================
# 1. 确定性补全 / 字典校验 / 营销词 / 不覆盖已有值
# ============================================================================


def test_deterministic_fill_validates_dictionary_and_cleans_marketing_hashtags(db_session):
    _seed_category(db_session)
    product = _create_product(
        db_session,
        "p_det",
        characteristics=[{"title": "Материал", "value": "Металл"}, {"title": "Страна-изготовитель", "value": "Китай"}],
        hashtags=["игрушка", "подарок", "новый год", "скидка"],
        attributes=[{"id": 9048, "value": "MODEL-KEEP", "values": [{"value": "MODEL-KEEP"}]}],
    )
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": False}
    )

    material = _find_suggestion(result, "attribute:4975")
    assert material is not None
    assert material["source"] == "dictionary"
    assert material["safe"] is True
    assert material["value"] == [{"dictionary_value_id": 61936, "value": "Металл"}]
    assert material["evidence"] and material["evidence"][0]["quote"].startswith("Материал")
    assert material["before"] == "" and "Металл" in material["after"]

    # P0-5：原产国为空/原文证据为中国 → 确定性预填 90296（Китай），带来源引用，不是受保护跳过
    country = _find_suggestion(result, "attribute:4389")
    assert country is not None and country.get("default") is True
    assert country["value"] == [{"dictionary_value_id": 90296, "value": "Китай"}]
    assert country["source"] == "rule"
    assert country["evidence"] and country["evidence"][0]["source"] == "characteristics"
    assert "Китай" in country["evidence"][0]["quote"]
    assert not any(
        note["scope"] == "attribute:4389" and "受保护" in note["reason"]
        for note in result["notes"]
    )

    hashtags = _find_suggestion(result, "hashtags")
    assert hashtags is not None
    assert hashtags["safe"] is True
    for bad in ("подарок", "новый год", "скидка"):
        assert bad not in hashtags["value"]
    joined = " ".join(hashtags["value"]).casefold()
    assert "подар" not in joined and "скидк" not in joined and "новый год" not in joined
    assert "игрушка" in hashtags["value"]
    assert "移除营销词" in hashtags["reason"]
    assert "подарок" in hashtags["before"]

    # 已有模型属性值不被覆盖；正常标题/描述不改写
    assert _find_suggestion(result, "title") is None
    assert _find_suggestion(result, "description") is None
    assert _find_suggestion(result, "attribute:9048") is None
    assert result["baseHash"]
    assert result["scoreBefore"] == 29.5  # 2 图 4.5 + 描述 25 + 属性 1/9=11.1% -> 0
    # P0-5 默认值（85/8229/4389）+ 材料：属性 5/9=55.6% -> 15；4.5+25+15=44.5
    assert result["scoreAfterEstimate"] == 44.5
    assert result["estimatedGain"] == 15.0
    assert "audit" not in result

    # 应用 material 建议 → 写回 products.attributes 与 4191 等不受影响
    applied = enrichment_service.apply_product_selections(
        db_session,
        product_id="p_det",
        base_hash=result["baseHash"],
        selections=[{"key": material["key"], "value": material["value"]}],
    )
    assert applied["ok"] is True
    assert applied["scoreBefore"] == 29.5
    assert applied["scoreAfter"] == 37.0
    assert applied["audit"]["appliedKeys"] == ["attribute:4975"]
    stored = catalog_service.find_by_id(db_session, "p_det")
    by_id = {a.get("id"): a for a in stored["attributes"] if isinstance(a, dict)}
    assert by_id[4975]["dictionary_value_id"] == 61936
    assert by_id[4975]["values"] == [{"dictionary_value_id": 61936, "value": "Металл"}]
    assert by_id[9048]["value"] == "MODEL-KEEP"
    assert stored["status"] == "unpublished" and not stored.get("ozonProductId")
    assert stored["enrichmentAudit"][-1]["resultHash"] == applied["baseHash"]


@pytest.mark.parametrize(("raw", "expected"), [
    ({"hashtags": ["подарок"]}, []),
    ({"tags": ["игрушка", "новый", "год"]}, ["игрушка"]),
    ({"hashtags": ["игрушка"], "tags": ["игрушка", "скидка"]}, ["игрушка"]),
])
def test_cleanup_stored_marketing_tags_is_idempotent(db_session, raw, expected):
    _create_product(db_session, "p_raw", title="", **raw)
    product = catalog_service.find_by_id(db_session, "p_raw")
    generated = enrichment_service.generate_suggestions(db_session, product, options={"allowAi": False})
    suggestion = _find_suggestion(generated, "hashtags")
    assert suggestion and "移除营销词" in suggestion["reason"]
    assert suggestion["value"] == expected
    applied = enrichment_service.apply_batch(db_session, [{
        "productId": "p_raw", "baseHash": generated["baseHash"],
        "selections": [{"key": "hashtags", "value": suggestion["value"]}],
    }])["results"][0]
    assert applied["ok"] is True
    db_session.expire_all()
    clean = catalog_service.find_by_id(db_session, "p_raw")
    stored = db_session.get(Product, "p_raw").extra
    assert stored["hashtags"] == stored["tags"] == expected
    assert clean["hashtags"] == clean["tags"] == expected
    repeated = enrichment_service.generate_suggestions(db_session, clean, options={"allowAi": False})
    assert _find_suggestion(repeated, "hashtags") is None


def test_missing_dictionary_and_protected_weight_skipped_with_reason(db_session):
    _seed_category(db_session)
    product = _create_product(
        db_session,
        "p_skip",
        characteristics=[{"title": "Материал", "value": "НесуществующийМатериал"}],
    )
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": False}
    )
    assert _find_suggestion(result, "attribute:4975") is None
    assert any(
        note["scope"] == "attribute:4975" and "未命中本地字典" in note["reason"]
        for note in result["notes"]
    )


def test_missing_schema_skips_attributes_with_pending_category_note(db_session):
    product = _create_product(
        db_session,
        "p_noschema",
        descriptionCategoryId=0,
        typeId=0,
        description="Коротко",
        hashtags=[],
    )
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": False}
    )
    assert result["schemaStatus"] == "missing_category"
    assert any(
        note["scope"] == "attributes" and "待补类目" in note["reason"]
        for note in result["notes"]
    )
    # 无类目 schema 时属性建议一律跳过，不崩溃
    assert not [s for s in result["suggestions"] if s["field"] == "attribute"]


# ============================================================================
# 2. AI 路径：证据/字典校验、防编造、默认不改写
# ============================================================================


def test_ai_enrichment_verifies_evidence_dictionary_and_builds_safe_suggestions(db_session, monkeypatch):
    _seed_category(db_session)
    # 额外两个字典属性用于验证 AI 字典值校验：一个合法、一个伪造字典值 ID
    for attr_id, name, dict_id in (
        (999001, "Форма", 777001),
        (999002, "Стиль", 777002),
    ):
        db_session.add(CategoryAttribute(
            description_category_id=DESC_CAT_ID,
            type_id=TYPE_ID,
            attribute_id=attr_id,
            name=name,
            name_zh=name,
            name_ru=name,
            attr_type="String",
            is_required=0,
            is_collection=0,
            is_aspect=0,
            dictionary_id=dict_id,
            max_value_count=0,
        ))
    for dict_id, attr_id, value_id, value in (
        (777001, 999001, 777101, "Круглый"),
        (777002, 999002, 777201, "Классический"),
    ):
        db_session.add(AttributeDictionaryValue(
            dictionary_id=dict_id,
            attribute_id=attr_id,
            description_category_id=DESC_CAT_ID,
            type_id=TYPE_ID,
            value_id=value_id,
            value=value,
            value_zh=value,
            value_ru=value,
        ))
    db_session.flush()
    product = _create_product(
        db_session,
        "p_ai",
        title="",
        description="Игрушка, цвет черный, металл. Форма: Круглый. Стиль: Классический.",
        characteristics=[{"title": "Материал", "value": "Металл"}],
        attributes=[{"id": 9048, "value": "MODEL-KEEP", "values": [{"value": "MODEL-KEEP"}]}],
        hashtags=["подарок"],
    )
    calls = []

    def fake_generate(content_type, text, params=None):
        calls.append((content_type, text, params))
        reply = {
            "title": "Антистресс игрушка EDC металлическая",
            "description": LONG_DESC,
            "attributes": {
                "999001": {
                    "source": "description",
                    "quote": "Форма: Круглый",
                    "observed_values": ["Круглый"],
                    "option_ids": [777101],
                },
                "999002": {
                    "source": "description",
                    "quote": "Стиль: Классический",
                    "option_ids": [777999],
                },
                "22576": {
                    "source": "description",
                    "quote": "этой цитаты нет в описании",
                    "option_ids": [971890856],
                },
                "7188": {
                    "source": "description",
                    "quote": "цвет черный",
                    "value": "черный",
                },
                "4389": {
                    "source": "description",
                    "quote": "цвет черный",
                    "option_ids": [90296],
                },
                "85": {
                    "source": "description",
                    "quote": "цвет черный",
                    "option_ids": [126745801],
                },
            },
        }
        return json.dumps(reply, ensure_ascii=False)

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowRichContent": False}
    )

    assert len(calls) == 1
    content_type, text, params = calls[0]
    assert content_type == "product_optimization"
    assert params["language"] == "ru"
    request = json.loads(text)
    assert "title" in request["outputs"] and "description" in request["outputs"]
    assert request["outputs"]["description"] == {"minChars": 101, "maxChars": 500}
    pending_ids = {row["id"] for row in request["pending_attributes"]}
    assert 999001 in pending_ids and 999002 in pending_ids
    assert 85 not in pending_ids  # 品牌不允许 AI 编造
    assert 4389 not in pending_ids  # 原产国/厂商类受保护

    # 确定性字典/词表属性命中
    material = _find_suggestion(result, "attribute:4975")
    assert material and material["source"] == "dictionary"
    color = _find_suggestion(result, "attribute:10096")
    assert color is not None and color["source"] in {"rule", "dictionary"}
    assert color["value"] == [{"dictionary_value_id": 61574, "value": "черный"}]
    # AI 字典属性通过引用 + 字典值 ID + 选项文字校验
    shape = _find_suggestion(result, "attribute:999001")
    assert shape is not None
    assert shape["source"] == "ai"
    assert shape["safe"] is False
    assert shape["value"] == [{"dictionary_value_id": 777101, "value": "Круглый"}]
    assert "Круглый" in shape["evidence"][0]["quote"]
    # 伪造字典值 ID / 引用不存在 / 类型不匹配 / 未请求的受保护属性 → 不生成
    assert _find_suggestion(result, "attribute:999002") is None
    assert _find_suggestion(result, "attribute:22576") is None
    assert _find_suggestion(result, "attribute:7188") is None
    # P0-5：85/4389 由确定性默认生成（非 AI 伪造结果），AI 返回的伪造值不会被采纳
    country = _find_suggestion(result, "attribute:4389")
    assert country is not None and country.get("default") is True and country["source"] != "ai"
    assert country["value"] == [{"dictionary_value_id": 90296, "value": "Китай"}]
    brand = _find_suggestion(result, "attribute:85")
    assert brand is not None and brand.get("default") is True and brand["source"] != "ai"
    assert brand["value"][0]["dictionary_value_id"] == 126745801
    assert brand["value"][0]["value"] in {"NoName", "Нет бренда"}
    assert any("未在对应原文中出现" in note["reason"] for note in result["notes"])
    assert any("未通过校验" in note["reason"] or "字典" in note["reason"] for note in result["notes"])

    title = _find_suggestion(result, "title")
    assert title is not None and title["source"] == "ai" and title["safe"] is True
    assert title["before"] == "" and "Антистресс" in title["after"]
    desc = _find_suggestion(result, "description")
    assert desc is not None and desc["source"] == "ai" and desc["safe"] is False
    assert 101 <= len(desc["value"]) <= 500
    # 已有模型属性仍未被动建议覆盖
    assert _find_suggestion(result, "attribute:9048") is None
    # 营销词标签 cleanup 仍生效
    hashtags = _find_suggestion(result, "hashtags")
    assert hashtags is not None and "移除营销词" in hashtags["reason"]
    assert "подарок" not in " ".join(hashtags["value"]).lower()


def test_default_does_not_rewrite_normal_title_description_but_option_enables(db_session, monkeypatch):
    _seed_category(db_session)
    product = _create_product(
        db_session,
        "p_rewrite",
        title="Антистресс игрушка EDC металлическая",
        description=LONG_DESC,
        descriptionCategoryId=0,
        typeId=0,
        hashtags=["Антистресс", "игрушка", "EDC"],
    )
    calls = []

    def fake_generate(content_type, text, params=None):
        calls.append(json.loads(text))
        return json.dumps({
            "title": "Новый заголовок игрушки антистресс металлической",
            "description": LONG_DESC,
        }, ensure_ascii=False)

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    default_result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowRichContent": False}
    )
    assert calls == []
    assert _find_suggestion(default_result, "title") is None
    assert _find_suggestion(default_result, "description") is None

    rewrite_result = enrichment_service.generate_suggestions(
        db_session,
        product,
        options={
            "allowRewriteTitle": True,
            "allowRewriteDescription": True,
            "allowRichContent": False,
        },
    )
    assert len(calls) == 1
    assert "title" in calls[0]["outputs"] and "description" in calls[0]["outputs"]
    title = _find_suggestion(rewrite_result, "title")
    desc = _find_suggestion(rewrite_result, "description")
    assert title is not None and title["safe"] is False and title["before"].startswith("Антистресс")
    assert desc is not None and desc["safe"] is False and len(desc["value"]) <= 500


def test_ai_invalid_marketing_title_and_short_description_rejected(db_session, monkeypatch):
    _seed_category(db_session)
    product = _create_product(db_session, "p_bad_ai", title="", description="Коротко")
    monkeypatch.setattr(
        enrichment_service.ai_service,
        "generate",
        lambda content_type, text, params=None: json.dumps({
            "title": "Лучший подарок и скидка на игрушку",
            "description": "Слишком короткое описание",
        }, ensure_ascii=False),
    )
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowRichContent": False}
    )
    assert _find_suggestion(result, "title") is None
    assert _find_suggestion(result, "description") is None
    assert any("标题未通过校验" in n["reason"] for n in result["notes"])
    assert any("描述未通过校验" in n["reason"] for n in result["notes"])


# ============================================================================
# 3. 审核应用：冲突 / 单值安全 / 营销词二次拦截 / 审计
# ============================================================================


def test_apply_conflict_single_value_marketing_and_duplicate_brand_cleanup(db_session):
    _seed_category(db_session)
    product = _create_product(
        db_session,
        "p_apply",
        attributes=[
            {"id": 85, "value": "NoName", "values": [{"dictionary_value_id": 126745801, "value": "NoName"}]},
            {"id": 85, "value": "NoName", "values": [{"dictionary_value_id": 126745801, "value": "NoName"}]},
            {"id": 9048, "value": "MODEL-KEEP", "values": [{"value": "MODEL-KEEP"}]},
        ],
        hashtags=["подарок"],
    )
    generated = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": False}
    )
    cleanup = _find_suggestion(generated, "attribute:85")
    assert cleanup is not None
    assert cleanup["source"] == "cleanup" and cleanup["safe"] is True
    assert cleanup["value"] == [{"dictionary_value_id": 126745801, "value": "NoName"}]

    # 1) baseHash 冲突
    conflict = enrichment_service.apply_batch(db_session, [{
        "productId": "p_apply",
        "baseHash": "stale-hash",
        "selections": [{"key": cleanup["key"], "value": cleanup["value"]}],
    }])["results"][0]
    assert conflict["ok"] is False
    assert conflict["status"] == "conflict" and conflict["httpStatus"] == 409
    assert conflict["code"] == "conflict"
    assert conflict["currentBaseHash"] == generated["baseHash"]

    # 2) 营销词标签二次拦截（即使客户端伪造也写不进去）
    marketing = enrichment_service.apply_batch(db_session, [{
        "productId": "p_apply",
        "baseHash": generated["baseHash"],
        "selections": [{"key": "hashtags", "value": ["подарок", "новый год"]}],
    }])["results"][0]
    assert marketing["ok"] is False and marketing["httpStatus"] == 422
    assert marketing["code"] == "hashtag_marketing_words"

    # 3) 单值属性提交多个值被拒绝
    multi = enrichment_service.apply_batch(db_session, [{
        "productId": "p_apply",
        "baseHash": generated["baseHash"],
        "selections": [{"key": "attribute:10097", "value": [{"value": "черный"}, {"value": "белый"}]}],
    }])["results"][0]
    assert multi["ok"] is False and multi["code"] == "single_value_attribute"

    # 4) 已有效属性不允许覆盖
    overwrite = enrichment_service.apply_batch(db_session, [{
        "productId": "p_apply",
        "baseHash": generated["baseHash"],
        "selections": [{"key": "attribute:85", "value": [{"dictionary_value_id": 126745802, "value": "OtherBrand"}]}],
    }])["results"][0]
    assert overwrite["ok"] is False and overwrite["code"] == "attribute_locked"

    # 5) 合法 cleanup 应用：85 重复条目收敛为 1 条 + 审计
    applied = enrichment_service.apply_batch(db_session, [{
        "productId": "p_apply",
        "baseHash": generated["baseHash"],
        "selections": [{"key": cleanup["key"], "value": cleanup["value"]}],
    }])["results"][0]
    assert applied["ok"] is True
    assert applied["appliedKeys"] == ["attribute:85"]
    assert applied["scoreAfter"] >= applied["scoreBefore"]
    db_session.flush()
    stored = catalog_service.find_by_id(db_session, "p_apply")
    brand_rows = [a for a in stored["attributes"] if a.get("id") == 85]
    assert len(brand_rows) == 1
    assert brand_rows[0]["values"] == [{"dictionary_value_id": 126745801, "value": "NoName"}]
    audit = stored["enrichmentAudit"]
    assert len(audit) == 1
    assert audit[0]["baseHash"] == generated["baseHash"]
    assert audit[0]["resultHash"] == applied["baseHash"]
    assert audit[0]["appliedKeys"] == ["attribute:85"]
    assert audit[0]["scoreBefore"] == applied["scoreBefore"]
    assert audit[0]["scoreAfter"] == applied["scoreAfter"]
    assert audit[0]["previewVersion"].startswith("collect-content-score/v1+")
    assert stored["status"] == "unpublished"

    # 应用后旧 baseHash 必然冲突
    stale_after = enrichment_service.apply_batch(db_session, [{
        "productId": "p_apply",
        "baseHash": generated["baseHash"],
        "selections": [{"key": cleanup["key"], "value": cleanup["value"]}],
    }])["results"][0]
    assert stale_after["ok"] is False and stale_after["code"] == "conflict"
    assert stale_after["currentBaseHash"] == applied["baseHash"]


def test_apply_rejects_missing_schema_and_unknown_fields(db_session):
    _seed_category(db_session)
    product = _create_product(db_session, "p_noschema2", descriptionCategoryId=0, typeId=0)
    result = enrichment_service.generate_suggestions(db_session, product, options={"allowAi": False})
    base = result["baseHash"]
    for selections, expected_code in (
        ([{"key": "attribute:4975", "value": [{"dictionary_value_id": 61936}]}], "schema_missing"),
        ([{"key": "images", "value": ["https://evil.example/x.jpg"]}], "field_not_allowed"),
        ([{"key": "title", "value": "Лучший подарок и скидка"}], "title_marketing_words"),
        ([{"key": "description", "value": "Слишком коротко"}], "invalid_description"),
    ):
        res = enrichment_service.apply_batch(db_session, [{
            "productId": "p_noschema2", "baseHash": base, "selections": selections,
        }])["results"][0]
        assert res["ok"] is False, selections
        assert res["code"] == expected_code, (selections, res)
    assert enrichment_service.apply_batch(db_session, [{
        "productId": "missing-product", "baseHash": base, "selections": [{"key": "title", "value": "x"}],
    }])["results"][0]["status"] == "not_found"


# ============================================================================
# 4. Job API + apply API 全链路
# ============================================================================


def test_enrichment_job_api_review_apply_and_refresh_score(db_session, api_client, monkeypatch):
    _seed_category(db_session)
    _create_product(
        db_session,
        "p_job_ok",
        characteristics=[{"title": "Материал", "value": "Металл"}],
        attributes=[{"id": 9048, "value": "AI-1", "values": [{"value": "AI-1"}]}],
    )
    _create_product(
        db_session,
        "p_job_skip",
        title="Товар для дома",
        description="Коротко",
        descriptionCategoryId=0,
        typeId=0,
        hashtags=["Товар", "дома"],
    )
    monkeypatch.setattr(
        enrichment_jobs,
        "spawn_job_thread",
        lambda job_id: enrichment_jobs.run_job(job_id),
    )

    created = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={
            "productIds": ["p_job_ok", "p_job_skip", "p_job_missing"],
            "options": {"allowAi": False},
        },
    )
    assert created.status_code == 200
    job_id = created.json()["jobId"]
    assert job_id.startswith("enr_")

    job = api_client.get(f"/api/catalog/enrichment/jobs/{job_id}").json()
    assert job["status"] == "completed"
    assert job["persistence"] == "db"
    assert job["summary"] == {"total": 3, "pending": 0, "running": 0, "success": 1, "failed": 1, "skipped": 1, "interrupted": 0}
    by_pid = {item["productId"]: item for item in job["items"]}
    assert by_pid["p_job_ok"]["status"] == "success"
    assert by_pid["p_job_missing"]["status"] == "failed"
    assert "不存在" in by_pid["p_job_missing"]["reason"]
    assert by_pid["p_job_skip"]["status"] == "skipped"
    assert by_pid["p_job_skip"]["reason"]

    material = next(s for s in by_pid["p_job_ok"]["suggestions"] if s["key"] == "attribute:4975")
    assert material["safe"] is True
    p1_base = by_pid["p_job_ok"]["baseHash"]
    assert by_pid["p_job_ok"]["scoreBefore"] == 29.5
    assert by_pid["p_job_ok"]["scoreAfterEstimate"] == 44.5

    # 离开页面后仍可按 jobId 查询；重试 failed/skipped
    retried = api_client.post(
        f"/api/catalog/enrichment/jobs/{job_id}/retry",
        json={"includeSkipped": True},
    )
    assert retried.status_code == 200
    job_after_retry = api_client.get(f"/api/catalog/enrichment/jobs/{job_id}").json()
    assert job_after_retry["status"] == "completed"
    assert job_after_retry["summary"]["failed"] == 1
    assert job_after_retry["summary"]["skipped"] == 1
    assert job_after_retry["summary"]["success"] == 1
    new_item = next(i for i in job_after_retry["items"] if i["productId"] == "p_job_ok")
    material = next(s for s in new_item["suggestions"] if s["key"] == "attribute:4975")
    p1_base = new_item["baseHash"]

    # 审核应用：只应用选中项
    apply_resp = api_client.post(
        "/api/catalog/enrichment/apply",
        json={
            "items": [{
                "productId": "p_job_ok",
                "baseHash": p1_base,
                "selections": [{"key": material["key"], "value": material["value"]}],
            }]
        },
    )
    assert apply_resp.status_code == 200
    result = apply_resp.json()["results"][0]
    assert result["ok"] is True
    assert result["scoreBefore"] == 29.5
    assert result["scoreAfter"] == 37.0
    assert result["preview"]["score"] == 37.0
    assert result["appliedKeys"] == ["attribute:4975"]
    assert result["audit"]["appliedKeys"] == ["attribute:4975"]

    # 刷新预估分数接口返回新分数
    refreshed = api_client.post(
        "/api/catalog/content-scores",
        json={"productIds": ["p_job_ok"]},
    ).json()["items"][0]
    assert refreshed["score"] == 37.0
    assert refreshed["attributes"]["filled"] == 2

    # 旧 baseHash 再次应用 → 冲突且不重复写入
    conflict = api_client.post(
        "/api/catalog/enrichment/apply",
        json={
            "items": [{
                "productId": "p_job_ok",
                "baseHash": p1_base,
                "selections": [{"key": material["key"], "value": material["value"]}],
            }]
        },
    ).json()["results"][0]
    assert conflict["ok"] is False and conflict["code"] == "conflict"
    assert conflict["currentBaseHash"] == result["baseHash"]

    db_session.expire_all()
    stored = catalog_service.find_by_id(db_session, "p_job_ok")
    assert stored["status"] == "unpublished"
    assert stored["title"] == "Антистресс игрушка EDC"  # 未选中的标题/标签不改
    assert not stored.get("ozonProductId")
    by_id = {a.get("id"): a for a in stored["attributes"] if isinstance(a, dict)}
    assert by_id[4975]["dictionary_value_id"] == 61936
    assert by_id[9048]["value"] == "AI-1"
    assert len(stored["enrichmentAudit"]) == 1
    # 不写线上商品表
    assert db_session.query(OnlineProduct).count() == 0

    # 任务不存在 / 无重试项 / 空参数
    assert api_client.get("/api/catalog/enrichment/jobs/enr_missing").status_code == 404
    reset_job = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={"productIds": ["p_job_ok"], "options": {"allowAi": False}},
    )
    reset_id = reset_job.json()["jobId"]
    # p_job_ok 已有 material 后只剩标签建议/其他，仍 completed；无失败项时 retry 应 400
    no_retry = api_client.post(f"/api/catalog/enrichment/jobs/{reset_id}/retry", json={})
    assert no_retry.status_code == 400
    assert api_client.post("/api/catalog/enrichment/jobs", json={"productIds": []}).status_code == 422


def test_job_missing_product_fails_gracefully(db_session, api_client, monkeypatch):
    monkeypatch.setattr(
        enrichment_jobs,
        "spawn_job_thread",
        lambda job_id: enrichment_jobs.run_job(job_id),
    )
    created = api_client.post(
        "/api/catalog/enrichment/jobs",
        json={"productIds": ["does-not-exist"], "options": {"allowAi": False}},
    )
    assert created.status_code == 200
    job = api_client.get(f"/api/catalog/enrichment/jobs/{created.json()['jobId']}").json()
    assert job["status"] == "completed"
    assert job["items"][0]["status"] == "failed"
    assert job["items"][0]["errorCode"] == "not_found"
    assert job["items"][0]["error"]
