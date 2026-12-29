"""采集箱属性补全 P0/P1 回归测试（评分口径校准、确定性默认、AI 批处理、1688 证据、受保护策略、语义守卫）。

全部使用内存 SQLite + 本地 fixture；AI 全部 monkeypatch，不调用真实付费 AI、不依赖生产库。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from erp.modules.catalog import content_score, enrichment_service, score_optimize
from erp.modules.catalog import service as catalog_service
from erp.modules.category.models import AttributeDictionaryValue, CategoryAttribute
from erp.modules.online_products.models import OnlineProduct

DESC_CAT_ID = 17027907
TYPE_ID = 92424
ICE_CATEGORY = "住宅和花园 > 烹饪配件 > 冰格、糖果模具"
LONG_DESC = (
    "Мягкая антистресс игрушка из металла с черным покрытием. Подходит для снятия стресса "
    "и развития мелкой моторики. Компактный размер удобно носить с собой каждый день."
)
ICE_DESC = (
    "Силиконовая форма объемом 1240 мл подходит для приготовления льда и порционного замораживания "
    "супов, соусов, овощей и ягод. В форме 4 ячейки по 310 мл. Герметичная крышка защищает содержимое "
    "от посторонних запахов и предотвращает вытекание жидкости. Форма выдерживает температуру "
    "от −40 до +200 °C. Ее легко мыть вручную или в посудомоечной машине."
)

# 生产类目 17027907/92424 的 32 个属性（脱敏保留 ID/名称/字典定义，用于 id_2fdf 构造样本）
ICE_SCHEMA = [
    (85, "Бренд", "品牌", 28732849, 1, 0),
    (4180, "Название", "名称", 0, 0, 0),
    (4191, "Аннотация", "简介", 0, 0, 0),
    (4383, "Вес товара, г", "商品重量，克", 0, 0, 0),
    (4384, "Комплектация", "配套", 0, 0, 0),
    (4389, "Страна-изготовитель", "原产国", 1935, 0, 1),
    (4497, "Вес с упаковкой, г", "含包装重量，克", 0, 0, 0),
    (8229, "Тип", "类型", 1960, 1, 0),
    (8513, "Количество в упаковке, шт", "每包数量,pcs", 0, 0, 0),
    (8789, "Название файла PDF", "PDF文件名称", 0, 0, 0),
    (8790, "Документ PDF", "PDF 文件", 0, 0, 0),
    (9024, "Код продавца", "卖家代码", 0, 0, 0),
    (9048, "Название модели", "型号名称", 0, 0, 0),
    (9070, "Признак 18+", "签名18+", 0, 0, 0),
    (10096, "Цвет товара", "商品颜色", 1494, 0, 1),
    (10400, "Гарантия", "保证", 46700526, 0, 0),
    (11254, "Rich-контент JSON", "JSON富内容", 0, 0, 0),
    (11619, "Название принта", "印刷名称", 0, 0, 0),
    (11650, "Количество заводских упаковок", "原厂包装数量", 0, 0, 0),
    (12222, "Палочки в комплекте", "包括棍棒", 44714691, 0, 0),
    (12748, "Количество ячеек, шт", "电池片数量", 0, 0, 0),
    (21837, "Видео: название", "视频：标题", 0, 0, 0),
    (21841, "Видео: ссылка", "视频：链接", 0, 0, 0),
    (21845, "Видеообложка: ссылка", "视频封面：链接", 0, 0, 0),
    (22211, "Материал формы", "模具材料", 124412377, 0, 0),
    (22232, "ТН ВЭД коды ЕАЭС", "欧亚经济联盟的HS编码", 124412395, 0, 0),
    (22273, "Видео: товары на видео", "视频：视频中的商品", 0, 0, 0),
    (22390, "Объединить в похожие товары", "组合成类似的产品", 0, 0, 0),
    (23171, "#Хештеги", "#主题标签", 0, 0, 0),
    (23249, "Количество товара в УЕИ", "统一计量单位中的商品数量", 0, 0, 0),
    (23333, "Вид кухонного инструмента", "厨房工具的类型", 124412698, 0, 1),
    (23536, "Нужен код маркировки", "需要标记代码", 0, 0, 0),
]
ICE_SCORED_IDS = {85, 4383, 4384, 4389, 8229, 8513, 9048, 10096, 10400, 22211, 23171, 23333}
ICE_NON_SCORING_IDS = {
    4180, 4497, 8789, 8790, 9024, 9070, 11619, 11650, 12222, 12748, 21837,
    22232, 22273, 22390, 23249, 23536,
}


def _add_attr(
    session,
    attr_id: int,
    name: str,
    name_zh: str = "",
    *,
    dictionary_id: int = 0,
    required: bool = False,
    collection: bool = False,
    max_value_count: int = 0,
    attr_type: str = "String",
    desc_cat_id: int = DESC_CAT_ID,
    type_id: int = TYPE_ID,
):
    session.add(CategoryAttribute(
        description_category_id=desc_cat_id,
        type_id=type_id,
        attribute_id=attr_id,
        name=name,
        name_zh=name_zh or name,
        name_ru=name,
        attr_type=attr_type,
        is_required=1 if required else 0,
        is_collection=1 if collection else 0,
        is_aspect=0,
        dictionary_id=dictionary_id,
        max_value_count=max_value_count,
    ))


def _add_dict(session, dictionary_id: int, attr_id: int, value_id: int, value: str, value_zh: str = ""):
    session.add(AttributeDictionaryValue(
        dictionary_id=dictionary_id,
        attribute_id=attr_id,
        description_category_id=DESC_CAT_ID,
        type_id=TYPE_ID,
        value_id=value_id,
        value=value,
        value_zh=value_zh or value,
        value_ru=value,
    ))


def _seed_ice_schema(session):
    for attr_id, name, name_zh, dict_id, required, collection in ICE_SCHEMA:
        _add_attr(
            session, attr_id, name, name_zh,
            dictionary_id=dict_id, required=bool(required), collection=bool(collection),
        )
    for dictionary_id, attr_id, value_id, value, value_zh in [
        (28732849, 85, 126745801, "NoName", "无品牌"),
        (1935, 4389, 90296, "Китай", "中国"),
        (1494, 10096, 61589, "светло-зеленый", "浅绿色"),
        (124412377, 22211, 971391883, "Силикон", "硅胶"),
        (124412698, 23333, 972863254, "Форма для льда", "制冰模具"),
    ]:
        _add_dict(session, dictionary_id, attr_id, value_id, value, value_zh)
    session.flush()


def _create_ice_product(session, product_id: str, **overrides):
    data = {
        "id": product_id,
        "title": "Силиконовая форма для льда, 4 ячейки",
        "platform": "ozon",
        "price": 100,
        "category": ICE_CATEGORY,
        "images": [f"https://cdn.example/{i}.jpg" for i in range(5)],
        "detailImages": [],
        "description": ICE_DESC,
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


def _ice_like_attributes():
    """id_2fdfb1fccc 的 13 个属性（脱敏值，保留 ID/dict 结构）。"""
    return [
        {"id": 23171, "value": "#Силиконовая #форма", "values": [{"value": "#Силиконовая #форма"}]},
        {"id": 4180, "value": "Силиконовая форма для льда", "values": [{"value": "Силиконовая форма для льда"}]},
        {"id": 8229, "dictionary_value_id": 92424, "value": "Форма для льда",
         "values": [{"dictionary_value_id": 92424, "value": "Форма для льда"}]},
        {"id": 10096, "dictionary_value_id": 61589, "value": "светло-зеленый",
         "values": [{"dictionary_value_id": 61589, "value": "светло-зеленый"}]},
        {"id": 22211, "dictionary_value_id": 971391883, "value": "Силикон",
         "values": [{"dictionary_value_id": 971391883, "value": "Силикон"}]},
        {"id": 23333, "dictionary_value_id": 972863254, "value": "Форма для льда",
         "values": [{"dictionary_value_id": 972863254, "value": "Форма для льда"}]},
        {"id": 10097, "value": "Светло-зеленый", "values": [{"value": "Светло-зеленый"}]},
        {"id": 4383, "value": "332", "values": [{"value": "332"}]},
        {"id": 85, "dictionary_value_id": 126745801, "values": [{"dictionary_value_id": 126745801}]},
        {"id": 4191, "value": ICE_DESC, "values": [{"value": ICE_DESC}]},
        {"id": 9048, "value": "MOD-BAED35C6", "values": [{"value": "MOD-BAED35C6"}]},
        {"id": 4389, "dictionary_value_id": 90296, "values": [{"dictionary_value_id": 90296}]},
        {"id": 11254, "value": "{\"content\":[{\"blocks\":[]}],\"version\":0.3}",
         "values": [{"value": "{\"content\":[{\"blocks\":[]}],\"version\":0.3}"}]},
    ]


def _create_simple_product(session, product_id: str, **overrides):
    data = {
        "id": product_id,
        "title": "Товар для теста",
        "platform": "1688",
        "price": 100,
        "images": ["https://cdn.example/1.jpg"],
        "description": "Описание товара.",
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


def _find(result, key):
    return next((s for s in result["suggestions"] if s["key"] == key), None)


def _add_online_groups(session, *, sku: str = "ONLINE-1", ozon_product_id: str = "7522037064",
                       offer_id: str = "1084135477742", category: str = ICE_CATEGORY,
                       other_rating: float = 50.0, improve=None, synced_at: datetime | None = None,
                       conditions=None):
    synced = synced_at or datetime.now()
    groups = [
        {"key": "media", "weight": 45.0, "rating": 50.0, "conditions": []},
        {"key": "text", "weight": 25.0, "rating": 100.0, "conditions": []},
        {
            "key": "other_attributes", "weight": 30.0, "rating": other_rating,
            "conditions": conditions if conditions is not None else (
                [{"key": "attribute_50", "description": "Заполнено от 50% атрибутов", "cost": 50.0, "fulfilled": True}]
                if other_rating >= 50 else
                [{"key": "attribute_15", "description": "Заполнено от 15% атрибутов", "cost": 25.0, "fulfilled": True},
                 {"key": "attribute_50", "description": "Заполнено от 50% атрибутов", "cost": 50.0, "fulfilled": False}]
            ),
            "improveAttributes": improve if improve is not None else [{"id": 4384, "name": "Комплектация"}],
        },
    ]
    row = OnlineProduct(
        sku=sku,
        title="Online",
        image="https://cdn.example/o.jpg",
        ozon_product_id=ozon_product_id,
        ozon_offer_id=offer_id,
        category=category,
        content_groups={"sku": sku, "groups": groups, "rating": 60.0,
                        "syncedAt": synced.isoformat(timespec="seconds")},
    )
    session.add(row)
    session.flush()
    return row


# ============================================================================
# P0-1 / P0-2：媒体加和公式 + 校准分母 + 官方 content_groups 关联
# ============================================================================


def test_calibrated_ice_sample_matches_official_77_5(db_session):
    _seed_ice_schema(db_session)
    _create_ice_product(
        db_session, "id_ice_fixture",
        ozonProductId="7522037064", offerId="1084135477742",
        # 生产数据 detail_images 为 images 的子集（重复 URL 去重后仍为 5 张）
        detailImages=[f"https://cdn.example/{i}.jpg" for i in range(1, 5)],
        attributes=_ice_like_attributes(),
    )
    card = content_score.preview_products(db_session, ["id_ice_fixture"])["items"][0]

    assert card["score"] == 77.5
    groups = {g["key"]: g for g in card["groups"]}
    assert groups["media"]["points"] == 22.5  # 5 图无视频：50×0.45
    assert groups["text"]["points"] == 25.0   # 348 字 + 富内容封顶 25
    assert groups["other_attributes"]["points"] == 30.0  # 9/12 = 75% >70%

    attrs = card["attributes"]
    assert card["schemaRawAttributeCount"] == 32
    assert card["schemaAttributeCount"] == 12
    assert card["optionalAttributeCount"] == 16
    assert attrs["filled"] == 9 and attrs["total"] == 12
    assert attrs["ratio"] == 0.75
    assert attrs["estimated"] is True
    assert attrs["scoringSource"] == "calibrated_estimate"
    assert "校准" in attrs["basisNote"]
    assert {row["id"] for row in attrs["missingScored"]} == {4384, 8513, 10400}
    assert attrs["missingBaseline"] == []
    # 非计分/系统/长尾字段不进入计分分母
    scored_ids = ICE_SCORED_IDS
    assert len(scored_ids) == 12
    missing_scored_ids = {row["id"] for row in attrs["missingScored"]}
    assert not (missing_scored_ids & ICE_NON_SCORING_IDS)
    assert {row["id"] for row in card["optionalAttributes"]} <= ICE_NON_SCORING_IDS
    assert card["officialScoring"] is False
    assert card["officialGroupsUsed"] is False
    assert card["scoringSource"] == "calibrated_estimate"
    assert "未上架预估（校准）" in card["note"]
    assert "非 Ozon 官方评分" in card["note"]
    # 属性已 30 分，无属性缺口；非计分长尾不出现在缺口里
    assert all(gap["id"] != "other_attributes.fill" for gap in card["gaps"])


def test_calibrated_scoring_excludes_non_scoring_and_requires_dict_ids(db_session):
    _seed_ice_schema(db_session)
    _create_ice_product(
        db_session, "id_dict_check",
        attributes=[
            # 字典属性只有文本、没有 dictionary_value_id → 不算已填
            {"id": 10096, "value": "светло-зеленый", "values": [{"value": "светло-зеленый"}]},
            # 非字典属性有值 → 算已填
            {"id": 4383, "value": "332", "values": [{"value": "332"}]},
            # 非计分字段有值不影响分母
            {"id": 4180, "value": "Название", "values": [{"value": "Название"}]},
        ],
    )
    card = content_score.preview_products(db_session, ["id_dict_check"])["items"][0]
    attrs = card["attributes"]
    assert attrs["total"] == 12
    assert attrs["filled"] == 1  # 仅 4383
    assert 4180 not in {row["id"] for row in attrs["missingScored"]}
    assert 10096 in {row["id"] for row in attrs["missingScored"]}
    assert 4383 not in {row["id"] for row in attrs["missingScored"]}


def test_cover_video_attribute_21845_counts_as_video(db_session):
    _seed_ice_schema(db_session)
    _create_ice_product(
        db_session, "id_cover_video",
        images=["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
        detailImages=[],
        attributes=[
            {"id": 21845, "value": "https://cdn.example/cover.mp4",
             "values": [{"value": "https://cdn.example/cover.mp4"}]},
        ],
    )
    card = content_score.preview_products(db_session, ["id_cover_video"])["items"][0]
    assert card["media"]["hasVideo"] is True
    assert card["state"]["has_video"] is True
    # 2 图 + 视频：min(100, 40+10)*0.45 = 22.5
    assert {g["key"]: g for g in card["groups"]}["media"]["points"] == 22.5


def test_official_groups_present_overrides_attribute_score_and_gaps(db_session):
    _seed_ice_schema(db_session)
    _create_ice_product(
        db_session, "id_official",
        ozonProductId="7522037064", offerId="1084135477742",
        attributes=_ice_like_attributes(),
    )
    _add_online_groups(
        db_session, other_rating=50.0,
        improve=[{"id": 4384, "name": "Комплектация"}, {"id": 8789, "name": "PDF文件名称"}],
    )
    card = content_score.preview_products(db_session, ["id_official"])["items"][0]

    assert card["officialGroupsUsed"] is True
    assert card["scoringSource"] == "official_groups"
    assert card["officialScoring"] is False
    attrs = card["attributes"]
    assert attrs["estimated"] is False
    assert attrs["scoringSource"] == "official_groups"
    assert attrs["officialRating"] == 50.0
    assert attrs["officialWeight"] == 30.0
    assert attrs["officialPoints"] == 15.0
    assert card["score"] == 62.5  # 22.5 + 25 + 15
    assert {g["key"]: g for g in card["groups"]}["other_attributes"]["points"] == 15.0
    # 官方 improve_attributes 直接决定缺口；非计分 8789 不进入计分缺口 attributes
    gap = next(g for g in card["gaps"] if g["id"] == "other_attributes.fill")
    assert gap["official"] is True
    assert "官方口径" in gap["label"]
    assert gap["attributes"] == ["配套"]
    assert gap["deltaPoints"] == 15.0  # rating50 + cost50 -> 100
    assert "属性不足（官方口径）" in gap["label"]
    assert attrs["officialImproveIds"] == [4384]
    assert attrs["missingBaseline"] == []
    assert {row["id"] for row in card["optionalAttributes"]} & {8789}


def test_official_groups_rejected_when_stale_mismatch_or_ambiguous(db_session):
    _seed_ice_schema(db_session)
    _create_ice_product(
        db_session, "id_stale", ozonProductId="PID-STALE", offerId="OFF-STALE",
        attributes=_ice_like_attributes(),
    )
    _add_online_groups(session=db_session, sku="S-STALE", ozon_product_id="PID-STALE",
                       offer_id="OFF-STALE", synced_at=datetime.now() - timedelta(days=45))
    card = content_score.preview_products(db_session, ["id_stale"])["items"][0]
    assert card["officialGroupsUsed"] is False and card["scoringSource"] == "calibrated_estimate"

    # 类目不一致：即使 ozon_product_id 相同也不采用
    _create_ice_product(
        db_session, "id_cat_bad", ozonProductId="PID-CAT", offerId="OFF-CAT",
        category="别的类目 > 其他", attributes=_ice_like_attributes(),
    )
    _add_online_groups(session=db_session, sku="S-CAT", ozon_product_id="PID-CAT",
                       offer_id="OFF-CAT", category=ICE_CATEGORY)
    card = content_score.preview_products(db_session, ["id_cat_bad"])["items"][0]
    assert card["officialGroupsUsed"] is False

    # offer 弱关联：类目必须齐全一致；多条同 offer 结果必须拒绝（避免错配）
    _create_ice_product(
        db_session, "id_offer_amb", ozonProductId="", offerId="OFF-AMB",
        attributes=_ice_like_attributes(),
    )
    _add_online_groups(session=db_session, sku="S-AMB1", ozon_product_id="PID-AMB1",
                       offer_id="OFF-AMB", category=ICE_CATEGORY)
    _add_online_groups(session=db_session, sku="S-AMB2", ozon_product_id="PID-AMB2",
                       offer_id="OFF-AMB", category=ICE_CATEGORY)
    card = content_score.preview_products(db_session, ["id_offer_amb"])["items"][0]
    assert card["officialGroupsUsed"] is False

    # 类目齐全且唯一匹配的 offer 才可使用
    _create_ice_product(
        db_session, "id_offer_ok", ozonProductId="", offerId="OFF-OK",
        attributes=_ice_like_attributes(),
    )
    _add_online_groups(session=db_session, sku="S-OK", ozon_product_id="PID-OK",
                       offer_id="OFF-OK", category=ICE_CATEGORY)
    card = content_score.preview_products(db_session, ["id_offer_ok"])["items"][0]
    assert card["officialGroupsUsed"] is True
    assert card["attributes"]["officialPoints"] == 15.0


def test_score_optimize_plan_exposes_calibration_and_optional_fields(db_session, monkeypatch):
    _seed_ice_schema(db_session)
    _create_ice_product(
        db_session, "id_plan_cal",
        ozonProductId="7522037064", offerId="1084135477742",
        attributes=[
            {"id": 85, "dictionary_value_id": 126745801, "values": [{"dictionary_value_id": 126745801}]},
            {"id": 8229, "dictionary_value_id": 92424, "value": "Форма для льда",
             "values": [{"dictionary_value_id": 92424, "value": "Форма для льда"}]},
            {"id": 4389, "dictionary_value_id": 90296, "values": [{"dictionary_value_id": 90296}]},
            {"id": 9048, "value": "MOD-1", "values": [{"value": "MOD-1"}]},
        ],
    )

    def _no_ai(*args, **kwargs):
        raise AssertionError("dryRun 不应调用 AI")

    monkeypatch.setattr(enrichment_service.ai_service, "generate", _no_ai)
    plan = score_optimize.plan_products(db_session, ["id_plan_cal"])
    assert plan["dryRun"] is True and plan["officialScoring"] is False
    assert "非 Ozon 官方评分" in plan["note"]
    assert plan["optionalAttributeCount"] == 16
    item = plan["items"][0]
    assert item["scoringSource"] == "calibrated_estimate"
    assert item["estimated"] is True
    assert item["officialGroupsUsed"] is False
    assert item["scoringBasis"]["source"] == "calibrated_estimate"
    assert len(item["optionalAttributes"]) == 16
    assert all(row["id"] in ICE_NON_SCORING_IDS for row in item["optionalAttributes"])
    # 兼容字段仍在
    for key in ("productId", "scoreBefore", "scoreAfterEstimate", "estimatedGain",
                "actions", "actionDetails", "blocked", "itemOptions"):
        assert key in item


def test_score_optimize_plan_uses_official_improve_attributes(db_session, monkeypatch):
    _seed_ice_schema(db_session)
    _create_ice_product(
        db_session, "id_plan_official",
        ozonProductId="7522037064", offerId="1084135477742",
        attributes=_ice_like_attributes(),
    )
    _add_online_groups(db_session, other_rating=50.0, improve=[{"id": 4384, "name": "Комплектация"}])

    def _no_ai(*args, **kwargs):
        raise AssertionError("dryRun 不应调用 AI")

    monkeypatch.setattr(enrichment_service.ai_service, "generate", _no_ai)
    plan = score_optimize.plan_products(db_session, ["id_plan_official"])
    item = plan["items"][0]
    assert item["scoringSource"] == "official_groups"
    assert item["officialGroupsUsed"] is True
    assert item["estimated"] is False
    assert item["scoringBasis"]["matchBy"] == "ozon_product_id"
    assert "官方口径" in next(a["label"] for a in item["actionDetails"] if a["kind"] == "fill_attributes")
    gap = next(g for g in item["blocked"] + item["actionDetails"] if False) if False else None
    assert item["actions"] == ["fill_attributes"]
    assert item["plannedGain"] == 15.0
    # 非计分长尾只进入 optionalAttributes
    assert all(row["id"] in ICE_NON_SCORING_IDS for row in item["optionalAttributes"])


# ============================================================================
# P0-5：确定性默认值（85/8229/4389/9048 + 不随机 8292/8205）
# ============================================================================


def test_deterministic_defaults_fill_and_are_stable_without_random(db_session):
    for attr_id, name, dict_id, required in [
        (85, "Бренд", 28732849, True),      # 本地字典 0 行缺失也要按平台默认 126745801
        (8229, "Тип", 1960, True),
        (4389, "Страна-изготовитель", 1935, False),
        (9048, "Название модели", 0, False),
        (8292, "Объединить в похожие товары", 0, False),
        (8205, "Срок годности, дней", 0, False),
    ]:
        _add_attr(db_session, attr_id, name, dictionary_id=dict_id, required=required)
    _add_dict(db_session, 1935, 4389, 90296, "Китай", "中国")
    db_session.flush()
    _create_simple_product(db_session, "id_defaults", skus=[{"skuCode": "SKU-XYZ"}])

    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "id_defaults"),
        options={"allowAi": False},
    )
    brand = _find(result, "attribute:85")
    assert brand is not None and brand.get("default") is True
    assert brand["value"][0]["dictionary_value_id"] == 126745801
    assert brand["value"][0]["value"] in {"NoName", "Нет бренда"}
    assert brand["evidence"][0]["source"] == "default"
    assert "默认无品牌" in brand["evidence"][0]["quote"] or "126745801" in brand["evidence"][0]["quote"]
    assert not any(n["scope"] == "attribute:85" and "字典缺失" in n["reason"] for n in result["notes"])

    country = _find(result, "attribute:4389")
    assert country is not None and country.get("default") is True
    assert country["value"][0]["dictionary_value_id"] == 90296
    assert country["evidence"][0]["source"] == "default"

    type_attr = _find(result, "attribute:8229")
    assert type_attr is not None and type_attr.get("default") is True
    assert type_attr["value"][0]["dictionary_value_id"] == TYPE_ID

    expected_model = "MOD-" + hashlib.md5(b"SKU-XYZ").hexdigest()[:8].upper()
    model = _find(result, "attribute:9048")
    assert model is not None and model.get("default") is True
    assert model["value"] == [{"value": expected_model}]
    assert "无随机" in model["reason"]

    # 再次生成结果完全一致（确定性，无随机）
    again = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "id_defaults"),
        options={"allowAi": False},
    )
    assert _find(again, "attribute:9048")["value"] == model["value"]

    assert _find(result, "attribute:8292") is None
    assert any(n["scope"] == "attribute:8292" and "禁止随机" in n["reason"] for n in result["notes"])
    assert _find(result, "attribute:8205") is None
    assert any(
        n["scope"] == "attribute:8205" and ("1095" in n["reason"] or "禁止默认" in n["reason"])
        for n in result["notes"]
    )
    assert "1095" not in json.dumps(result["suggestions"], ensure_ascii=False)


def test_deterministic_defaults_respect_brand_existing_and_contrary_country(db_session):
    for attr_id, name, dict_id, required in [
        (85, "Бренд", 28732849, True),
        (4389, "Страна-изготовитель", 1935, False),
        (9048, "Название модели", 0, False),
    ]:
        _add_attr(db_session, attr_id, name, dictionary_id=dict_id, required=required)
    _add_dict(db_session, 28732849, 85, 126745801, "NoName", "无品牌")
    _add_dict(db_session, 28732849, 85, 126745802, "OtherBrand", "其他品牌")
    _add_dict(db_session, 1935, 4389, 90296, "Китай", "中国")
    db_session.flush()

    # 真实品牌证据：不默认无品牌
    _create_simple_product(
        db_session, "id_brand_ev",
        brand="OtherBrand",
        characteristics=[{"title": "Страна-изготовитель", "value": "Вьетнам"}],
    )
    result = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "id_brand_ev"),
        options={"allowAi": False},
    )
    brand = _find(result, "attribute:85")
    assert brand is None or brand["value"][0]["dictionary_value_id"] != 126745801
    # 相反原产国证据：不默认中国，给出理由
    assert _find(result, "attribute:4389") is None
    assert any(
        n["scope"] == "attribute:4389" and "相反原产国证据" in n["reason"]
        for n in result["notes"]
    )

    # 已有合法值不被覆盖
    _create_simple_product(
        db_session, "id_existing",
        attributes=[
            {"id": 85, "dictionary_value_id": 126745802, "values": [{"dictionary_value_id": 126745802, "value": "OtherBrand"}]},
            {"id": 4389, "dictionary_value_id": 90296, "values": [{"dictionary_value_id": 90296, "value": "Китай"}]},
            {"id": 9048, "value": "KEEP-MODEL", "values": [{"value": "KEEP-MODEL"}]},
        ],
    )
    result2 = enrichment_service.generate_suggestions(
        db_session, catalog_service.find_by_id(db_session, "id_existing"),
        options={"allowAi": False},
    )
    assert _find(result2, "attribute:85") is None
    assert _find(result2, "attribute:4389") is None
    assert _find(result2, "attribute:9048") is None


# ============================================================================
# P0-4：AI 批处理预算 / 覆盖 / 失败说明
# ============================================================================


def _seed_batch_schema(db_session):
    _add_attr(db_session, 85, "Бренд", "品牌", dictionary_id=28732849, required=True)
    _add_attr(db_session, 8229, "Тип", "类型", dictionary_id=1960, required=True)
    _add_attr(db_session, 4389, "Страна-изготовитель", "原产国", dictionary_id=1935)
    _add_attr(db_session, 9048, "Название модели", "型号名称")
    _add_attr(db_session, 4384, "Комплектация", "配套")
    _add_attr(db_session, 4383, "Вес товара, г", "商品重量，克")
    _add_attr(db_session, 8513, "Количество в упаковке, шт", "每包数量,pcs")
    _add_attr(db_session, 10096, "Цвет товара", "商品颜色", dictionary_id=1494)
    _add_attr(db_session, 22232, "ТН ВЭД коды ЕАЭС", "欧亚经济联盟的HS编码")
    _add_attr(db_session, 12748, "Количество ячеек, шт", "电池片数量")
    for idx in range(1, 11):
        _add_attr(db_session, 990000 + idx, f"Характеристика {idx}", f"特征{idx}")
    _add_dict(db_session, 28732849, 85, 126745801, "NoName", "无品牌")
    _add_dict(db_session, 1935, 4389, 90296, "Китай", "中国")
    _add_dict(db_session, 1494, 10096, 61574, "черный", "黑色")
    db_session.flush()


def _batch_product(db_session, pid="id_batch"):
    return _create_simple_product(
        db_session,
        pid,
        title="",
        platform="1688",
        description="Описание товара.",
        attributes=[
            {"id": 85, "dictionary_value_id": 126745801, "values": [{"dictionary_value_id": 126745801}]},
            {"id": 8229, "dictionary_value_id": TYPE_ID, "values": [{"dictionary_value_id": TYPE_ID}]},
            {"id": 4389, "dictionary_value_id": 90296, "values": [{"dictionary_value_id": 90296}]},
            {"id": 9048, "value": "MOD-KEEP", "values": [{"value": "MOD-KEEP"}]},
        ],
        characteristics=[{"title": "颜色", "value": "黑色"}],
        skus=[{"skuCode": "sk-1",
               "spec": "套装清单: 主机, 说明书 | 重量: 500 g | 每包数量: 12 件 | price: 9.9 | cookie: sid=abc"}],
    )


def test_ai_batches_cover_all_scored_missing_without_eight_cap(db_session, monkeypatch):
    _seed_batch_schema(db_session)
    product = _batch_product(db_session)
    calls = []

    def fake_generate(content_type, text, params=None):
        request = json.loads(text)
        calls.append(request)
        attributes = {}
        for row in request.get("pending_attributes") or []:
            aid = int(row["id"])
            if aid == 4384:
                attributes[str(aid)] = {
                    "source": "1688.specs",
                    "quote": "套装清单: 主机, 说明书",
                    "observed_values": ["主机"],
                    "value": "主机",
                }
            elif aid == 4383:
                attributes[str(aid)] = {
                    "source": "1688.specs",
                    "quote": "重量: 500 g",
                    "observed_values": ["500"],
                    "value": "500",
                }
            elif aid == 8513:
                attributes[str(aid)] = {
                    "source": "1688.specs",
                    "quote": "每包数量: 12 件",
                    "observed_values": ["12"],
                    "value": "12",
                }
            elif aid == 10096:
                attributes[str(aid)] = {
                    "source": "1688.characteristics",
                    "quote": "颜色: 黑色",
                    "observed_values": ["黑色"],
                    "option_ids": [61574],
                }
            else:
                attributes[str(aid)] = {
                    "source": "description",
                    "quote": "Описание товара.",
                    "observed_values": ["Описание товара."],
                    "value": "Описание товара.",
                }
        return json.dumps({
            "title": "Товар для теста",
            "description": LONG_DESC,
            "attributes": attributes,
        }, ensure_ascii=False)

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    result = enrichment_service.generate_suggestions(
        db_session, product,
        options={"allowAi": True, "allowRichContent": False},
    )

    # 14 个缺失计分属性（含 4384/4383/8513/10096）：2 批 × 最多 8 个
    missing_ids = {4384, 4383, 8513, 10096, *[990000 + i for i in range(1, 11)]}
    assert len(calls) == 2
    assert all(1 <= len(call["pending_attributes"]) <= enrichment_service.AI_ATTRIBUTE_BATCH_SIZE
               for call in calls)
    batch_ids = [int(row["id"]) for call in calls for row in call["pending_attributes"]]
    assert set(batch_ids) == missing_ids
    # 4384/4383/10096 位于首批（优先级靠前）
    first_ids = [int(row["id"]) for row in calls[0]["pending_attributes"]]
    assert 4384 in first_ids and 4383 in first_ids and 10096 in first_ids
    assert result["aiBatches"] == 2
    assert result["aiPendingCount"] == len(missing_ids)
    assert result["aiSkippedByBudget"] == 0
    # 所有批次属性都生成了建议，没有静默丢弃
    for aid in missing_ids:
        assert _find(result, f"attribute:{aid}") is not None, aid
    # 非计分/长尾与受保护字段不送 AI、不作为提分建议
    for aid in (22232, 12748):
        assert str(aid) not in {str(row["id"]) for call in calls for row in call["pending_attributes"]}
        assert _find(result, f"attribute:{aid}") is None
    assert any(n["scope"] == "attribute:22232" for n in result["notes"])
    # 1688 规格中文证据通过校验并记录来源类型
    spec_suggestion = _find(result, "attribute:4384")
    assert spec_suggestion["source"] == "ai"
    assert spec_suggestion["evidenceSource"]["type"] == "1688_sku_specs"
    assert "<" not in json.dumps(calls, ensure_ascii=False)


def test_ai_copy_budget_overflow_reports_every_unprocessed_attribute():
    pending = [
        {"id": 700000 + i, "name": f"Поле {i}", "name_zh": "", "is_required": False,
         "is_collection": False, "dictionary_id": 0}
        for i in range(1, 36)
    ]
    calls = []

    def fake_generate(content_type, text, params=None):
        request = json.loads(text)
        calls.append(request)
        attributes = {}
        for row in request.get("pending_attributes") or []:
            attributes[str(row["id"])] = {
                "source": "description",
                "quote": "Товар",
                "observed_values": ["Товар"],
                "value": "Товар",
            }
        return json.dumps({"attributes": attributes}, ensure_ascii=False)

    import erp.modules.catalog.enrichment_service as es
    original = es.ai_service.generate
    es.ai_service.generate = fake_generate
    try:
        notes = []
        result = es._ai_copy(
            {"id": "p_budget", "platform": "1688"},
            sources={"description": "Товар"},
            schema_attrs=[],
            pending=pending,
            need_title=False,
            need_description=False,
            rewrite_title=False,
            rewrite_description=False,
            desc_id=DESC_CAT_ID,
            type_id=TYPE_ID,
            session=None,
            dict_cache={},
            notes=notes,
            allow_ai=True,
        )
    finally:
        es.ai_service.generate = original

    assert result["batchCount"] == enrichment_service.AI_MAX_ATTRIBUTE_BATCHES == 4
    assert [len(call["pending_attributes"]) for call in calls] == [8, 8, 8, 8]
    assert result["pendingCount"] == 35
    assert result["skippedByBudget"] == 3
    assert len(result["attributes"]) == 32
    overflow_notes = [n for n in notes if "超出单商品 AI 预算" in n["reason"]]
    assert len(overflow_notes) == 3
    assert {n["scope"] for n in overflow_notes} == {"attribute:700033", "attribute:700034", "attribute:700035"}


def test_ai_failure_and_no_evidence_produce_no_suggestions(db_session, monkeypatch):
    _seed_batch_schema(db_session)
    product = _batch_product(db_session, "id_ai_fail")

    def boom(*args, **kwargs):
        raise RuntimeError("upstream 503")

    monkeypatch.setattr(enrichment_service.ai_service, "generate", boom)
    failed = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": True, "allowRichContent": False},
    )
    assert not [s for s in failed["suggestions"] if s.get("source") == "ai" and s.get("field") == "attribute"]
    assert any(n["scope"] == "ai" and "AI 调用未成功" in n["reason"] for n in failed["notes"])
    assert any(n["scope"] == "attribute:4384" and "AI 调用失败" in n["reason"] for n in failed["notes"])
    assert any(n["scope"] == "attribute:990001" and "AI 调用失败" in n["reason"] for n in failed["notes"])

    def no_evidence(content_type, text, params=None):
        request = json.loads(text)
        attributes = {
            str(row["id"]): {"status": "no_evidence", "reason": "资料未提及"}
            for row in request.get("pending_attributes") or []
        }
        return json.dumps({"status": "no_evidence", "reason": "资料不足", "attributes": attributes},
                          ensure_ascii=False)

    monkeypatch.setattr(enrichment_service.ai_service, "generate", no_evidence)
    empty = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": True, "allowRichContent": False},
    )
    assert not [s for s in empty["suggestions"] if s.get("source") == "ai" and s.get("field") == "attribute"]
    assert any(n["scope"] == "ai" and "资料不足" in n["reason"] for n in empty["notes"])
    assert any(n["scope"] == "attribute:4384" and "AI 未找到充分依据" in n["reason"] for n in empty["notes"])


# ============================================================================
# P1-1：1688 证据上下文 / 引用校验 / 无 1688 数据降级
# ============================================================================


def test_ai_request_includes_sanitized_1688_context_and_records_source_types(db_session, monkeypatch):
    for attr_id, name, name_zh, dict_id, required in [
        (85, "Бренд", "品牌", 28732849, True),
        (8229, "Тип", "类型", 1960, True),
        (4389, "Страна-изготовитель", "原产国", 1935, False),
        (9048, "Название модели", "型号名称", 0, False),
        (10096, "Цвет товара", "商品颜色", 1494, False),
        (990020, "Стиль", "风格", 0, False),
        (990021, "Параметр поставки", "供货参数", 0, False),
        (990022, "Назначение", "用途", 0, False),
    ]:
        _add_attr(db_session, attr_id, name, name_zh, dictionary_id=dict_id, required=required)
    _add_dict(db_session, 28732849, 85, 126745801, "NoName", "无品牌")
    _add_dict(db_session, 1935, 4389, 90296, "Китай", "中国")
    _add_dict(db_session, 1494, 10096, 61574, "черный", "黑色")
    db_session.flush()
    product = _create_simple_product(
        db_session, "id_1688_context",
        title="",
        platform="1688",
        description="Описание товара.",
        attributes=[
            {"id": 85, "dictionary_value_id": 126745801, "values": [{"dictionary_value_id": 126745801}]},
            {"id": 8229, "dictionary_value_id": TYPE_ID, "values": [{"dictionary_value_id": TYPE_ID}]},
            {"id": 4389, "dictionary_value_id": 90296, "values": [{"dictionary_value_id": 90296}]},
            {"id": 9048, "value": "MOD-KEEP", "values": [{"value": "MOD-KEEP"}]},
        ],
        characteristics=[
            {"title": "颜色", "value": "黑色"},
            {"title": "材质", "value": "食品级硅胶"},
            {"title": "价格", "value": "9.9元"},
            {"title": "采购价", "value": "5.5元"},
        ],
        skus=[{
            "skuCode": "sku-1688",
            "spec": "套装清单: 主机, 说明书 | 重量: 500 g | 颜色: 黑色 | price: 12.5 | cookie: sid=secret",
        }],
        weight="0.35kg",
        grossWeight="450g",
        packageQty=12,
        price=99.0,
        cookie="session-secret",
        sourceUrl="https://internal.example/secret",
    )
    calls = []

    def fake_generate(content_type, text, params=None):
        request = json.loads(text)
        calls.append(request)
        return json.dumps({
            "attributes": {
                "10096": {
                    "source": "1688.characteristics",
                    "quote": "颜色: 黑色",
                    "observed_values": ["黑色"],
                    "option_ids": [61574],
                },
                "990020": {
                    "source": "1688.specs",
                    "quote": "套装清单: 主机, 说明书",
                    "observed_values": ["主机"],
                    "value": "主机",
                },
                "990021": {
                    "source": "1688.packaging",
                    "quote": "grossWeight: 450g",
                    "observed_values": ["450"],
                    "value": "450",
                },
                "990022": {
                    "source": "inference",
                    "quote": "Описание товара.",
                    "value": "Описание товара.",
                },
            }
        }, ensure_ascii=False)

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": True, "allowRichContent": False},
    )
    assert len(calls) == 1
    request = calls[0]
    context = request["evidence_context"]
    assert context["source"] == "1688"
    titles = {row["title"] for row in context["characteristics"]}
    assert "颜色" in titles and "材质" in titles
    assert "价格" not in titles and "采购价" not in titles
    assert context["sku_specs"] and any("套装清单" in row["spec"] for row in context["sku_specs"])
    assert context["weight"] and any(row["grams"] == 350.0 for row in context["weight"])
    assert context["packaging"]["qty"] == 12
    assert context["packaging"]["weight_lines"]
    assert context["media"] == {
        "image_count": 1, "detail_image_count": 0, "video_count": 0, "has_video": False,
    }
    assert "1688.characteristics" in request["sources"]
    assert "1688.specs" in request["sources"]
    assert "1688.packaging" in request["sources"]
    assert "1688.weight" in request["sources"]
    dumped = json.dumps(request, ensure_ascii=False)
    for forbidden in ("9.9", "5.5", "12.5", "cookie", "session-secret", "internal.example", "https://", "http://"):
        assert forbidden not in dumped, forbidden

    color = _find(result, "attribute:10096")
    assert color is not None and color["source"] == "ai"
    assert color["evidenceSource"] == {"key": "1688.characteristics", "type": "1688_characteristics"}
    assert color["evidence"][0]["sourceType"] == "1688_characteristics"
    assert color["value"][0]["dictionary_value_id"] == 61574

    style = _find(result, "attribute:990020")
    assert style is not None
    assert style["evidenceSource"]["type"] == "1688_sku_specs"
    assert style["value"] == [{"value": "主机"}]

    packaging_weight = _find(result, "attribute:990021")
    assert packaging_weight is not None
    assert packaging_weight["evidenceSource"]["type"] == "1688_packaging"
    assert packaging_weight["value"] == [{"value": "450"}]

    # source=inference 的 AI 结果被拒绝
    assert _find(result, "attribute:990022") is None
    assert any(
        n["scope"] == "attribute:990022" and "图片/推断/空来源" in n["reason"]
        for n in result["notes"]
    )


def test_ai_request_degrades_without_1688_data(db_session, monkeypatch):
    _add_attr(db_session, 85, "Бренд", "品牌", dictionary_id=28732849, required=True)
    _add_attr(db_session, 8229, "Тип", "类型", dictionary_id=1960, required=True)
    _add_attr(db_session, 4389, "Страна-изготовитель", "原产国", dictionary_id=1935)
    _add_attr(db_session, 990030, "Назначение", "用途")
    _add_dict(db_session, 28732849, 85, 126745801, "NoName", "无品牌")
    _add_dict(db_session, 1935, 4389, 90296, "Китай", "中国")
    db_session.flush()
    # Ozon 商品无 1688 特征/SKU/重量/包装
    product = _create_simple_product(
        db_session, "id_no_1688",
        title="", platform="ozon", description="Описание товара.",
        attributes=[
            {"id": 85, "dictionary_value_id": 126745801, "values": [{"dictionary_value_id": 126745801}]},
            {"id": 8229, "dictionary_value_id": TYPE_ID, "values": [{"dictionary_value_id": TYPE_ID}]},
            {"id": 4389, "dictionary_value_id": 90296, "values": [{"dictionary_value_id": 90296}]},
            {"id": 9048, "value": "MOD-Z", "values": [{"value": "MOD-Z"}]},
        ],
    )
    calls = []

    def fake_generate(content_type, text, params=None):
        request = json.loads(text)
        calls.append(request)
        return json.dumps({"title": "Товар для теста"}, ensure_ascii=False)

    monkeypatch.setattr(enrichment_service.ai_service, "generate", fake_generate)
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": True, "allowRichContent": False},
    )
    assert len(calls) == 1
    assert "evidence_context" not in calls[0]
    assert not any(k.startswith("1688.") for k in calls[0]["sources"])
    assert result["status"] in {"success", "skipped"}


# ============================================================================
# P1-2：受保护字段按 ID 策略（证据可填 / 无证据留空 / 禁止 AI）
# ============================================================================


def _seed_protected_schema(db_session):
    for attr_id, name, name_zh, dict_id in [
        (85, "Бренд", "品牌", 28732849),
        (8229, "Тип", "类型", 1960),
        (4389, "Страна-изготовитель", "原产国", 1935),
        (9048, "Название модели", "型号名称", 0),
        (4384, "Комплектация", "配套", 0),
        (4383, "Вес товара, г", "商品重量，克", 0),
        (8513, "Количество в упаковке, шт", "每包数量,pcs", 0),
        (4497, "Вес с упаковкой, г", "含包装重量，克", 0),
        (10400, "Гарантия", "保证", 46700526),
        (22232, "ТН ВЭД коды ЕАЭС", "欧亚经济联盟的HS编码", 0),
        (990040, "Размер, см", "尺寸", 0),
    ]:
        _add_attr(db_session, attr_id, name, name_zh, dictionary_id=dict_id)
    _add_dict(db_session, 28732849, 85, 126745801, "NoName", "无品牌")
    _add_dict(db_session, 1935, 4389, 90296, "Китай", "中国")
    db_session.flush()


def _protected_base_attrs():
    return [
        {"id": 85, "dictionary_value_id": 126745801, "values": [{"dictionary_value_id": 126745801}]},
        {"id": 8229, "dictionary_value_id": TYPE_ID, "values": [{"dictionary_value_id": TYPE_ID}]},
        {"id": 4389, "dictionary_value_id": 90296, "values": [{"dictionary_value_id": 90296}]},
        {"id": 9048, "value": "MOD-KEEP", "values": [{"value": "MOD-KEEP"}]},
    ]


def test_protected_evidence_fields_fill_with_quotes_and_no_ai(db_session, monkeypatch):
    _seed_protected_schema(db_session)
    product = _create_simple_product(
        db_session, "id_prot_ok",
        description=LONG_DESC,
        characteristics=[{
            "title": "Комплектация",
            "value": "Форма для льда — 1 шт, крышка — 1 шт",
        }],
        weight="0.35kg",
        grossWeight="450g",
        packageQty=12,
        attributes=_protected_base_attrs(),
    )

    def _no_ai(*args, **kwargs):
        raise AssertionError("受保护白名单确定性补填不应调用 AI")

    monkeypatch.setattr(enrichment_service.ai_service, "generate", _no_ai)
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": True, "allowRichContent": False},
    )

    set_contents = _find(result, "attribute:4384")
    assert set_contents is not None
    assert set_contents["value"] == [{"value": "Форма для льда — 1 шт, крышка — 1 шт"}]
    assert set_contents["evidence"][0]["sourceType"] == "1688_characteristics"
    assert "Комплектация" in set_contents["evidence"][0]["quote"]

    weight = _find(result, "attribute:4383")
    assert weight is not None
    assert weight["value"] == [{"value": "350"}]  # kg→g 换算
    assert weight["evidence"][0]["sourceType"] == "1688_weight"
    assert weight["evidence"][0]["quote"]

    pack_qty = _find(result, "attribute:8513")
    assert pack_qty is not None
    assert pack_qty["value"] == [{"value": "12"}]
    assert pack_qty["evidence"][0]["sourceType"] == "1688_packaging"

    packaged_weight = _find(result, "attribute:4497")
    assert packaged_weight is not None and packaged_weight.get("optional") is True
    assert packaged_weight["value"] == [{"value": "450"}]
    assert packaged_weight["evidence"][0]["sourceType"] == "1688_packaging"
    assert "包装" in packaged_weight["reason"]

    # 10400 / 22232 无证据不生成、不送 AI
    assert not any(n["scope"] == "ai" for n in result["notes"])
    assert _find(result, "attribute:10400") is None
    assert any(n["scope"] == "attribute:10400" and "质保" in n["reason"] for n in result["notes"])
    assert _find(result, "attribute:22232") is None
    assert any(
        n["scope"] == "attribute:22232" and ("HS" in n["reason"] or "合规" in n["reason"])
        for n in result["notes"]
    )
    # 未列入白名单的受保护字段（尺寸）仍人工跳过
    assert _find(result, "attribute:990040") is None
    assert any(n["scope"] == "attribute:990040" and "受保护" in n["reason"] for n in result["notes"])


def test_protected_evidence_fields_empty_without_evidence(db_session, monkeypatch):
    _seed_protected_schema(db_session)
    product = _create_simple_product(
        db_session, "id_prot_empty",
        description=LONG_DESC,
        characteristics=[],
        weight="350g",  # 只有净重，不能推断含包装重量
        attributes=_protected_base_attrs(),
    )

    def _no_ai(*args, **kwargs):
        raise AssertionError("无证据的受保护字段不应调用 AI")

    monkeypatch.setattr(enrichment_service.ai_service, "generate", _no_ai)
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": True, "allowRichContent": False},
    )
    assert _find(result, "attribute:4384") is None
    assert any(n["scope"] == "attribute:4384" and "缺少配套" in n["reason"] for n in result["notes"])
    assert _find(result, "attribute:4383") is not None  # 净重证据可填 4383
    assert _find(result, "attribute:4497") is None
    assert any(
        n["scope"] == "attribute:4497" and "不用商品净重推断" in n["reason"]
        for n in result["notes"]
    )
    assert _find(result, "attribute:8513") is None
    assert any(n["scope"] == "attribute:8513" and "缺少每包数量" in n["reason"] for n in result["notes"])
    assert not any(n["scope"] == "ai" for n in result["notes"])
    assert _find(result, "attribute:10400") is None
    assert _find(result, "attribute:22232") is None
    # 没有把 350 误填到含包装重量
    assert "attribute:4497" not in {s["key"] for s in result["suggestions"]}


# ============================================================================
# P1-3：语义相关性守卫
# ============================================================================


def test_semantic_guard_rejects_ice_tray_cell_count_and_allows_true_fields():
    battery_attr = {"id": 12748, "name": "Количество ячеек, шт", "name_zh": "电池片数量", "name_ru": "Количество ячеек, шт"}
    ok, reason = enrichment_service.semantic_relevance_check(
        battery_attr,
        quote="В форме 4 ячейки по 310 мл",
        observed_values=["4"],
    )
    assert ok is False
    assert "电池" in reason or "аккумулятор" in reason.lower() or "ячейк" in reason

    ok2, _ = enrichment_service.semantic_relevance_check(
        battery_attr,
        quote="Аккумулятор 18650, 4 ячейки",
        observed_values=["4"],
    )
    assert ok2 is True

    # 真实字段不误杀
    checks = [
        ({"id": 4384, "name": "Комплектация", "name_zh": "配套"},
         "Комплектация: форма для льда, крышка", ["форма для льда"]),
        ({"id": 4383, "name": "Вес товара, г", "name_zh": "商品重量，克"},
         "Вес товара: 350 г", ["350"]),
        ({"id": 10096, "name": "Цвет товара", "name_zh": "商品颜色"},
         "Цвет: черный", ["черный"]),
        ({"id": 8513, "name": "Количество в упаковке, шт", "name_zh": "每包数量,pcs"},
         "Упаковка: 12 шт", ["12"]),
        ({"id": 22576, "name": "Вид игрушки", "name_zh": "玩具类型"},
         "Вид игрушки: антистресс", ["антистресс"]),
    ]
    for attr, quote, observed in checks:
        assert enrichment_service.semantic_relevance_check(attr, quote=quote, observed_values=observed)[0] is True


def test_ai_verify_rejects_semantic_mismatch_but_accepts_true_evidence(db_session):
    _seed_protected_schema(db_session)
    _add_dict(db_session, 1494, 10096, 61574, "черный", "黑色")
    _add_attr(db_session, 10096, "Цвет товара", "商品颜色", dictionary_id=1494)
    db_session.flush()
    sources = {
        "description": "В форме 4 ячейки по 310 мл. Комплектация: форма, крышка. Вес: 350 г. Цвет: черный.",
        "1688.specs": "Комплектация: форма, крышка | Вес: 350 г",
    }
    pending = [
        {"id": 12748, "name": "Количество ячеек, шт", "name_zh": "电池片数量", "dictionary_id": 0},
        {"id": 4384, "name": "Комплектация", "name_zh": "配套", "dictionary_id": 0},
        {"id": 4383, "name": "Вес товара, г", "name_zh": "商品重量，克", "dictionary_id": 0},
        {"id": 10096, "name": "Цвет товара", "name_zh": "商品颜色", "dictionary_id": 1494},
    ]
    reply = {"attributes": {
        "12748": {
            "source": "description", "quote": "В форме 4 ячейки по 310 мл",
            "observed_values": ["4"], "value": "4",
        },
        "4384": {
            "source": "1688.specs", "quote": "Комплектация: форма, крышка",
            "observed_values": ["форма"], "value": "форма, крышка",
        },
        "4383": {
            "source": "description", "quote": "Вес: 350 г",
            "observed_values": ["350"], "value": "350",
        },
        "10096": {
            "source": "description", "quote": "Цвет: черный",
            "observed_values": ["черный"], "option_ids": [61574],
        },
    }}
    notes = []
    suggestions = enrichment_service._verify_ai_attributes(
        reply,
        pending_attributes=pending,
        sources=sources,
        session=db_session,
        desc_id=DESC_CAT_ID,
        type_id=TYPE_ID,
        dict_cache={},
        notes=notes,
    )
    by_id = {s["attributeId"]: s for s in suggestions}
    assert 12748 not in by_id
    assert any(n["scope"] == "attribute:12748" and "语义不相关" in n["reason"] for n in notes)
    assert 4384 in by_id
    assert by_id[4384]["value"] == [{"value": "форма, крышка"}]
    assert 4383 in by_id and by_id[4383]["value"] == [{"value": "350"}]
    assert 10096 in by_id
    assert by_id[10096]["value"][0]["dictionary_value_id"] == 61574
    # 语义守卫的误杀范围有限：普通未列出的属性仍通过严格引用校验
    assert all(s["source"] == "ai" for s in suggestions)


def test_warranty_fills_only_with_explicit_policy_evidence_and_hs_never_auto(db_session, monkeypatch):
    _seed_protected_schema(db_session)
    _add_dict(db_session, 46700526, 10400, 5001, "12 месяцев", "12个月")
    db_session.flush()
    product = _create_simple_product(
        db_session, "id_warranty_ok",
        description=LONG_DESC,
        warranty="12 месяцев",
        characteristics=[{"title": "ТН ВЭД", "value": "3924 10 000 0"}],
        attributes=[*_protected_base_attrs(), {"id": 4384, "value": "Форма, крышка", "values": [{"value": "Форма, крышка"}]},
                    {"id": 4383, "value": "350", "values": [{"value": "350"}]},
                    {"id": 8513, "value": "1", "values": [{"value": "1"}]}],
    )

    def _no_ai(*args, **kwargs):
        raise AssertionError("明确质保证据与 HS 编码均不应调用 AI")

    monkeypatch.setattr(enrichment_service.ai_service, "generate", _no_ai)
    result = enrichment_service.generate_suggestions(
        db_session, product, options={"allowAi": True, "allowRichContent": False},
    )
    warranty = _find(result, "attribute:10400")
    assert warranty is not None
    assert warranty["value"][0]["dictionary_value_id"] == 5001
    assert warranty["evidence"][0]["sourceType"] == "merchant_policy"
    assert "12 месяцев" in warranty["evidence"][0]["quote"]
    # 22232 即使特征提供了 HS 编码也不自动填充/AI
    assert _find(result, "attribute:22232") is None
    assert any(
        n["scope"] == "attribute:22232" and ("HS" in n["reason"] or "合规" in n["reason"])
        for n in result["notes"]
    )
    assert not any(n["scope"] == "ai" for n in result["notes"])
