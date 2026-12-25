"""智选导入采集箱补全拦截回归测试（P0）。

覆盖：
1. 异步导入（submit_assets_to_catalog）在补全 partial / empty / failed / no_browser /
   blocked / 抛异常时：converted=0, skipped=1，不创建商品，资产标记 failed 并写入具体原因，
   job result 含 skippedProducts 明细；
2. 完整补全结果正常创建商品（多图、描述、标签、属性 4191/23171），catalog_status='ozon'；
3. 已存在残缺商品（同 id_5e6a60fc2d 形态）重新导入成功 → _merge_existing 原地补齐；
   重试补全失败 → 不删除/不破坏已有商品，保留已导入状态并记录失败原因；
4. assets_publish 不传 enriched_by_sku（None）且 enrich=False 保持旧行为不变。

全部使用内存 SQLite + mock 补全引擎，不访问外网/主库。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from erp.modules.catalog import service as catalog_service
from erp.modules.catalog.models import Product
from erp.modules.selection import service as selection_service
from erp.modules.selection.models import SelectionAsset
from tests.test_attribute_status import (
    _create_selection_asset,
    _enriched_payload,
    _forbid_network,
)
from tests.test_publish_attributes_pipeline import (
    DESC_CAT_ID,
    REAL_DESCRIPTION,
    TYPE_ID,
    _create_product,
    _seed_category,
)

COMPLETE_SKU = "5068825422"


class _SyncJobs:
    """同步执行 worker 的假 JobStore，避免测试写入 data/jobs.json。"""

    def __init__(self):
        self.results: dict[str, dict] = {}

    def submit(self, module, title, worker):
        job_id = f"job-test-{len(self.results) + 1}"

        def report_progress(completed, total, partial_result=None):
            return None

        self.results[job_id] = worker(report_progress)
        return {"id": job_id, "status": "completed"}

    def get(self, job_id):
        return {"id": job_id, "status": "completed", "result": self.results.get(job_id)}


def _run_submit(api_env, monkeypatch, asset_id, *, fetch_result=None, fetch_exc=None):
    """以同步 fake JobStore 跑一次 submit_assets_to_catalog，返回 (job result, calls)。"""
    calls = []

    def fake_batch(skus):
        calls.append(list(skus))
        if fetch_exc is not None:
            raise fetch_exc
        return fetch_result

    monkeypatch.setattr(
        "erp.shared.ozon_enricher.batch_fetch_product_details", fake_batch
    )
    jobs = _SyncJobs()
    monkeypatch.setattr("erp.core.jobs.jobs", jobs)
    submitted = selection_service.submit_assets_to_catalog([asset_id], enrich=True)
    assert submitted["jobId"] in jobs.results
    return jobs.results[submitted["jobId"]], calls


def _blocked_enrichment():
    return {
        "sku": COMPLETE_SKU,
        "status": "blocked",
        "error": "Ozon 反爬挑战页拦截（页面标题: Antibot Challenge Page）",
        "images": [],
        "videos": [],
        "description": "",
        "tags": [],
        "characteristics": [],
    }


@pytest.mark.parametrize(
    "enr, expected_status",
    [
        (
            {
                "status": "partial",
                "error": "补全不完整，缺少：图片、描述/标签/属性",
                "images": [],
                "description": "",
                "tags": [],
                "characteristics": [],
            },
            "partial",
        ),
        (
            {
                "status": "failed",
                "error": "Timeout 60000ms exceeded",
                "images": [],
                "description": "",
                "tags": [],
                "characteristics": [],
            },
            "failed",
        ),
        (
            {
                "status": "no_browser",
                "error": "未找到 Camoufox 执行文件，无法抓取买家详情",
                "images": [],
                "description": "",
                "tags": [],
                "characteristics": [],
            },
            "no_browser",
        ),
        (_blocked_enrichment(), "blocked"),
        # status=success 但缺详情 / 缺图片，同样视为补全未就绪
        (
            {
                "status": "success",
                "images": ["https://cdn.example/1.jpg"],
                "description": "",
                "tags": [],
                "characteristics": [],
            },
            "partial",
        ),
        (
            {
                "status": "success",
                "images": [],
                "description": "desc",
                "tags": ["#a"],
                "characteristics": [],
            },
            "partial",
        ),
        ({}, "empty"),
    ],
)
def test_submit_skips_incomplete_enrichment_without_creating_product(
    api_env, db_session, monkeypatch, enr, expected_status
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(db_session)
    db_session.commit()

    result, calls = _run_submit(
        api_env, monkeypatch, asset.id, fetch_result={COMPLETE_SKU: enr}
    )

    assert calls == [[COMPLETE_SKU]]
    assert result["converted"] == 0
    assert result["skipped"] == 1
    assert result["products"] == []
    assert len(result["skippedProducts"]) == 1
    detail = result["skippedProducts"][0]
    assert detail["assetId"] == asset.id
    assert detail["sku"] == COMPLETE_SKU
    assert detail["status"] == expected_status
    assert detail["reason"]
    if enr.get("error"):
        assert detail["reason"] == enr["error"]

    db_session.expire_all()
    stored_asset = db_session.get(SelectionAsset, asset.id)
    assert stored_asset.catalog_status == "failed"
    assert stored_asset.listing_fail_reason
    assert stored_asset.listing_fail_reason == detail["reason"]
    assert db_session.query(Product).count() == 0


def test_submit_skips_when_enricher_raises(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(db_session)
    db_session.commit()

    result, calls = _run_submit(
        api_env, monkeypatch, asset.id, fetch_exc=RuntimeError("camoufox boom")
    )

    assert calls == [[COMPLETE_SKU]]
    assert result["converted"] == 0
    assert result["skipped"] == 1
    assert result["products"] == []
    assert result["skippedProducts"] == [{
        "assetId": asset.id,
        "sku": COMPLETE_SKU,
        "status": "empty",
        "reason": "未获取到买家详情补全结果，留在资产库待重试",
    }]
    db_session.expire_all()
    stored_asset = db_session.get(SelectionAsset, asset.id)
    assert stored_asset.catalog_status == "failed"
    assert "未获取到买家详情补全结果" in stored_asset.listing_fail_reason
    assert db_session.query(Product).count() == 0


def test_submit_skips_when_enricher_returns_empty_mapping(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(db_session)
    db_session.commit()

    result, _calls = _run_submit(api_env, monkeypatch, asset.id, fetch_result={})

    assert result["converted"] == 0
    assert result["skipped"] == 1
    assert result["skippedProducts"][0]["status"] == "empty"
    assert result["skippedProducts"][0]["reason"] == "未获取到买家详情补全结果，留在资产库待重试"
    db_session.expire_all()
    stored_asset = db_session.get(SelectionAsset, asset.id)
    assert stored_asset.catalog_status == "failed"
    assert db_session.query(Product).count() == 0


def test_submit_with_real_enricher_navigation_failure_stays_readable(
    api_env, db_session, monkeypatch
):
    """真实补全引擎最终读取持续抛导航异常：外层导入不崩溃，用户原因不泄露 Playwright 英文异常。"""
    from tests.test_ozon_enricher_blocked import _FlakyPage, _install_fake_camoufox

    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(db_session)
    db_session.commit()

    page = _FlakyPage(
        title_plan=["error"] * 40,
        title="Антистресс игрушка EDC",
        widget_count=12,
        body_text_length=500,
        parsed={"images": [], "description": "", "tags": [], "characteristics": []},
    )
    _install_fake_camoufox(monkeypatch, page)
    jobs = _SyncJobs()
    monkeypatch.setattr("erp.core.jobs.jobs", jobs)

    submitted = selection_service.submit_assets_to_catalog([asset.id], enrich=True)
    result = jobs.results[submitted["jobId"]]

    assert result["converted"] == 0
    assert result["skipped"] == 1
    assert result["products"] == []
    detail = result["skippedProducts"][0]
    assert detail["assetId"] == asset.id
    assert detail["sku"] == COMPLETE_SKU
    assert detail["status"] == "failed"
    assert detail["reason"] == "Ozon 商品页跳转/导航异常，页面内容读取失败，请稍后重试"
    assert "Execution context" not in detail["reason"]
    assert "Page.title" not in detail["reason"]

    db_session.expire_all()
    stored_asset = db_session.get(SelectionAsset, asset.id)
    assert stored_asset.catalog_status == "failed"
    assert stored_asset.listing_fail_reason == detail["reason"]
    assert db_session.query(Product).count() == 0


def test_submit_complete_enrichment_creates_full_product(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(db_session)
    db_session.commit()

    enr = {
        **_enriched_payload(),
        "images": [
            "https://cdn.example/1.jpg",
            "https://cdn.example/2.jpg",
            "https://cdn.example/3.jpg",
        ],
        "tags": ["#edc", "антистресс"],
    }
    result, _calls = _run_submit(
        api_env, monkeypatch, asset.id, fetch_result={COMPLETE_SKU: enr}
    )

    assert result["converted"] == 1
    assert result["skipped"] == 0
    assert result["skippedProducts"] == []
    assert len(result["products"]) == 1
    item = result["products"][0]
    assert item["assetId"] == asset.id
    assert item["imagesCount"] == 3
    assert item["hasDescription"] is True

    db_session.expire_all()
    stored_asset = db_session.get(SelectionAsset, asset.id)
    assert stored_asset.catalog_status == "ozon"
    assert stored_asset.listing_fail_reason is None

    stored = catalog_service.find_by_id(db_session, item["productId"])
    assert stored["images"] == enr["images"]
    assert stored["detailImages"] == enr["images"][1:]
    assert stored["description"] == REAL_DESCRIPTION
    assert stored["hashtags"] == ["edc", "антистресс"]
    assert stored["tags"] == ["edc", "антистресс"]
    attr_ids = {attr.get("id") for attr in stored["attributes"]}
    assert {4191, 23171} <= attr_ids


def _seed_incomplete_legacy_product(db_session, asset):
    """构造与线上 id_5e6a60fc2d 同形态的残缺商品：1 张资产缩略图 + 空描述/标签/特征。"""
    return _create_product(
        db_session,
        id="id_5e6a60fc2d",
        sku="338745587",
        title="Шарики Ньютона (9 х 9 х 7,5 см)",
        originalUrl="https://www.ozon.ru/product/shary-nutona-338745587/",
        images=[asset.image_url],
        detailImages=[],
        description="",
        hashtags=[],
        tags=[],
        characteristics=[],
        attributes=[
            {
                "id": 9048,
                "name": "型号名称",
                "value": "AI-338745587",
                "values": [{"value": "AI-338745587"}],
            },
            {
                "id": 8229,
                "name": "类型",
                "dictionary_value_id": TYPE_ID,
                "values": [{"dictionary_value_id": TYPE_ID}],
            },
            {
                "id": 85,
                "name": "Бренд",
                "dictionary_value_id": 126745801,
                "values": [{"dictionary_value_id": 126745801}],
            },
            {
                "id": 4389,
                "name": "Страна-изготовитель",
                "dictionary_value_id": 90296,
                "values": [{"dictionary_value_id": 90296}],
            },
        ],
        category="测试源类目-属性状态",
        categoryPath="测试源类目-属性状态",
        descriptionCategoryId=DESC_CAT_ID,
        typeId=TYPE_ID,
    )


def _seed_legacy_asset(db_session):
    asset = _create_selection_asset(
        db_session, asset_id="asset-338745587", sku="338745587", offer_id="524597186205"
    )
    asset.catalog_status = "ozon"
    asset.listing_fail_reason = None
    db_session.flush()
    return asset


def test_reimport_repairs_existing_incomplete_product_in_place(
    api_env, db_session, monkeypatch
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _seed_legacy_asset(db_session)
    product = _seed_incomplete_legacy_product(db_session, asset)
    db_session.commit()
    assert len(product["images"]) == 1
    assert product["description"] == ""

    enr = {
        "status": "success",
        "title": "Шарики Ньютона (9 х 9 х 7,5 см)",
        "categoryPath": "测试源类目-属性状态",
        "images": [
            "https://cdn.example/gallery-1.jpg",
            "https://cdn.example/gallery-2.jpg",
            "https://cdn.example/gallery-3.jpg",
        ],
        "description": REAL_DESCRIPTION,
        "tags": ["#ньютона", "игрушка"],
        "characteristics": [{"title": "Материал", "value": "Металл"}],
    }
    result, _calls = _run_submit(
        api_env, monkeypatch, asset.id, fetch_result={"338745587": enr}
    )

    assert result["converted"] == 1
    assert result["skipped"] == 0
    assert result["products"][0]["productId"] == "id_5e6a60fc2d"
    assert result["products"][0]["imagesCount"] == 3
    assert result["products"][0]["hasDescription"] is True

    db_session.expire_all()
    stored_asset = db_session.get(SelectionAsset, asset.id)
    assert stored_asset.catalog_status == "ozon"
    assert stored_asset.listing_fail_reason is None

    stored = catalog_service.find_by_id(db_session, "id_5e6a60fc2d")
    assert stored["images"] == enr["images"]
    assert stored["detailImages"] == enr["images"][1:]
    assert stored["description"] == REAL_DESCRIPTION
    assert stored["hashtags"] == ["ньютона", "игрушка"]
    assert stored["tags"] == ["ньютона", "игрушка"]
    attr_ids = {attr.get("id") for attr in stored["attributes"]}
    assert {4191, 23171} <= attr_ids
    assert db_session.query(Product).count() == 1


def test_reimport_failure_keeps_existing_product_and_imported_status(
    api_env, db_session, monkeypatch
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _seed_legacy_asset(db_session)
    _seed_incomplete_legacy_product(db_session, asset)
    db_session.commit()
    before = catalog_service.find_by_id(db_session, "id_5e6a60fc2d")

    enr = {
        "status": "blocked",
        "error": "Ozon 反爬挑战页拦截（页面标题: Antibot Challenge Page）",
        "images": [],
        "description": "",
        "tags": [],
        "characteristics": [],
    }
    result, _calls = _run_submit(
        api_env, monkeypatch, asset.id, fetch_result={"338745587": enr}
    )

    assert result["converted"] == 0
    assert result["skipped"] == 1
    assert result["products"] == []
    detail = result["skippedProducts"][0]
    assert detail["assetId"] == asset.id
    assert detail["sku"] == "338745587"
    assert detail["status"] == "blocked"
    assert "已保留原采集箱商品" in detail["reason"]
    assert "反爬挑战页拦截" in detail["reason"]

    db_session.expire_all()
    stored_asset = db_session.get(SelectionAsset, asset.id)
    # 已有商品且已导入：不降级状态，只记录本次重试失败原因
    assert stored_asset.catalog_status == "ozon"
    assert "重新导入补全失败" in stored_asset.listing_fail_reason
    assert "反爬挑战页拦截" in stored_asset.listing_fail_reason

    # 已有商品不被删除/改坏
    after = catalog_service.find_by_id(db_session, "id_5e6a60fc2d")
    assert after["id"] == before["id"]
    assert after["images"] == before["images"] == [asset.image_url]
    assert after["description"] == ""
    assert after["hashtags"] == []
    assert after["attributes"] == before["attributes"]
    assert db_session.query(Product).count() == 1


def test_assets_to_catalog_mixed_batch_reports_skipped_details(
    api_env, db_session, monkeypatch
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    ok_asset = _create_selection_asset(db_session)
    blocked_asset = _create_selection_asset(
        db_session, asset_id="asset-blocked-2", sku="5068825429", offer_id="777000119"
    )
    db_session.commit()

    result = selection_service.assets_to_catalog(
        db_session,
        [ok_asset.id, blocked_asset.id],
        enrich=False,
        enriched_by_sku={
            COMPLETE_SKU: _enriched_payload(),
            "5068825429": _blocked_enrichment(),
        },
    )

    assert result["converted"] == 1
    assert result["skipped"] == 1
    assert result["products"][0]["assetId"] == ok_asset.id
    assert result["skippedProducts"] == [{
        "assetId": blocked_asset.id,
        "sku": "5068825429",
        "status": "blocked",
        "reason": "Ozon 反爬挑战页拦截（页面标题: Antibot Challenge Page）",
    }]
    db_session.expire_all()
    assert db_session.get(SelectionAsset, ok_asset.id).catalog_status == "ozon"
    blocked_stored = db_session.get(SelectionAsset, blocked_asset.id)
    assert blocked_stored.catalog_status == "failed"
    assert "反爬挑战页拦截" in blocked_stored.listing_fail_reason
    assert db_session.query(Product).count() == 1


def test_assets_publish_without_enriched_by_sku_keeps_legacy_behavior(
    api_env, db_session, monkeypatch
):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(
        db_session, asset_id="asset-publish-legacy", sku="5068825425", offer_id="777000115"
    )
    db_session.commit()

    def fail_if_called(skus):
        raise AssertionError("assets_publish 默认路径不应调用补全引擎")

    monkeypatch.setattr(
        "erp.shared.ozon_enricher.batch_fetch_product_details", fail_if_called
    )
    captured = []

    def fake_create_task(session, product_id, store_id, *args, **kwargs):
        captured.append(product_id)
        return SimpleNamespace(id=f"task-{len(captured)}"), None

    monkeypatch.setattr("erp.modules.publish.service.create_task", fake_create_task)

    result = selection_service.assets_publish(
        db_session,
        [asset.id],
        targets=[{"storeId": "store-1", "assetIds": [asset.id]}],
        mode="single",
    )

    assert result["converted"] == 1
    assert result["skipped"] == 0
    assert result["taskIds"] == ["task-1"]
    assert len(captured) == 1
    stored = catalog_service.find_by_id(db_session, captured[0])
    # 不传 enriched_by_sku（None）且 enrich=False：保持旧行为，用资产底稿兜底建草稿
    assert stored["images"] == [asset.image_url]
    assert stored["description"] == ""
    db_session.expire_all()
    stored_asset = db_session.get(SelectionAsset, asset.id)
    assert stored_asset.catalog_status == "ozon"
    assert stored_asset.listing_fail_reason is None
