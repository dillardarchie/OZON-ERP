"""WS3 后端支撑：count-by-filter / overview / 列表排序（sortBy/sortDir）。

覆盖方案 v2 M8：
- count-by-filter 除 status 外筛选全生效（含 keyword），与 /stats 不传筛选等价；
- overview 口径：onsale / lowScore（官方分<60 且 content_groups 非空）/ addedThisMonth；
- 排序白名单 stock/content_score/listed_at + 非法值 422，默认仍 updated_at desc。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from erp.modules.online_products import service
from erp.modules.online_products.models import OnlineProduct


def _seed(db_session):
    rows = [
        OnlineProduct(sku="S1", title="红色耳机", grp="3C", store="AI-18", store_id=1,
                      status="onsale", stock=5, content_score=42.5,
                      content_groups={"groups": [{"key": "media", "rating": 40.0}]}, ozon_product_id="101",
                      ozon_offer_id="OFF-1", time="2026-12-01 10:00:00"),
        OnlineProduct(sku="S2", title="蓝色耳机", grp="3C", store="AI-18", store_id=1,
                      status="onsale", stock=50, content_score=88.0,
                      content_groups={"groups": [{}]}, ozon_product_id="102",
                      ozon_offer_id="OFF-2", time="2026-12-10 10:00:00"),
        OnlineProduct(sku="S3", title="无评级鼠标", grp="家居", store="AI-19", store_id=2,
                      status="rejected", stock=0, content_score=None,
                      content_groups=None, ozon_product_id="103",
                      ozon_offer_id="OFF-3", time="2026-11-20 10:00:00"),
        OnlineProduct(sku="S4", title="低分键盘", grp="3C", store="AI-19", store_id=2,
                      status="offline", stock=99, content_score=30.0,
                      content_groups=None, ozon_product_id="104",
                      ozon_offer_id="OFF-4", time="2026-12-15 10:00:00"),
    ]
    # created_at 显式定值，让 addedThisMonth / listed_at 排序可预测。
    now = datetime.now()
    rows[0].created_at = now.replace(day=2)
    rows[1].created_at = now.replace(day=20)
    previous_month = now.replace(day=1) - timedelta(days=1)
    rows[2].created_at = previous_month.replace(day=20)
    rows[3].created_at = now.replace(day=15)
    db_session.add_all(rows)
    db_session.commit()
    return rows


def test_count_by_filter_no_filter_matches_stats(api_client, db_session):
    _seed(db_session)
    stats = api_client.get("/api/online-products/stats").json()
    counts = api_client.get("/api/online-products/count-by-filter").json()
    assert counts["stats"] == stats["stats"]
    assert counts["total"] == stats["total"] == 4
    assert counts["filteredTotal"] == 4
    assert counts["appliedFilters"] == {}
    assert counts["stats"]["onsale"] == 2
    assert counts["stats"]["rejected"] == 1
    assert counts["stats"]["offline"] == 1
    assert counts["stats"]["archived"] == 0


def test_count_by_filter_applies_other_filters(api_client, db_session):
    _seed(db_session)
    # keyword 生效：只剩两台耳机（status 分桶仍按 onsale=2）
    by_keyword = api_client.get("/api/online-products/count-by-filter", params={"keyword": "耳机"}).json()
    assert by_keyword["total"] == 2
    assert by_keyword["stats"]["onsale"] == 2
    assert by_keyword["stats"]["rejected"] == 0
    assert by_keyword["appliedFilters"] == {"keyword": "耳机"}

    # group 生效
    by_group = api_client.get("/api/online-products/count-by-filter", params={"group": "3C"}).json()
    assert by_group["total"] == 3
    assert by_group["stats"] == {
        "onsale": 2, "ready": 0, "reviewing": 0, "error": 0,
        "rejected": 0, "offline": 1, "archived": 0, "not_updated": 0,
        "needs_fix": 0, "stale": 3,
    }

    # store 生效
    by_store = api_client.get("/api/online-products/count-by-filter", params={"store": "AI-19"}).json()
    assert by_store["total"] == 2
    assert by_store["stats"]["rejected"] == 1 and by_store["stats"]["offline"] == 1

    # status 参数不参与分桶：传 status=onsale 仍返回全部分桶（全部页签口径）
    with_status = api_client.get("/api/online-products/count-by-filter", params={"status": "onsale"}).json()
    assert with_status["total"] == 4


def test_overview口径(api_client, db_session):
    _seed(db_session)
    body = api_client.get("/api/online-products/overview").json()
    assert body["onsale"] == 2
    # lowScore 真实口径：官方分<60 且 content_groups 含真实 groups → 仅 S1；
    # S2 无真实 groups、S3 无分、S4 groups=None 均不计（见 _has_official_groups）。
    assert body["lowScore"] == 1
    assert body["lowScoreThreshold"] == 60.0
    # 本月新增：S1/S2/S4 在当月，S3 在上月（1月→2月衔接，见 _seed）
    assert body["addedThisMonth"] == 3
    assert body["pendingOptimize"] == 0


def test_list_sort_by_stock_and_content_score(api_client, db_session):
    _seed(db_session)
    asc = api_client.get("/api/online-products", params={"sortBy": "stock", "sortDir": "asc", "pageSize": 10}).json()
    assert [r["stock"] for r in asc["list"]] == [0, 5, 50, 99]
    desc = api_client.get("/api/online-products", params={"sortBy": "total_stock", "sortDir": "desc", "pageSize": 10}).json()
    assert [r["stock"] for r in desc["list"]] == [99, 50, 5, 0]

    by_rating = api_client.get("/api/online-products", params={"sortBy": "content_rating", "sortDir": "desc", "pageSize": 10}).json()
    # 无官方分排最后（SQLite NULL 排序语义：desc 时 NULL 在后）
    assert [r["contentScore"] for r in by_rating["list"][:3]] == [88.0, 42.5, 30.0]
    assert by_rating["list"][-1]["contentScore"] is None

    by_listed = api_client.get("/api/online-products", params={"sortBy": "listed_at", "sortDir": "asc", "pageSize": 10}).json()
    assert [r["sku"] for r in by_listed["list"]][:1] == ["S3"]


def test_list_sort_invalid_returns_422(api_client, db_session):
    _seed(db_session)
    assert api_client.get("/api/online-products", params={"sortBy": "price"}).status_code == 422
    assert api_client.get("/api/online-products", params={"sortDir": "sideways"}).status_code == 422


def test_list_default_sort_unchanged(api_client, db_session):
    _seed(db_session)
    body = api_client.get("/api/online-products", params={"pageSize": 10}).json()
    assert body["total"] == 4
    assert set(body) == {"list", "total", "page", "pageSize"}


def test_service_count_by_filter_direct(db_session):
    _seed(db_session)
    result = service.get_count_by_filter(db_session, keyword="耳机")
    assert result["total"] == 2 and result["stats"]["onsale"] == 2


def test_content_rating_filter_buckets_and_count_and_nulls_last(api_client, db_session):
    _seed(db_session)
    # 全量服务端筛选：low<50 / mid 50-79 / high>=80 / unrated NULL
    low = api_client.get("/api/online-products", params={"rating": "low", "pageSize": 10}).json()
    assert low["total"] == 2
    assert sorted(row["contentScore"] for row in low["list"]) == [30.0, 42.5]
    high = api_client.get("/api/online-products", params={"rating": "high", "pageSize": 10}).json()
    assert high["total"] == 1 and high["list"][0]["contentScore"] == 88.0
    unrated = api_client.get("/api/online-products", params={"rating": "unrated", "pageSize": 10}).json()
    assert unrated["total"] == 1 and unrated["list"][0]["sku"] == "S3"
    mid = api_client.get("/api/online-products", params={"rating": "mid", "pageSize": 10}).json()
    assert mid["total"] == 0 and mid["list"] == []

    # 分页后仍计数一致（不是只过滤当前页）
    page = api_client.get("/api/online-products", params={"rating": "low", "page": 2, "pageSize": 1}).json()
    assert page["total"] == 2 and len(page["list"]) == 1

    counts = api_client.get("/api/online-products/count-by-filter", params={"rating": "low"}).json()
    assert counts["total"] == 2 and counts["filteredTotal"] == 2
    assert counts["stats"]["onsale"] == 1 and counts["stats"]["offline"] == 1
    assert counts["appliedFilters"]["rating"] == "low"

    # 评分升序/降序未评分均排最后（PostgreSQL NULLS LAST 语义）
    asc = api_client.get("/api/online-products", params={"sortBy": "content_score", "sortDir": "asc", "pageSize": 10}).json()
    assert [row["contentScore"] for row in asc["list"]] == [30.0, 42.5, 88.0, None]
    desc = api_client.get("/api/online-products", params={"sortBy": "content_score", "sortDir": "desc", "pageSize": 10}).json()
    assert [row["contentScore"] for row in desc["list"]] == [88.0, 42.5, 30.0, None]
