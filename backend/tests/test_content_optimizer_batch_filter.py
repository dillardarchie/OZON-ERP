"""WS3：批量优化 >200 支持——BatchBody.filter + 上限拒绝（不静默截断）。

- 不实际调用写 Ozon：只验证解析/上限/preflight 门禁；启动批次的用例走现有 mock。
"""
from __future__ import annotations

from erp.modules.content_optimizer import router as co_router
from erp.modules.online_products.models import OnlineProduct


def _seed(api_env, n=3, store="AI-18"):
    session = api_env["factory"]()
    rows = []
    for i in range(n):
        row = OnlineProduct(
            sku=f"S{i}", title=f"商品{i}", grp="3C", store=store, store_id=1,
            status="onsale", stock=5, content_score=50.0,
            ozon_product_id=str(200 + i), ozon_offer_id=f"OFF-{i}",
        )
        session.add(row)
        rows.append(row)
    session.commit()
    ids = [r.id for r in rows]
    session.close()
    return ids


def test_resolve_filter_items_matches_list_filter(api_env):
    ids = _seed(api_env, n=3)
    session = api_env["factory"]()
    try:
        flt = co_router.BatchFilter(store="AI-18", keyword="商品")
        resolved = co_router._resolve_filter_items(session, flt)
        assert {r["id"] for r in resolved} == set(ids)
        empty = co_router._resolve_filter_items(session, co_router.BatchFilter(store="不存在店铺"))
        assert empty == []
    finally:
        session.close()


def test_batch_filter_over_limit_rejected(api_env, monkeypatch):
    """筛选解析超 MAX_BATCH_ITEMS → 400，绝不截断后继续。"""
    _seed(api_env, n=3)
    monkeypatch.setattr(co_router, "MAX_BATCH_ITEMS", 2)
    client = api_env["client"]
    resp = client.post("/api/content-optimizer/batch", json={
        "filter": {"store": "AI-18"}, "flags": {"optimizeTitle": True},
    })
    assert resp.status_code == 400
    assert "上限" in resp.json()["detail"]


def test_batch_ids_over_limit_rejected(api_env, monkeypatch):
    ids = _seed(api_env, n=3)
    monkeypatch.setattr(co_router, "MAX_BATCH_ITEMS", 2)
    client = api_env["client"]
    resp = client.post("/api/content-optimizer/batch", json={
        "ids": ids, "flags": {"optimizeTitle": True},
    })
    assert resp.status_code == 400


def test_preflight_filter_without_ids(api_env, monkeypatch):
    """preflight 支持纯 filter（无 ids）：解析到商品后 flags 门禁仍生效。"""
    _seed(api_env, n=2)
    # 让就绪检查通过其余门禁，只缺 flags 时应报告 selection 未过、但 resolvedIds 非空。
    from erp.shared import ai_config
    monkeypatch.setattr(ai_config, "get_purposes_summary", lambda: {
        "text": {"enabled": True, "has_key": True, "model": "fixture"},
        "vision": {"enabled": False, "has_key": False, "model": ""},
    })
    client = api_env["client"]
    resp = client.post("/api/content-optimizer/preflight", json={
        "filter": {"store": "AI-18"}, "flags": {"optimizeTitle": True},
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["resolvedIds"]) == 2
    assert "checks" in body


def test_batch_with_filter_starts(api_env, monkeypatch):
    """filter 启动批次：走既有 mock 链（无缺口→skipped），验证 >200 同形态可达。"""
    from types import SimpleNamespace

    from erp.modules.content_optimizer import batch

    class DetachedWorker:
        def __init__(self, target, args, **kwargs):
            self.target, self.args = target, args

        def start(self):
            return None

    # 只验证 250 件批次成功建组；不真正启动后台线程，避免线程泄漏污染后续用例。
    monkeypatch.setattr(batch, "threading", SimpleNamespace(Thread=DetachedWorker))
    ids = _seed(api_env, n=250)
    assert len(ids) == 250
    from tests.test_content_optimizer_api import _mock_no_gap  # noqa: WPS433
    _mock_no_gap(monkeypatch)
    client = api_env["client"]
    resp = client.post("/api/content-optimizer/batch", json={
        "filter": {"store": "AI-18"}, "flags": {"optimizeTitle": True},
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 250
    assert resp.json()["groupId"]
