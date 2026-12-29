"""采集箱未上架内容评分只读预估测试（复用 content_optimizer.scoring 内核）。"""
from __future__ import annotations

import pytest

from erp.modules.catalog import content_score, service as catalog_service
from erp.modules.category.models import AttributeDictionaryValue, CategoryAttribute

DESC_CAT_ID = 17028973
TYPE_ID = 972055032
PRODUCT_ID = "id_collect_score_1"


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
    dict_values = [
        (28732849, 85, 126745801, "NoName", "无品牌", "NoName"),
        (1960, 8229, 92811, "Игрушка-антистресс", "抗压玩具", "Игрушка-антистресс"),
        (124412635, 22576, 971890856, "Пенспиннинг", "笔纺", "Пенспиннинг"),
        (1503, 4975, 61936, "Металл", "金属", "Металл"),
        (1494, 10096, 61574, "черный", "黑色", "черный"),
        (1935, 4389, 90296, "Китай", "中国", "Китай"),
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
        "price": 100,
        "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
        "description": "Коротко",
        "descriptionCategoryId": DESC_CAT_ID,
        "typeId": TYPE_ID,
        "attributes": [],
        "characteristics": [],
        "brand": "",
    }
    data.update(overrides)
    product = catalog_service.create_product(session, data)
    session.flush()
    return product


def _full_attributes():
    return [
        {"id": 85, "dictionary_value_id": 126745801, "values": [{"dictionary_value_id": 126745801, "value": "NoName"}]},
        {"id": 8229, "dictionary_value_id": 92811, "values": [{"dictionary_value_id": 92811, "value": "Игрушка-антистресс"}]},
        {"id": 22576, "dictionary_value_id": 971890856, "values": [{"dictionary_value_id": 971890856, "value": "Пенспиннинг"}]},
        {"id": 4975, "dictionary_value_id": 61936, "values": [{"dictionary_value_id": 61936, "value": "Металл"}]},
        {"id": 10096, "dictionary_value_id": 61574, "values": [{"dictionary_value_id": 61574, "value": "черный"}]},
        {"id": 10097, "value": "черный", "values": [{"value": "черный"}]},
        {"id": 7188, "value": "1", "values": [{"value": "1"}]},
        {"id": 4389, "dictionary_value_id": 90296, "values": [{"dictionary_value_id": 90296, "value": "Китай"}]},
        {"id": 9048, "value": "AI-1", "values": [{"value": "AI-1"}]},
    ]


def test_score_uses_spec_tiers_and_gaps(db_session):
    _seed_category(db_session)
    _create_product(
        db_session,
        attributes=[
            {"id": 85, "values": [{"dictionary_value_id": 126745801, "value": "NoName"}]},
            {"id": 4975, "values": [{"dictionary_value_id": 61936, "value": "Металл"}]},
        ],
    )
    card = content_score.preview_products(db_session, [PRODUCT_ID])["items"][0]

    # media: 2 图无视频 = 4.5；text: 7 字符 = 0；attributes: 2/9=22.2% -> 7.5
    assert card["score"] == 12.0
    assert card["grade"]["level"] == "low"
    groups = {g["key"]: g for g in card["groups"]}
    assert groups["media"]["points"] == 4.5
    assert groups["media"]["maxPoints"] == 45.0
    assert groups["text"]["points"] == 0.0
    assert groups["text"]["maxPoints"] == 25.0
    assert groups["other_attributes"]["points"] == 7.5
    assert groups["other_attributes"]["maxPoints"] == 30.0
    assert card["attributes"]["filled"] == 2
    assert card["attributes"]["total"] == 9  # 4191 简介已排除
    assert [row["id"] for row in card["attributes"]["missingRequired"]] == [8229]

    gaps = {g["id"]: g for g in card["gaps"]}
    assert gaps["media.images"]["deltaPoints"] == 22.5  # 2图无视频 4.5 → 8图无视频 27
    assert gaps["media.video"]["deltaPoints"] == 18.0
    assert gaps["text.description"]["deltaPoints"] == 25.0
    assert gaps["other_attributes.fill"]["deltaPoints"] == 7.5
    assert gaps["other_attributes.fill"]["target"] == 5  # ceil(50% * 9)
    # 系统默认字段（8229 类型/9048 型号/4389 原产国/85 品牌）不作为提分属性；
    # 8229 仅保留在 missingRequired，不进入计分缺口 attributes。
    assert "抗压玩具类型" in gaps["other_attributes.fill"]["attributes"]
    assert "类型" not in gaps["other_attributes.fill"]["attributes"]
    assert [row["id"] for row in card["attributes"]["missingScored"]] == [22576, 7188, 10097, 10096]
    assert "图片/视频生成待接入影策" in card["media"]["note"]
    assert card["media"]["generationAvailable"] is False
    assert card["mediaLimited"] is True
    assert card["schemaStatus"] == "ready"
    assert card["officialScoring"] is False
    assert "未上架预估" in card["note"]
    assert card["previewVersion"].startswith("collect-content-score/v1+")


def test_score_full_marks_with_video_and_all_attributes(db_session):
    _seed_category(db_session)
    _create_product(
        db_session,
        images=[f"https://cdn.example/{i}.jpg" for i in range(8)],
        videos=["https://cdn.example/video.mp4"],
        description="Описание товара достаточно длинное, чтобы превысить сто один символ и получить полный балл за текст. " * 2,
        attributes=_full_attributes(),
    )
    card = content_score.preview_products(db_session, [PRODUCT_ID])["items"][0]
    assert card["state"]["description_len"] >= 101
    assert card["score"] == 100.0
    assert card["grade"]["level"] == "high"
    assert card["attributes"]["filled"] == 9
    assert card["attributes"]["total"] == 9
    assert card["gaps"] == []
    assert card["media"]["hasVideo"] is True
    assert card["media"]["imageCount"] == 8
    assert card["mediaLimited"] is False
    assert card["text"]["tier"] == "ok"


def test_score_missing_schema_degrades_to_pending_category(db_session):
    _create_product(
        db_session,
        descriptionCategoryId=999999,
        typeId=888888,
        images=[f"https://cdn.example/{i}.jpg" for i in range(8)],
        description="Описание товара достаточно длинное, чтобы превысить сто один символ и получить полный балл за текст. " * 2,
    )
    card = content_score.preview_products(db_session, [PRODUCT_ID])["items"][0]
    assert card["schemaStatus"] == "missing_schema"
    assert "待补类目" in card["schemaNote"]
    assert card["attributes"]["total"] == 0
    assert card["attributes"]["estimated"] is False
    groups = {g["key"]: g for g in card["groups"]}
    assert groups["media"]["points"] == 27.0  # 8 图无视频
    assert groups["text"]["points"] == 25.0
    assert groups["other_attributes"]["points"] == 0.0
    assert card["score"] == 52.0
    schema_gap = next(g for g in card["gaps"] if g["id"] == "other_attributes.schema")
    assert "待补类目" in schema_gap["label"]
    assert schema_gap["auto"] is False

    # 连类目 ID 都缺失时同样不崩溃
    _create_product(
        db_session,
        id="id_no_category",
        descriptionCategoryId=0,
        typeId=0,
        title="Антистресс игрушка",
        description="Описание товара достаточно длинное, чтобы превысить сто один символ и получить полный балл за текст. " * 2,
    )
    card2 = content_score.preview_products(db_session, ["id_no_category"])["items"][0]
    assert card2["schemaStatus"] == "missing_category"
    assert "待补类目" in card2["schemaNote"]
    assert card2["score"] == 29.5  # 2 图 4.5 + 长描述 25


def test_score_batch_api_and_404(db_session, api_client):
    _seed_category(db_session)
    _create_product(db_session)
    _create_product(
        db_session,
        id="id_collect_score_2",
        images=[f"https://cdn.example/{i}.jpg" for i in range(8)],
        videos=["https://cdn.example/video.mp4"],
        description="Описание товара достаточно длинное, чтобы превысить сто один символ и получить полный балл за текст. " * 2,
        attributes=_full_attributes(),
    )

    response = api_client.post(
        "/api/catalog/content-scores",
        json={"productIds": [PRODUCT_ID, "missing-id", "id_collect_score_2"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["previewVersion"].startswith("collect-content-score/v1+")
    assert payload["missingIds"] == ["missing-id"]
    assert [item["productId"] for item in payload["items"]] == [PRODUCT_ID, "id_collect_score_2"]
    assert payload["items"][0]["score"] == 4.5  # 默认 2 图、短描述、无属性
    assert payload["items"][1]["score"] == 100.0

    single = api_client.get(f"/api/catalog/content-scores/{PRODUCT_ID}")
    assert single.status_code == 200
    assert single.json()["score"] == 4.5
    assert api_client.get("/api/catalog/content-scores/nope").status_code == 404
    assert api_client.post("/api/catalog/content-scores", json={"productIds": []}).status_code == 400


def test_score_read_only_does_not_write_product(db_session, api_client):
    _seed_category(db_session)
    before = _create_product(db_session)
    before_hash = content_score.preview_products(db_session, [PRODUCT_ID])["items"][0]["score"]
    api_client.post("/api/catalog/content-scores", json={"productIds": [PRODUCT_ID]})
    db_session.expire_all()
    after = catalog_service.find_by_id(db_session, PRODUCT_ID)
    assert after["updatedAt"] == before["updatedAt"]
    assert after["title"] == before["title"]
    assert after["attributes"] == before["attributes"]
    assert "enrichmentAudit" not in after
    assert before_hash == 4.5  # 默认 2 图、短描述、无属性
