"""采集箱价格一致性与货源运费回归测试（SKU 3437046037 现场问题）。

覆盖：
1. 智选资产导入采集箱：售价/划线价保持资产原设定换算值（59.06/76.78），
   不按 legacy 编辑器的货源价估算公式重算；国内/国际运费从资产快照透传；
2. 发布 payload 直接使用商品自身售价（59.06）与划线价（76.78）；
3. 历史商品 extra 缺少运费时，列表/详情经 selection 服务端口只读补全，
   已有运费快照优先，不覆盖；
4. 运费回填脚本 dry-run/apply 幂等，只补缺失字段且不改动价格等其他字段。

全部使用内存 SQLite，不访问生产库或外网。
"""
from __future__ import annotations

from decimal import Decimal

from erp.modules.catalog import backfill_freight
from erp.modules.catalog import service as catalog_service
from erp.modules.publish import payload as publish_payload
from erp.modules.selection import service as selection_service
from erp.modules.selection.models import SelectionSource
from tests.test_attribute_status import (
    _create_selection_asset,
    _enriched_payload,
    _forbid_network,
)
from tests.test_publish_attributes_pipeline import (
    _create_product,
    _seed_category,
)

REPORTED_SKU = "3437046037"


def _prepare_reported_asset(db_session):
    """构造与生产 SKU 3437046037 同数值的智选资产。"""
    asset = _create_selection_asset(
        db_session,
        asset_id="asset-3437046037",
        sku=REPORTED_SKU,
        offer_id="706550827729",
    )
    asset.suggested_price_rub = Decimal("739.97")
    asset.cny_to_rub = Decimal("12.529")
    asset.purchase_price_cny = Decimal("15.80")
    asset.domestic_freight_cny = Decimal("5.0")
    asset.freight_cny = Decimal("7.023")
    asset.last_mile_fee_cny = Decimal("1.197222")
    asset.catalog_status = "ozon"
    source = db_session.get(SelectionSource, f"{asset.id}-source")
    source.price_cny = Decimal("15.80")
    db_session.commit()
    return asset


def test_selection_import_keeps_asset_price_and_passes_freight(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _prepare_reported_asset(db_session)
    enriched = {REPORTED_SKU: _enriched_payload()}

    converted = selection_service.assets_to_catalog(
        db_session, [asset.id], enrich=False, enriched_by_sku=enriched
    )
    assert converted["converted"] == 1, converted
    product_id = converted["products"][0]["productId"]
    db_session.commit()

    stored = catalog_service.find_by_id(db_session, product_id)
    assert stored["price"] == 59.06
    assert stored["oldPrice"] == 76.78
    assert stored["sourcePrice"] == 15.8
    assert stored["skus"] == []
    assert stored["domesticFreight"] == 5.0
    assert stored["internationalFreight"] == 7.023

    # 列表与详情接口都返回同一组价格/运费（列表=编辑=发布一致）
    listed = api_env["client"].get("/api/products").json()["list"]
    listed_item = next(item for item in listed if item["id"] == product_id)
    detail = api_env["client"].get(f"/api/products/{product_id}").json()
    for item in (listed_item, detail):
        assert item["price"] == 59.06
        assert item["oldPrice"] == 76.78
        assert item["domesticFreight"] == 5.0
        assert item["internationalFreight"] == 7.023

    # 直接发布链路：build_ozon_product_items 使用商品自身价格，而非库存空的 SKU 行
    items = publish_payload.build_ozon_product_items(
        {**stored, "characteristics": []}, currency_code="CNY"
    )
    assert len(items) == 1
    assert items[0]["price"] == "59.06"
    assert items[0]["old_price"] == "76.78"


def test_selection_import_without_freight_keeps_none(db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(
        db_session, asset_id="asset-no-freight", sku="6000000001", offer_id="7000000001"
    )
    db_session.commit()
    converted = selection_service.assets_to_catalog(
        db_session,
        [asset.id],
        enrich=False,
        enriched_by_sku={"6000000001": _enriched_payload()},
    )
    product_id = converted["products"][0]["productId"]
    db_session.commit()

    stored = catalog_service.find_by_id(db_session, product_id)
    assert stored["price"] == 60
    assert stored["oldPrice"] == 78
    assert stored["domesticFreight"] is None
    assert stored["internationalFreight"] is None


def test_list_and_detail_fill_missing_freight_from_asset_but_keep_stored(
    api_env, db_session, monkeypatch
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(
        db_session, asset_id="asset-live", sku=REPORTED_SKU, offer_id="706550827729"
    )
    asset.domestic_freight_cny = Decimal("5.0")
    asset.freight_cny = Decimal("7.023")
    _create_product(
        db_session,
        id="prod-live",
        sku=REPORTED_SKU,
        title="Набор скейтборда для пальцев",
        price=59.06,
        oldPrice=76.78,
        sourcePrice=15.8,
        skus=[],
        entrySource="selection_import",
    )
    # 已有部分快照时必须保留原值，只补缺失字段
    _create_product(
        db_session,
        id="prod-stored",
        sku=REPORTED_SKU,
        title="已有人工运费快照",
        price=59.06,
        oldPrice=76.78,
        sourcePrice=15.8,
        skus=[],
        domesticFreight=9.99,
    )
    _create_product(
        db_session,
        id="prod-no-asset",
        sku="NO-MATCH-SKU",
        title="无智选资产",
        price=79.9,
        oldPrice=99.9,
        sourcePrice=21.8,
        skus=[],
    )
    db_session.commit()

    listed, total = catalog_service.list_products(db_session, page=1, page_size=20)
    assert total == 3
    by_id = {item["id"]: item for item in listed}
    assert by_id["prod-live"]["domesticFreight"] == 5.0
    assert by_id["prod-live"]["internationalFreight"] == 7.023
    assert by_id["prod-live"]["price"] == 59.06
    assert by_id["prod-stored"]["domesticFreight"] == 9.99
    assert by_id["prod-stored"]["internationalFreight"] == 7.023
    assert by_id["prod-no-asset"]["domesticFreight"] is None
    assert by_id["prod-no-asset"]["internationalFreight"] is None

    # 不带 attributeStatus 过滤的普通分页分支同样补全
    detail = api_env["client"].get("/api/products/prod-live").json()
    assert detail["price"] == 59.06
    assert detail["oldPrice"] == 76.78
    assert detail["domesticFreight"] == 5.0
    assert detail["internationalFreight"] == 7.023
    direct_detail = catalog_service.get_product_detail(db_session, "prod-live")
    assert direct_detail["domesticFreight"] == 5.0
    assert direct_detail["internationalFreight"] == 7.023

    # attributeStatus 过滤分支（SQLite 下为待补充/需处理均可命中）也带运费
    for status in ("complete", "supplement", "action"):
        filtered, count = catalog_service.list_products(
            db_session, attribute_status=status, page=1, page_size=20
        )
        if count:
            assert any(
                item["id"] == "prod-live" and item["domesticFreight"] == 5.0
                for item in filtered
            )


def test_catalog_freight_lookup_is_batched_by_sku(db_session):
    asset_a = _create_selection_asset(
        db_session, asset_id="asset-a", sku="SKU-A", offer_id="700-A"
    )
    asset_a.domestic_freight_cny = Decimal("3.5")
    asset_a.freight_cny = Decimal("8.25")
    asset_b = _create_selection_asset(
        db_session, asset_id="asset-b", sku="SKU-B", offer_id="700-B"
    )
    asset_b.domestic_freight_cny = Decimal("0")
    asset_b.freight_cny = None
    db_session.commit()
    lookup = selection_service.catalog_freight_by_skus(
        db_session, ["SKU-A", "SKU-B", "SKU-A", "", "UNKNOWN"]
    )
    assert lookup == {
        "SKU-A": {"domesticFreight": 3.5, "internationalFreight": 8.25},
        "SKU-B": {"domesticFreight": 0.0, "internationalFreight": None},
    }


def test_backfill_freight_dry_run_apply_idempotent_and_preserves_other_fields(db_session):
    asset = _create_selection_asset(
        db_session, asset_id="asset-backfill", sku=REPORTED_SKU, offer_id="706550827729"
    )
    asset.domestic_freight_cny = Decimal("5.0")
    asset.freight_cny = Decimal("7.023")
    _create_product(
        db_session,
        id="prod-backfill",
        sku=REPORTED_SKU,
        price=59.06,
        oldPrice=76.78,
        sourcePrice=15.8,
        skus=[],
    )
    _create_product(
        db_session,
        id="prod-partial",
        sku=REPORTED_SKU,
        price=59.06,
        oldPrice=76.78,
        sourcePrice=15.8,
        skus=[],
        domesticFreight=11.11,
    )
    _create_product(
        db_session,
        id="prod-no-asset",
        sku="NO-ASSET-BACKFILL",
        price=10.5,
        oldPrice=13.65,
        sourcePrice=2.5,
        skus=[],
    )
    db_session.commit()

    dry = backfill_freight.backfill_product_freight(db_session, "prod-backfill", dry_run=True)
    assert dry["status"] == "would_update"
    assert dry["wouldUpdate"] is True
    assert dry["changes"] == {"domesticFreight": 5.0, "internationalFreight": 7.023}
    after_dry = catalog_service.find_by_id(db_session, "prod-backfill")
    assert after_dry["domesticFreight"] is None
    assert after_dry["internationalFreight"] is None

    applied = backfill_freight.backfill_product_freight(db_session, "prod-backfill", dry_run=False)
    assert applied["status"] == "updated"
    assert applied["updated"] is True
    db_session.commit()
    stored = catalog_service.find_by_id(db_session, "prod-backfill")
    assert stored["domesticFreight"] == 5.0
    assert stored["internationalFreight"] == 7.023
    # 其他字段保持不变（价格/划线价/货源价/SKU）
    assert stored["price"] == 59.06
    assert stored["oldPrice"] == 76.78
    assert stored["sourcePrice"] == 15.8
    assert stored["skus"] == []

    again = backfill_freight.backfill_product_freight(db_session, "prod-backfill", dry_run=False)
    assert again["status"] == "unchanged"
    assert again["changes"] == {}
    assert again["updated"] is False

    partial = backfill_freight.backfill_product_freight(db_session, "prod-partial", dry_run=False)
    assert partial["changes"] == {"internationalFreight": 7.023}
    partial_stored = catalog_service.find_by_id(db_session, "prod-partial")
    assert partial_stored["domesticFreight"] == 11.11
    assert partial_stored["internationalFreight"] == 7.023

    no_asset = backfill_freight.backfill_product_freight(db_session, "prod-no-asset", dry_run=False)
    assert no_asset["status"] == "skipped_no_asset"
    assert no_asset["updated"] is False

    all_results = backfill_freight.backfill_all(db_session, dry_run=True)
    assert len(all_results) == 3
    assert {item["productId"] for item in all_results} == {
        "prod-backfill", "prod-partial", "prod-no-asset",
    }


def test_create_product_defaults_and_update_allow_freight_fields(db_session):
    product = catalog_service.create_product(
        db_session,
        {
            "id": "prod-defaults",
            "title": "默认值商品",
            "sku": "DEFAULT-SKU",
            "price": 59.06,
            "oldPrice": 76.78,
        },
    )
    db_session.flush()
    assert product["domesticFreight"] is None
    assert product["internationalFreight"] is None

    updated = catalog_service.update_product(
        db_session,
        "prod-defaults",
        {"domesticFreight": 4.5, "internationalFreight": 6.25, "price": 59.06},
    )
    assert updated["domesticFreight"] == 4.5
    assert updated["internationalFreight"] == 6.25
