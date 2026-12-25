"""Orca 浏览器标签页桥接（browser_tab_bridge）单元测试。

全部 mock ``orca`` CLI 调用，不启动真实浏览器、不访问 Ozon。
"""
from __future__ import annotations

import json
import subprocess
import threading
import time

import pytest

from erp.shared import browser_tab_bridge as btb


# ---------------------------------------------------------------------------
# Fake Orca CLI
# ---------------------------------------------------------------------------
def _ok(result=None):
    return {"ok": True, "result": result if result is not None else {}}


def _err(code: str, message: str = ""):
    return {"ok": False, "error": {"code": code, "message": message or code}}


def _snap(
    href: str = "https://www.ozon.ru/product/6672026907/",
    title: str = "Товар купить на OZON",
    state_nodes: int = 82,
    body_len: int = 6000,
    captcha: bool = False,
    product: bool = True,
    ready: str = "complete",
    head: str = "body text",
):
    data = {
        "href": href,
        "title": title,
        "readyState": ready,
        "stateNodeCount": state_nodes,
        "bodyTextLength": body_len,
        "bodyTextHead": head,
        "captchaMarkers": captcha,
        "productMarkers": product,
    }
    return _ok({"result": json.dumps(data, ensure_ascii=False), "origin": href})


def _json_result(data):
    return _ok({"result": json.dumps(data, ensure_ascii=False), "origin": "https://www.ozon.ru/"})


PRODUCT_DATA = {
    "sku": "6672026907",
    "images": [
        "https://cdn1.ozone.ru/a.jpg",
        "https://cdn1.ozone.ru/a.jpg",
        "https://cdn1.ozone.ru/b.jpg",
    ],
    "videos": ["https://cdn1.ozone.ru/v.mp4"],
    "videoCovers": [],
    "title": "Test product",
    "roofTitle": "",
    "breadcrumbs": ["A", "B"],
    "categoryPath": "A > B",
    "description": "desc",
    "richAnnotation": "",
    "richAnnotationJson": None,
    "richContent": "",
    "tags": ["t1", "t2"],
    "characteristics": [{"title": "Материал", "value": "пластик"}],
    "price": {"cardPrice": "100"},
    "hasDetailContent": True,
}


class FakeOrca:
    """按命令名排队的假 CLI：``runner(args, timeout) -> (rc, stdout, stderr)``。"""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.queues: dict[str, list] = {}
        self.defaults = {
            "tab close": _ok({"closed": True}),
            "tab show": _ok({"tab": {"browserPageId": "page-1"}}),
            "tab list": _ok({"tabs": []}),
            "status": _ok(
                {"app": {"running": True}, "runtime": {"reachable": True, "runtimeId": "rid-1"}}
            ),
        }
        self._lock = threading.Lock()
        self._page_seq = 0
        self.last: dict[str, object] = {}

    def queue(self, key: str, *items):
        self.queues.setdefault(key, []).extend(items)
        return self

    def runner(self, args, timeout):
        key = " ".join(args[:2]) if args[0] == "tab" else args[0]
        with self._lock:
            self.calls.append(list(args))
            q = self.queues.get(key)
            if q:
                item = q.pop(0)
                self.last[key] = item
            else:
                item = self.last.get(key)
            if key == "tab create" and item is None:
                self._page_seq += 1
                item = _ok({"browserPageId": f"page-{self._page_seq}"})
        if item is None:
            item = self.defaults.get(key, _ok({}))
        if callable(item):
            item = item(args, timeout)
        if isinstance(item, Exception):
            raise item
        return 0, json.dumps(item, ensure_ascii=False), ""

    def calls_for(self, key: str) -> list[list[str]]:
        out = []
        for call in self.calls:
            cmd = " ".join(call[:2]) if call[0] == "tab" else call[0]
            if cmd == key:
                out.append(call)
        return out


def _bridge(fake: FakeOrca, **kwargs):
    defaults = dict(
        cli_path="C:/fake/orca.exe",
        worktree="path:C:/fake/repo",
        profile="default",
        poll_interval=0.0,
        ready_timeout=2.0,
        human_timeout=2.0,
        runner=fake.runner,
    )
    defaults.update(kwargs)
    return btb.OrcaTabBridge(**defaults)


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------
def test_validate_sku_and_build_product_url():
    assert btb.validate_sku(" 6672026907 ") == "6672026907"
    assert btb.build_product_url("338745587") == "https://www.ozon.ru/product/338745587/"
    for bad in ("", "abc", "123", "123456789012345678901", "6672026907/../x", "１２３４５６"):
        with pytest.raises(btb.TabBridgeError) as exc:
            btb.validate_sku(bad)
        assert exc.value.code == btb.ERR_INVALID_SKU


@pytest.mark.parametrize(
    "url",
    [
        "http://www.ozon.ru/product/6672026907/",
        "javascript:alert(1)",
        "file:///C:/Windows/win.ini",
        "https://evil.example.com/product/6672026907/",
        "https://www.ozon.ru/search/?text=abc",
        "https://www.ozon.ru/product/",
        "https://user@www.ozon.ru/product/6672026907/",
        "https://www.ozon.ru/product/not-a-sku/",
    ],
)
def test_validate_product_url_rejects_unsafe_or_non_product(url):
    with pytest.raises(btb.TabBridgeError) as exc:
        btb.validate_product_url(url)
    assert exc.value.code == btb.ERR_INVALID_URL


def test_validate_product_url_accepts_slug_and_numeric_forms():
    slug = "https://www.ozon.ru/product/detskiy-luk-rocco-6672026907/?sh=abc"
    assert btb.validate_product_url(slug) == slug
    assert btb.extract_sku_from_product_url(slug) == "6672026907"
    assert btb.extract_sku_from_product_url("https://www.ozon.ru/product/3626402666/") == "3626402666"


# ---------------------------------------------------------------------------
# 标签页生命周期
# ---------------------------------------------------------------------------
def test_open_product_tab_passes_worktree_profile_and_tracks_ownership():
    fake = FakeOrca()
    bridge = _bridge(fake)
    handle = bridge.open_product_tab("6672026907")
    assert handle.page_id == "page-1"
    assert handle.url == "https://www.ozon.ru/product/6672026907/"
    create = fake.calls_for("tab create")[0]
    assert "--worktree" in create and create[create.index("--worktree") + 1] == "path:C:/fake/repo"
    assert "--profile" in create and create[create.index("--profile") + 1] == "default"
    assert "--url" in create and create[create.index("--url") + 1] == "https://www.ozon.ru/product/6672026907/"
    assert bridge.owned_pages() == ["page-1"]


def test_open_product_tab_rejects_bad_url_without_calling_cli():
    fake = FakeOrca()
    bridge = _bridge(fake)
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.open_product_tab(url="https://evil.example.com/product/6672026907/")
    assert exc.value.code == btb.ERR_INVALID_URL
    assert fake.calls == []


def test_close_tab_refuses_unowned_user_tab():
    fake = FakeOrca()
    bridge = _bridge(fake)
    assert bridge.close_tab("user-lotmi-page") is False
    assert fake.calls_for("tab close") == []


def test_close_tab_treats_not_found_as_closed_and_retries_transient_failure():
    fake = FakeOrca()
    bridge = _bridge(fake)
    bridge._owned_pages.add("page-1")
    fake.queue("tab close", _err("browser_tab_not_found", "missing"))
    assert bridge.close_tab("page-1") is True
    assert len(fake.calls_for("tab close")) == 1

    fake2 = FakeOrca()
    bridge2 = _bridge(fake2)
    bridge2._owned_pages.add("page-2")
    fake2.queue("tab close", _err("internal_error", "boom"), _ok({"closed": True}))
    assert bridge2.close_tab("page-2") is True
    assert len(fake2.calls_for("tab close")) == 2

    fake3 = FakeOrca()
    bridge3 = _bridge(fake3)
    bridge3._owned_pages.add("page-3")
    fake3.queue("tab close", _err("internal_error", "boom"))
    assert bridge3.close_tab("page-3") is False
    assert len(fake3.calls_for("tab close")) == 2


# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------
def test_wait_until_ready_transitions_through_waiting_human():
    fake = FakeOrca()
    fake.queue(
        "eval",
        _snap(
            href="https://www.ozon.ru/product/6672026907/?__rr=1",
            title="Antibot Challenge Page",
            state_nodes=0,
            body_len=0,
            captcha=True,
            product=False,
            ready="complete",
        ),
        _snap(
            href="https://www.ozon.ru/product/6672026907/?__rr=1",
            title="Antibot Challenge Page",
            state_nodes=0,
            body_len=0,
            captcha=True,
            product=False,
        ),
        _snap(),
    )
    states: list[str] = []
    bridge = _bridge(fake, on_state=lambda state, snap: states.append(state.value))
    snapshot = bridge.wait_until_ready("page-1", expected_sku="6672026907")
    assert snapshot.state_node_count == 82
    assert states == ["opening", "waiting_human", "opening", "ready"]
    # 等待人工验证期间没有关闭/重建标签页
    assert fake.calls_for("tab close") == []
    assert fake.calls_for("tab create") == []


def test_wait_until_ready_captcha_timeout():
    fake = FakeOrca()
    fake.queue(
        "eval",
        _snap(
            href="https://www.ozon.ru/product/6672026907/?__rr=1",
            title="Antibot Challenge Page",
            state_nodes=0,
            body_len=0,
            captcha=True,
            product=False,
        ),
    )
    states: list[str] = []
    bridge = _bridge(
        fake, poll_interval=0.01, human_timeout=0.05, on_state=lambda state, snap: states.append(state.value)
    )
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.wait_until_ready("page-1", expected_sku="6672026907")
    assert exc.value.code == btb.ERR_CAPTCHA
    assert states[0] == "opening" and "waiting_human" in states and states[-1] == "timeout"


def test_wait_until_ready_retries_navigation_context_destroyed():
    fake = FakeOrca()
    nav_err = _err(
        "browser_eval_error",
        "Execution context was destroyed, most likely because of a navigation",
    )
    fake.queue("eval", nav_err, nav_err, _snap())
    states: list[str] = []
    bridge = _bridge(fake, on_state=lambda state, snap: states.append(state.value))
    snapshot = bridge.wait_until_ready("page-1", expected_sku="6672026907")
    assert snapshot.state_node_count == 82
    assert len(fake.calls_for("eval")) == 3
    assert states[-1] == "ready"


def test_wait_until_ready_persistent_navigation_error_fails_readable():
    fake = FakeOrca()
    fake.queue(
        "eval",
        _err("browser_eval_error", "Execution context was destroyed, most likely because of a navigation"),
    )
    bridge = _bridge(fake, poll_interval=0.0, max_transient_errors=3)
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.wait_until_ready("page-1", expected_sku="6672026907")
    assert exc.value.code == btb.ERR_NAVIGATION
    assert "页面导航持续中断" in exc.value.message
    assert len(fake.calls_for("eval")) == 4  # 初始 1 次 + 3 次重试后失败


def test_wait_until_ready_not_found_when_redirected_to_search():
    fake = FakeOrca()
    fake.queue(
        "eval",
        _snap(
            href="https://www.ozon.ru/search/?text=abc&product_id=3626402666",
            title="Водное оружие - купить на OZON",
            state_nodes=49,
            body_len=4800,
            product=False,
        ),
    )
    bridge = _bridge(fake)
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.wait_until_ready("page-1", expected_sku="3626402666")
    assert exc.value.code == btb.ERR_NOT_FOUND


def test_wait_until_ready_timeout_when_page_never_ready():
    fake = FakeOrca()
    fake.queue("eval", _snap(state_nodes=0, body_len=0, product=False, ready="loading"))
    bridge = _bridge(fake, poll_interval=0.01, ready_timeout=0.05, human_timeout=5.0)
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.wait_until_ready("page-1", expected_sku="6672026907")
    assert exc.value.code == btb.ERR_TIMEOUT


def test_wait_until_ready_cancel_event():
    fake = FakeOrca()
    fake.queue("eval", _snap())
    cancel = threading.Event()
    cancel.set()
    states: list[str] = []
    bridge = _bridge(fake, on_state=lambda state, snap: states.append(state.value))
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.wait_until_ready("page-1", expected_sku="6672026907", cancel_event=cancel)
    assert exc.value.code == btb.ERR_CANCELLED
    assert states == ["opening", "cancelled"]


def test_wait_until_ready_no_tab_raises_immediately():
    fake = FakeOrca()
    fake.queue("eval", _err("browser_tab_not_found", "Browser page x was not found"))
    states: list[str] = []
    bridge = _bridge(fake, on_state=lambda state, snap: states.append(state.value))
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.wait_until_ready("page-x", expected_sku="6672026907")
    assert exc.value.code == btb.ERR_NO_TAB
    assert states == ["opening", "failed"]


@pytest.mark.parametrize(
    "snapshot,expected",
    [
        (btb.TabSnapshot(url="https://www.ozon.ru/product/1/?__rr=1", title="x"), btb.PageVerdict.CHALLENGE),
        (btb.TabSnapshot(url="https://www.ozon.ru/product/1/", title="Antibot Challenge Page"), btb.PageVerdict.CHALLENGE),
        (btb.TabSnapshot(url="https://www.ozon.ru/product/1/", title="x", captcha_markers=True), btb.PageVerdict.CHALLENGE),
        (
            btb.TabSnapshot(
                url="https://www.ozon.ru/product/6672026907/",
                title="t",
                ready_state="complete",
                state_node_count=20,
                body_text_length=500,
                product_markers=True,
            ),
            btb.PageVerdict.READY_PRODUCT,
        ),
        (
            btb.TabSnapshot(
                url="https://www.ozon.ru/product/6672026907/",
                title="t",
                ready_state="complete",
                state_node_count=10,
                body_text_length=100,
            ),
            btb.PageVerdict.READY_PRODUCT,
        ),
        (
            btb.TabSnapshot(url="https://www.ozon.ru/search/?product_id=1", title="t", state_node_count=30, body_text_length=500),
            btb.PageVerdict.NOT_FOUND,
        ),
        (
            btb.TabSnapshot(url="https://www.ozon.ru/product/9999999999/", title="t", state_node_count=30, body_text_length=500),
            btb.PageVerdict.NOT_FOUND,
        ),
        (
            btb.TabSnapshot(url="https://www.ozon.ru/product/6672026907/", title="t", ready_state="loading", state_node_count=0, body_text_length=0),
            btb.PageVerdict.LOADING,
        ),
    ],
)
def test_classify_page(snapshot, expected):
    sku = "6672026907"
    assert btb.classify_page(snapshot, sku) is expected


# ---------------------------------------------------------------------------
# eval / 错误映射
# ---------------------------------------------------------------------------
def test_eval_json_parses_string_passes_object_and_rejects_bad_json():
    fake = FakeOrca()
    bridge = _bridge(fake)
    fake.queue("eval", _ok({"result": '{"a":1}'}))
    assert bridge.eval_json("page-1", "1") == {"a": 1}

    fake.queue("eval", _ok({"result": {"b": 2}}))
    assert bridge.eval_json("page-1", "1") == {"b": 2}

    fake.queue("eval", _ok({"result": "not-json"}))
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.eval_json("page-1", "1")
    assert exc.value.code == btb.ERR_EVAL


def test_cli_unavailable_mapping():
    fake = FakeOrca()
    fake.queue("tab list", _err("runtime_unavailable", "Could not read Orca runtime metadata at ..."))
    bridge = _bridge(fake)
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.list_tabs()
    assert exc.value.code == btb.ERR_CLI_UNAVAILABLE
    assert "Orca runtime" in exc.value.message

    fake.queue("eval", FileNotFoundError("no orca"))
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.eval_raw("page-1", "1")
    assert exc.value.code == btb.ERR_CLI_UNAVAILABLE

    fake.queue("eval", subprocess.TimeoutExpired(cmd="orca", timeout=1))
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.eval_raw("page-1", "1")
    assert exc.value.code == btb.ERR_CLI_TIMEOUT


def test_missing_cli_binary_maps_to_cli_unavailable():
    bridge = btb.OrcaTabBridge(cli_path="C:/definitely-missing/orca.exe", worktree="path:C:/x")
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.list_tabs()
    assert exc.value.code == btb.ERR_CLI_UNAVAILABLE


def test_cli_invalid_json_output_maps_to_cli_unavailable():
    bridge = btb.OrcaTabBridge(
        cli_path="C:/fake/orca.exe",
        worktree="path:C:/x",
        runner=lambda args, timeout: (1, "not json at all", "boom"),
    )
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.list_tabs()
    assert exc.value.code == btb.ERR_CLI_UNAVAILABLE


def test_payload_and_expression_size_guard():
    fake = FakeOrca()
    bridge = _bridge(fake, max_payload_chars=10, max_expression_chars=20)
    fake.queue("eval", _ok({"result": "x" * 100}))
    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.eval_raw("page-1", "1")
    assert exc.value.code == btb.ERR_PAYLOAD_TOO_LARGE

    with pytest.raises(btb.TabBridgeError) as exc:
        bridge.eval_raw("page-1", "y" * 100)
    assert exc.value.code == btb.ERR_PAYLOAD_TOO_LARGE


# ---------------------------------------------------------------------------
# 商品提取与批量
# ---------------------------------------------------------------------------
def test_extract_product_normalizes_and_reports_status():
    fake = FakeOrca()
    bridge = _bridge(fake)
    fake.queue("eval", _json_result(PRODUCT_DATA))
    item = bridge.extract_product("page-1", "6672026907")
    assert item["status"] == "success"
    assert item["source"] == "orca_tab"
    assert item["sku"] == "6672026907"
    assert item["images"] == ["https://cdn1.ozone.ru/a.jpg", "https://cdn1.ozone.ru/b.jpg"]
    assert item["tags"] == ["t1", "t2"]
    assert item["characteristics"] == [{"title": "Материал", "value": "пластик"}]

    partial = dict(PRODUCT_DATA)
    partial["images"] = []
    fake.queue("eval", _json_result(partial))
    item2 = bridge.extract_product("page-1", "6672026907")
    assert item2["status"] == "partial"
    assert "图片" in item2["error"]


def test_extract_product_expression_embeds_sku_and_parser():
    expr = btb.build_product_extract_expression("6672026907")
    assert "parsed.sku = '6672026907'" in expr
    assert "widgetStates" in expr
    assert len(expr) < 30_000


def test_extract_product_by_sku_closes_tab_on_success():
    fake = FakeOrca()
    fake.queue("eval", _snap(), _json_result(PRODUCT_DATA))
    bridge = _bridge(fake)
    result = btb.extract_product_by_sku("6672026907", bridge=bridge)
    assert result["status"] == "success"
    assert result["images"]
    close_calls = fake.calls_for("tab close")
    assert len(close_calls) == 1
    assert close_calls[0][close_calls[0].index("--page") + 1] == "page-1"
    assert bridge.owned_pages() == []


def test_extract_product_by_sku_captcha_returns_blocked_and_closes_tab():
    fake = FakeOrca()
    fake.queue(
        "eval",
        _snap(
            href="https://www.ozon.ru/product/6672026907/?__rr=1",
            title="Antibot Challenge Page",
            state_nodes=0,
            body_len=0,
            captcha=True,
            product=False,
        ),
    )
    bridge = _bridge(fake, poll_interval=0.01, human_timeout=0.05)
    result = btb.extract_product_by_sku("6672026907", bridge=bridge)
    assert result["status"] == "blocked"
    assert result["errorCode"] == btb.ERR_CAPTCHA
    assert "人工完成 Ozon 验证超时" in result["error"]
    assert len(fake.calls_for("tab close")) == 1


def test_extract_product_by_sku_not_found_returns_failed_readable():
    fake = FakeOrca()
    fake.queue(
        "eval",
        _snap(
            href="https://www.ozon.ru/search/?product_id=3626402666",
            title="Водное оружие - купить на OZON",
            state_nodes=49,
            body_len=4800,
            product=False,
        ),
    )
    bridge = _bridge(fake)
    result = btb.extract_product_by_sku("3626402666", bridge=bridge)
    assert result["status"] == "failed"
    assert result["errorCode"] == btb.ERR_NOT_FOUND
    assert "未找到该商品" in result["error"]
    assert len(fake.calls_for("tab close")) == 1


def test_extract_product_by_sku_invalid_sku_does_not_touch_cli():
    fake = FakeOrca()
    bridge = _bridge(fake)
    result = btb.extract_product_by_sku("bad-sku", bridge=bridge)
    assert result["status"] == "failed"
    assert result["errorCode"] == btb.ERR_INVALID_SKU
    assert fake.calls == []


def test_batch_fetch_dedupes_validates_and_never_touches_user_tabs():
    fake = FakeOrca()
    fake.queue(
        "eval",
        _snap(),
        _json_result(PRODUCT_DATA),
        _snap(href="https://www.ozon.ru/product/338745587/"),
        _json_result({**PRODUCT_DATA, "sku": "338745587"}),
    )
    bridge_holder: list[btb.OrcaTabBridge] = []

    def factory():
        bridge = _bridge(fake)
        bridge_holder.append(bridge)
        return bridge

    results = btb.batch_fetch_product_details(
        ["6672026907", "bad!", "6672026907", "338745587"], bridge_factory=factory
    )
    assert list(results.keys()) == ["6672026907", "bad!", "338745587"]
    assert results["6672026907"]["status"] == "success"
    assert results["bad!"]["status"] == "failed"
    assert results["bad!"]["errorCode"] == btb.ERR_INVALID_SKU
    assert results["338745587"]["status"] == "success"
    created = fake.calls_for("tab create")
    assert len(created) == 2
    closed_pages = [call[call.index("--page") + 1] for call in fake.calls_for("tab close")]
    assert closed_pages == ["page-1", "page-2"]
    # 每个 bridge 只拥有并关闭自己创建的标签页，用户已有标签页从未被关闭
    assert all(bridge.owned_pages() == [] for bridge in bridge_holder)


def test_batch_fetch_stops_on_cancel_event():
    fake = FakeOrca()
    cancel = threading.Event()
    cancel.set()
    results = btb.batch_fetch_product_details(
        ["6672026907", "338745587"],
        bridge_factory=lambda: _bridge(fake),
        cancel_event=cancel,
    )
    assert results["6672026907"]["status"] == "cancelled"
    assert results["338745587"]["status"] == "cancelled"
    assert fake.calls == []


def test_on_state_callback_receives_sku():
    fake = FakeOrca()
    fake.queue("eval", _snap(), _json_result(PRODUCT_DATA))
    events: list[tuple[str, str]] = []
    results = btb.batch_fetch_product_details(
        ["6672026907"],
        bridge_factory=lambda: _bridge(fake),
        on_state=lambda sku, state, snap: events.append((sku, state.value)),
    )
    assert results["6672026907"]["status"] == "success"
    assert events[0] == ("6672026907", "opening")
    assert events[-1] == ("6672026907", "ready")


# ---------------------------------------------------------------------------
# 并发与健康探测
# ---------------------------------------------------------------------------
def test_concurrency_gate_serializes_tabs(monkeypatch):
    monkeypatch.setenv("ORCA_TAB_CONCURRENCY", "1")
    fake = FakeOrca()
    create_started = threading.Event()
    release_create = threading.Event()

    def slow_create(args, timeout):
        create_started.set()
        assert release_create.wait(2.0)
        return _ok({"browserPageId": "page-a"})

    fake.queue("tab create", slow_create, _ok({"browserPageId": "page-b"}))
    fake.queue(
        "eval",
        _snap(),
        _json_result(PRODUCT_DATA),
        _snap(),
        _json_result(PRODUCT_DATA),
    )

    results: dict[str, dict] = {}

    def worker(tag: str):
        results[tag] = btb.extract_product_by_sku(
            "6672026907", bridge_factory=lambda: _bridge(fake)
        )

    t1 = threading.Thread(target=worker, args=("t1",))
    t1.start()
    assert create_started.wait(2.0)
    t2 = threading.Thread(target=worker, args=("t2",))
    t2.start()
    time.sleep(0.15)
    # 第一个任务还占着并发闸门时，第二个任务不能创建新标签页
    assert len(fake.calls_for("tab create")) == 1
    release_create.set()
    t1.join(3.0)
    t2.join(3.0)
    assert results["t1"]["status"] == "success"
    assert results["t2"]["status"] == "success"
    assert len(fake.calls_for("tab create")) == 2


def test_probe_reports_runtime_state():
    fake = FakeOrca()
    bridge = _bridge(fake)
    info = bridge.probe()
    assert info["available"] is True
    assert info["appRunning"] is True
    assert info["runtimeReachable"] is True
    assert info["runtimeId"] == "rid-1"

    fake.queue("status", _err("runtime_unavailable", "no runtime"))
    info2 = bridge.probe()
    assert info2["available"] is False
    assert info2["errorCode"] == btb.ERR_CLI_UNAVAILABLE

    missing = btb.OrcaTabBridge(cli_path="", worktree="path:C:/x")
    info3 = missing.probe()
    assert info3["available"] is False
    assert info3["errorCode"] == btb.ERR_CLI_UNAVAILABLE
