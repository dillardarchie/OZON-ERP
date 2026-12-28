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


_NAV_ERROR = "Page.title: Execution context was destroyed, most likely because of a navigation"


class _FlakyPage(_FakePage):
    """按调用次序注入导航异常的可编排页面：plan 中 "error" 表示该次调用抛异常。"""

    def __init__(
        self,
        *,
        title_plan=None,
        widget_plan=None,
        body_plan=None,
        parse_plan=None,
        error_message=_NAV_ERROR,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._error_message = error_message
        self._plans = {
            "title": list(title_plan or []),
            "widget": list(widget_plan or []),
            "body": list(body_plan or []),
            "parse": list(parse_plan or []),
        }
        self._counts = {"title": 0, "widget": 0, "body": 0, "parse": 0}
        self.title_calls = 0
        self.widget_calls = 0
        self.body_calls = 0
        self.parse_calls = 0

    def _consume(self, kind):
        index = self._counts[kind]
        self._counts[kind] += 1
        plan = self._plans[kind]
        if index < len(plan) and plan[index] == "error":
            raise RuntimeError(self._error_message)

    def title(self):
        self.title_calls += 1
        self._consume("title")
        return self._title

    def evaluate(self, script):
        if "(async () =>" in script:
            self.parse_calls += 1
            self._consume("parse")
        elif "innerText" in script:
            self.body_calls += 1
            self._consume("body")
        elif "querySelectorAll" in script:
            self.widget_calls += 1
            self._consume("widget")
        return super().evaluate(script)


class _UrlFlakyPage(_FlakyPage):
    """第一次读取 page.url 时抛导航异常，之后恢复。"""

    @property
    def url(self):
        calls = getattr(self, "_url_calls", 0) + 1
        self._url_calls = calls
        if calls == 1:
            raise RuntimeError(_NAV_ERROR)
        return self._url_value

    @url.setter
    def url(self, value):
        self._url_value = value


@pytest.mark.parametrize(
    "url, title, widget_count, body_text_length, blocked",
    [
        ("https://www.ozon.ru/product/338745587/?__rr=1", "Antibot Challenge Page", 0, 0, True),
        ("https://www.ozon.ru/product/338745587/", "Antibot Challenge Page", 12, 300, True),
        ("https://www.ozon.ru/antibot/challenge", "", 10, 200, True),
        ("https://www.ozon.ru/challenge/captcha?__rr=1", "", 10, 200, True),
        ("https://www.ozon.ru/product/338745587/", "Antibot Challenge Page", 0, 0, True),
        ("https://www.ozon.ru/product/338745587/", "Доступ ограничен", 12, 300, True),
        ("https://www.ozon.ru/product/338745587/", "Шарики Ньютона", 0, 0, True),
        ("https://www.ozon.ru/product/338745587/", "Шарики Ньютона", 0, 40, False),
        ("https://www.ozon.ru/product/338745587/", "Шарики Ньютона", 12, 0, False),
        ("https://www.ozon.ru/product/338745587/", "Шарики Ньютона", 12, 300, False),
        # 正常 PDP 保留 ?__rr=1&abt_att=1 查询串不是挑战页（与 v1.6.2 巡查同类回归）。
        (
            "https://www.ozon.ru/product/6304457672/?__rr=1&abt_att=1",
            "Силиконовая форма для льда купить на OZON",
            23,
            1166,
            False,
        ),
        (
            "https://www.ozon.ru/product/6304457672/?__rr=1&abt_att=1&sh=DWodyVb5fA",
            "Силиконовая форма для льда купить на OZON",
            0,
            120,
            False,
        ),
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


def test_batch_fetch_success_when_pdp_url_keeps_rr_query(monkeypatch, caplog):
    """Camoufox 过盾后正常 PDP 仍保留 ?__rr=1&abt_att=1，补全不得误判为 blocked。"""
    page = _FakePage(
        url="https://www.ozon.ru/product/6304457672/?__rr=1&abt_att=1&sh=DWodyVb5fA",
        title="Силиконовая универсальная форма для льда купить на OZON",
        widget_count=23,
        body_text_length=1166,
        parsed={
            "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
            "videos": ["https://cdn.example/v1.mp4"],
            "description": "Описание товара",
            "tags": ["форма", "лёд"],
            "characteristics": [{"title": "Материал", "value": "Силикон"}],
            "hasDetailContent": True,
        },
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.INFO, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["6304457672"], timeout_sec=5)

    item = results["6304457672"]
    assert item["status"] == "success"
    assert "error" not in item
    assert item["images"] == ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"]
    assert item["description"] == "Описание товара"
    assert any("(async () =>" in script for script in page.evaluate_calls)
    assert any(
        rec.levelno == logging.INFO
        and "6304457672" in rec.getMessage()
        and "全量补全成功" in rec.getMessage()
        for rec in caplog.records
    )
    assert not any("status=blocked" in rec.getMessage() for rec in caplog.records)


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


_SUCCESS_PARSED = {
    "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
    "videos": ["https://cdn.example/v1.mp4"],
    "description": "Описание товара",
    "tags": ["ньютона", "игрушка"],
    "characteristics": [{"title": "Материал", "value": "Металл"}],
    "hasDetailContent": True,
}

_PARTIAL_PARSED = {
    "images": [],
    "videos": [],
    "description": "",
    "tags": [],
    "characteristics": [],
    "hasDetailContent": False,
}

_EXPECTED_ENRICHMENT_KEYS = {
    "sku",
    "status",
    "images",
    "videos",
    "videoCovers",
    "title",
    "roofTitle",
    "categoryPath",
    "description",
    "tags",
    "characteristics",
}


@pytest.mark.parametrize(
    "message",
    [
        "Page.title: Execution context was destroyed, most likely because of a navigation",
        "Page.evaluate: Execution context was destroyed, most likely because of a navigation",
        "Page.title: Target closed",
        "Target page, context or browser has been closed",
        "Frame was detached",
        "Cannot find context with specified id",
        'Navigation to "https://a/" is interrupted by another navigation to "https://b/"',
        "Unable to retrieve content because the page is navigating and changing the content.",
        "Page.goto: net::ERR_ABORTED at https://www.ozon.ru/product/5035374931/",
    ],
)
def test_is_navigation_error_detects_playwright_navigation_messages(message):
    assert ozon_enricher._is_navigation_error(RuntimeError(message))


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("Page.goto: Timeout 35000ms exceeded."),
        RuntimeError("Expecting value: line 1 column 1 (char 0)"),
        None,
    ],
)
def test_is_navigation_error_ignores_unrelated_errors(exc):
    assert not ozon_enricher._is_navigation_error(exc)


def test_title_navigation_error_during_poll_recovers_to_success(monkeypatch, caplog):
    """等待循环第一次 page.title() 抛 Execution context destroyed，恢复后应 success 而非 failed。"""
    page = _FlakyPage(
        title_plan=["error"],
        title="Шарики Ньютона",
        widget_count=12,
        body_text_length=500,
        parsed=_SUCCESS_PARSED,
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.INFO, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    item = results["5035374931"]
    assert item["status"] == "success"
    assert "error" not in item
    assert item["images"] == _SUCCESS_PARSED["images"]
    # 第一次 title 抛错后继续轮询：轮询第二次 + 最终状态读取各成功一次
    assert page.title_calls >= 3
    records = [rec for rec in caplog.records if rec.name == "erp.ozon_enricher"]
    assert not any("status=failed" in rec.getMessage() for rec in records)


def test_url_navigation_error_during_poll_recovers_to_success(monkeypatch):
    page = _UrlFlakyPage(
        title="Шарики Ньютона",
        widget_count=12,
        body_text_length=500,
        parsed=_SUCCESS_PARSED,
    )
    _install_fake_camoufox(monkeypatch, page)

    results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    assert results["5035374931"]["status"] == "success"
    assert page._url_calls >= 2


def test_widget_and_body_navigation_errors_recover_to_success(monkeypatch):
    page = _FlakyPage(
        widget_plan=["error"],
        body_plan=["error"],
        title="Шарики Ньютона",
        widget_count=12,
        body_text_length=500,
        parsed=_SUCCESS_PARSED,
    )
    _install_fake_camoufox(monkeypatch, page)

    results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    item = results["5035374931"]
    assert item["status"] == "success"
    assert page.widget_calls == 2
    assert page.body_calls == 2


def test_parse_evaluate_navigation_error_retries_and_succeeds(monkeypatch):
    page = _FlakyPage(
        parse_plan=["error"],
        title="Шарики Ньютона",
        widget_count=12,
        body_text_length=500,
        parsed=_SUCCESS_PARSED,
    )
    _install_fake_camoufox(monkeypatch, page)

    results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    assert results["5035374931"]["status"] == "success"
    assert page.parse_calls == 2


def test_final_state_read_navigation_error_retries_and_recovers(monkeypatch):
    page = _FlakyPage(
        # 第 1 次 title 为等待循环成功读取；第 2 次为最终状态读取抛导航异常；第 3 次重试恢复
        title_plan=["ok", "error", "ok"],
        title="Шарики Ньютона",
        widget_count=12,
        body_text_length=500,
        parsed=_SUCCESS_PARSED,
    )
    _install_fake_camoufox(monkeypatch, page)

    results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    assert results["5035374931"]["status"] == "success"
    assert page.title_calls == 3


def test_navigation_error_recovers_to_blocked_challenge(monkeypatch, caplog):
    page = _FlakyPage(
        title_plan=["error"],
        url="https://www.ozon.ru/product/5035374931/?__rr=1",
        title="Antibot Challenge Page",
        widget_count=0,
        body_text_length=0,
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.INFO, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    item = results["5035374931"]
    assert item["status"] == "blocked"
    assert "反爬挑战页拦截" in item["error"]
    assert page.parse_calls == 0
    assert any(
        rec.levelno == logging.WARNING
        and "5035374931" in rec.getMessage()
        and "status=blocked" in rec.getMessage()
        for rec in caplog.records
    )


def test_navigation_error_recovers_to_partial(monkeypatch, caplog):
    page = _FlakyPage(
        title_plan=["error"],
        title="Шарики Ньютона",
        widget_count=1,
        body_text_length=120,
        parsed=_PARTIAL_PARSED,
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.INFO, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    item = results["5035374931"]
    assert item["status"] == "partial"
    assert item["error"] == "补全不完整，缺少：图片、描述/标签/属性"
    assert any(
        rec.levelno == logging.WARNING
        and "5035374931" in rec.getMessage()
        and "status=partial" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.parametrize(
    "plan",
    [
        {"title_plan": ["error"] * 40},
        {"body_plan": ["error"] * 40},
    ],
)
def test_final_state_read_still_failing_returns_readable_error(monkeypatch, caplog, plan):
    page = _FlakyPage(
        title="Шарики Ньютона",
        widget_count=12,
        body_text_length=500,
        parsed=_SUCCESS_PARSED,
        **plan,
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.INFO, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    item = results["5035374931"]
    assert item["status"] == "failed"
    assert item["error"] == "Ozon 商品页跳转/导航异常，页面内容读取失败，请稍后重试"
    assert "Execution context" not in item["error"]
    assert "Page.title" not in item["error"]
    assert _EXPECTED_ENRICHMENT_KEYS <= set(item)
    assert item["images"] == []
    assert page.parse_calls == 0

    warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING and rec.name == "erp.ozon_enricher"
    ]
    assert any("status=failed" in msg and "5035374931" in msg for msg in warnings)
    # 技术细节保留在 warning 日志中，便于排查
    assert any("Execution context was destroyed" in msg for msg in warnings)


def test_fetch_product_full_detail_returns_readable_error_on_navigation_failure(monkeypatch):
    page = _FlakyPage(
        title_plan=["error"] * 40,
        title="Шарики Ньютона",
        widget_count=12,
        body_text_length=500,
        parsed=_SUCCESS_PARSED,
    )
    _install_fake_camoufox(monkeypatch, page)

    item = ozon_enricher.fetch_product_full_detail("5035374931", timeout_sec=5)

    assert item["status"] == "failed"
    assert item["error"] == "Ozon 商品页跳转/导航异常，页面内容读取失败，请稍后重试"
    assert _EXPECTED_ENRICHMENT_KEYS <= set(item)


def test_final_state_read_failure_with_challenge_url_returns_blocked(monkeypatch, caplog):
    page = _FlakyPage(
        title_plan=["error"] * 40,
        url="https://www.ozon.ru/antibot/challenge?__rr=1",
        title="Antibot Challenge Page",
        widget_count=12,
        body_text_length=500,
        parsed=_SUCCESS_PARSED,
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.WARNING, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    item = results["5035374931"]
    assert item["status"] == "blocked"
    assert item["error"] == "Ozon 反爬挑战页拦截（页面重定向至验证地址）"
    assert any(
        rec.levelno == logging.WARNING
        and "status=blocked" in rec.getMessage()
        and "5035374931" in rec.getMessage()
        for rec in caplog.records
    )


def test_final_state_read_failure_with_normal_pdp_rr_url_is_failed_not_blocked(monkeypatch, caplog):
    """最终状态读取持续失败时，正常 PDP 的 ?__rr=1&abt_att=1 不能兜底判成 blocked。"""
    page = _FlakyPage(
        title_plan=["error"] * 40,
        url="https://www.ozon.ru/product/5035374931/?__rr=1&abt_att=1",
        title="Шарики Ньютона",
        widget_count=12,
        body_text_length=500,
        parsed=_SUCCESS_PARSED,
    )
    _install_fake_camoufox(monkeypatch, page)

    with caplog.at_level(logging.WARNING, logger="erp.ozon_enricher"):
        results = ozon_enricher.batch_fetch_product_details(["5035374931"], timeout_sec=5)

    item = results["5035374931"]
    assert item["status"] == "failed"
    assert item["error"] == "Ozon 商品页跳转/导航异常，页面内容读取失败，请稍后重试"
    assert "反爬挑战页拦截" not in item["error"]
    assert page.parse_calls == 0
    assert not any("status=blocked" in rec.getMessage() for rec in caplog.records)
