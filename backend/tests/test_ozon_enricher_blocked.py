"""Ozon 补全引擎反爬挑战页识别与日志语义测试（P1）。

全部 mock Camoufox/page，不启动浏览器、不访问 Ozon。
"""
from __future__ import annotations

import json
import logging
import sys
import types
from types import SimpleNamespace

import pytest

from erp.shared import ozon_enricher


def _install_fake_camoufox(monkeypatch, page):
    class FakeCamoufox:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def new_page(self):
            return page

    fake_sync_api = types.ModuleType("camoufox.sync_api")
    fake_sync_api.Camoufox = FakeCamoufox
    fake_pkg = types.ModuleType("camoufox")
    fake_pkg.__path__ = []
    fake_pkg.DefaultAddons = SimpleNamespace(UBO="ubo")
    fake_pkg.sync_api = fake_sync_api
    monkeypatch.setitem(sys.modules, "camoufox", fake_pkg)
    monkeypatch.setitem(sys.modules, "camoufox.sync_api", fake_sync_api)
    monkeypatch.setattr(
        ozon_enricher, "_resolve_camoufox_executable", lambda: "C:/fake/camoufox.exe"
    )


class _FakePage:
    def __init__(
        self,
        *,
        url="https://www.ozon.ru/product/338745587/",
        title="",
        widget_count=0,
        body_text_length=0,
        parsed=None,
    ):
        self.url = url
        self._title = title
        self._widget_count = widget_count
        self._body_text_length = body_text_length
        self._parsed = parsed
        self.goto_calls: list[str] = []
        self.evaluate_calls: list[str] = []

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_calls.append(url)
        return None

    def wait_for_timeout(self, ms):
        return None

    def title(self):
        return self._title

    def evaluate(self, script):
        self.evaluate_calls.append(script)
        if "(async () =>" in script:
            return json.dumps(self._parsed or {})
        if "innerText" in script:
            return self._body_text_length
        if "querySelectorAll" in script:
            return self._widget_count
        return None


@pytest.mark.parametrize(
    "url, title, widget_count, body_text_length, blocked",
    [
        ("https://www.ozon.ru/product/338745587/?__rr=1", "Antibot Challenge Page", 0, 0, True),
        ("https://www.ozon.ru/product/338745587/", "Antibot Challenge Page", 12, 300, True),
        ("https://www.ozon.ru/antibot/challenge", "", 10, 200, True),
        ("https://www.ozon.ru/product/338745587/", "Antibot Challenge Page", 0, 0, True),
        ("https://www.ozon.ru/product/338745587/", "Шарики Ньютона", 0, 0, True),
        ("https://www.ozon.ru/product/338745587/", "Шарики Ньютона", 0, 40, False),
        ("https://www.ozon.ru/product/338745587/", "Шарики Ньютона", 12, 0, False),
        ("https://www.ozon.ru/product/338745587/", "Шарики Ньютона", 12, 300, False),
    ],
)
def test_detect_antibot_challenge(url, title, widget_count, body_text_length, blocked):
    reason = ozon_enricher._detect_antibot_challenge(
        url, title, widget_count, body_text_length
    )
    if blocked:
        assert reason
        assert "反爬挑战页拦截" in reason
    else:
        assert reason is None


def test_batch_fetch_returns_blocked_on_antibot_challenge(monkeypatch, caplog):
    page = _FakePage(
        url="https://www.ozon.ru/product/338745587/?__rr=1",
        title="Antibot Challenge Page",
        widget_count=0,
        body_text_length=0,
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.INFO, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["338745587"], timeout_sec=5)

    item = results["338745587"]
    assert item["status"] == "blocked"
    assert "反爬挑战页拦截" in item["error"]
    assert item["images"] == []
    assert item["description"] == ""
    assert item["tags"] == []
    # 拦截后不再执行解析脚本，避免把空页面误报为普通 partial
    assert not any("(async () =>" in script for script in page.evaluate_calls)
    records = [rec for rec in caplog.records if rec.name == "erp.ozon_enricher"]
    assert any(
        rec.levelno == logging.WARNING
        and "338745587" in rec.getMessage()
        and "status=blocked" in rec.getMessage()
        for rec in records
    )
    assert not any(
        rec.levelno == logging.INFO and "全量补全成功" in rec.getMessage()
        for rec in records
    )


def test_fetch_product_full_detail_propagates_blocked(monkeypatch, caplog):
    page = _FakePage(
        url="https://www.ozon.ru/product/338745587/",
        title="Antibot Challenge Page",
        widget_count=0,
        body_text_length=0,
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.WARNING, logger="erp.ozon_enricher"):
        item = ozon_enricher.fetch_product_full_detail("338745587", timeout_sec=5)

    assert item["status"] == "blocked"
    assert "反爬挑战页拦截" in item["error"]


def test_batch_fetch_partial_logs_warning_not_success(monkeypatch, caplog):
    page = _FakePage(
        url="https://www.ozon.ru/product/338745587/",
        title="Шарики Ньютона",
        widget_count=1,
        body_text_length=120,
        parsed={
            "images": [],
            "videos": [],
            "description": "",
            "tags": [],
            "characteristics": [],
            "hasDetailContent": False,
        },
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.INFO, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["338745587"], timeout_sec=5)

    item = results["338745587"]
    assert item["status"] == "partial"
    assert item["error"] == "补全不完整，缺少：图片、描述/标签/属性"
    records = [rec for rec in caplog.records if rec.name == "erp.ozon_enricher"]
    assert any(
        rec.levelno == logging.WARNING
        and "338745587" in rec.getMessage()
        and "status=partial" in rec.getMessage()
        for rec in records
    )
    assert not any(
        rec.levelno == logging.INFO and "全量补全成功" in rec.getMessage()
        for rec in records
    )


def test_batch_fetch_success_logs_info(monkeypatch, caplog):
    page = _FakePage(
        url="https://www.ozon.ru/product/338745587/",
        title="Шарики Ньютона",
        widget_count=12,
        body_text_length=500,
        parsed={
            "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
            "videos": ["https://cdn.example/v1.mp4"],
            "description": "Описание товара",
            "tags": ["ньютона", "игрушка"],
            "characteristics": [{"title": "Материал", "value": "Металл"}],
            "hasDetailContent": True,
        },
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.INFO, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["338745587"], timeout_sec=5)

    item = results["338745587"]
    assert item["status"] == "success"
    assert "error" not in item
    assert item["images"] == ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"]
    records = [rec for rec in caplog.records if rec.name == "erp.ozon_enricher"]
    assert any(
        rec.levelno == logging.INFO
        and "338745587" in rec.getMessage()
        and "全量补全成功" in rec.getMessage()
        for rec in records
    )
    assert not any(rec.levelno == logging.WARNING for rec in records)


def test_batch_fetch_no_browser_returns_error(monkeypatch, caplog):
    monkeypatch.setattr(ozon_enricher, "_resolve_camoufox_executable", lambda: None)

    with caplog.at_level(logging.WARNING, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["338745587"])

    item = results["338745587"]
    assert item["status"] == "no_browser"
    assert item["error"]
    assert item["images"] == []
    assert any(
        rec.levelno == logging.WARNING and rec.name == "erp.ozon_enricher"
        for rec in caplog.records
    )
