"""Orca 浏览器标签页采集桥接（Browser Tab Bridge）。

用用户已登录的 Orca 内嵌浏览器（默认 profile）打开目标页面并做只读采集：

1. :meth:`OrcaTabBridge.open_product_tab` 通过 ``orca tab create`` 新建独立标签页
   （只操作本桥接自己创建的 browserPageId，不触碰用户已有标签页）；
2. :meth:`OrcaTabBridge.wait_until_ready` 轮询页面状态机
   ``opening → waiting_human → ready / failed / timeout``：遇到 Ozon 反爬挑战页时
   保持标签页打开并等待人工在标签页内完成验证，验证通过后自动继续；
3. :meth:`OrcaTabBridge.extract_product` 通过 ``orca eval`` 在页面上下文执行解析脚本
   （复用 :mod:`erp.shared.ozon_enricher` 的 ``_PAGE_PARSE_SCRIPT``，输出字段口径一致）；
4. :meth:`OrcaTabBridge.close_tab` 关闭自己创建的标签页（失败只记录不抛出）。

该模块只依赖标准库与同包内 ``ozon_enricher`` 解析脚本；已实测可由 WMI 启动的 ERP 后端
进程（无 ORCA_* 环境变量、cwd 不在任何 worktree）通过绝对路径调用 ``orca`` CLI 使用。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

logger = logging.getLogger("erp.browser_tab_bridge")

# ---------------------------------------------------------------------------
# 错误码（供调用方与前端分类；不要直接依赖英文 CLI 原始错误）
# ---------------------------------------------------------------------------
ERR_CLI_UNAVAILABLE = "cli_unavailable"
ERR_CLI_TIMEOUT = "cli_timeout"
ERR_INVALID_URL = "invalid_url"
ERR_INVALID_SKU = "invalid_sku"
ERR_TAB_CREATE_FAILED = "tab_create_failed"
ERR_NO_TAB = "no_tab"
ERR_NAVIGATION = "navigation"
ERR_EVAL = "eval_error"
ERR_CAPTCHA = "captcha"
ERR_TIMEOUT = "timeout"
ERR_NOT_FOUND = "not_found"
ERR_CANCELLED = "cancelled"
ERR_PAYLOAD_TOO_LARGE = "payload_too_large"
ERR_INTERNAL = "internal"

_SKU_RE = re.compile(r"^[0-9]{5,20}$")
_PRODUCT_PATH_RE = re.compile(r"^/product/[^/]+/?$")
_PRODUCT_SKU_RE = re.compile(r"/product/(?:[^/]*?-)?([0-9]{5,20})/?$")

_NAVIGATION_MARKERS = (
    "execution context was destroyed",
    "most likely because of a navigation",
    "cannot find context",
    "context with specified id",
    "inspected target navigated or closed",
    "target closed",
    "frame was detached",
    "navigat",
)

_CHALLENGE_URL_MARKERS = ("__rr", "challenge", "captcha", "antibot")
_CHALLENGE_TITLE_MARKERS = (
    "antibot",
    "challenge",
    "captcha",
    "доступ ограничен",
    "access restricted",
    "verify you are human",
)

# 默认仅允许 Ozon 买家前台商品页（受控 URL）；可用 ORCA_TAB_ALLOWED_HOSTS 覆盖（逗号分隔）。
_DEFAULT_ALLOWED_HOSTS = ("www.ozon.ru",)

# 页面状态探测脚本：只读 DOM，不读 cookie/localStorage，不发起网络请求。
_SNAPSHOT_EXPRESSION = r"""
JSON.stringify((() => {
  const href = location.href || '';
  const title = document.title || '';
  const readyState = document.readyState || '';
  const nodes = document.querySelectorAll('[id^="state-"]');
  const body = ((document.body && document.body.innerText) || '').trim();
  const head = body.slice(0, 200);
  const probe = (title + ' ' + href + ' ' + head).toLowerCase();
  const captchaMarkers = /captcha|antibot|challenge|доступ ограничен|access restricted|verify you are human|я не робот|подтвердите, что вы не робот/.test(probe);
  const productMarkers = !!document.querySelector('[data-widget="webPrice"],[data-widget="webGallery"],[data-widget="webProductHeading"]')
    || Array.from(nodes).some(el => /^state-(webPrice|webGallery|webProductHeading|webCurrentSeller)/.test(el.id));
  return {
    href, title, readyState,
    stateNodeCount: nodes.length,
    bodyTextLength: body.length,
    bodyTextHead: head,
    captchaMarkers,
    productMarkers
  };
})())
"""


# ---------------------------------------------------------------------------
# 环境/路径辅助
# ---------------------------------------------------------------------------
def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.getenv(name, "")).strip() or default)
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(str(os.getenv(name, "")).strip() or default)
    except (TypeError, ValueError):
        return default


def _repo_root() -> Path:
    # backend/erp/shared/browser_tab_bridge.py -> geekozon-erp/
    return Path(__file__).resolve().parents[3]


def resolve_orca_cli() -> str:
    """定位 Orca CLI 可执行文件绝对路径；找不到返回空字符串。"""
    for env_key in ("ORCA_TAB_CLI", "ORCA_CLI_PATH"):
        value = os.getenv(env_key, "").strip()
        if value:
            try:
                if Path(value).is_file():
                    return value
            except OSError:
                pass
    which = shutil.which("orca")
    if which:
        path = Path(which)
        # 优先同目录原生 orca.exe（避免 cmd.exe 转发对引号/换行的限制）
        if path.suffix.lower() == ".cmd":
            exe = path.with_suffix(".exe")
            if exe.is_file():
                return str(exe)
        return which
    local = os.getenv("LOCALAPPDATA", "").strip()
    candidates: list[Path] = []
    if local:
        base = Path(local) / "Programs" / "orca" / "resources" / "bin"
        candidates += [base / "orca.exe", base / "orca.cmd"]
    candidates.append(
        Path.home() / "AppData" / "Local" / "Programs" / "orca" / "resources" / "bin" / "orca.exe"
    )
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


def default_worktree_selector() -> str:
    """默认 worktree 选择器：优先 ORCA_TAB_WORKTREE，否则当前仓库主 worktree 路径。"""
    configured = os.getenv("ORCA_TAB_WORKTREE", "").strip()
    if configured:
        return configured
    return f"path:{_repo_root()}"


def _allowed_hosts() -> set[str]:
    configured = os.getenv("ORCA_TAB_ALLOWED_HOSTS", "").strip()
    if configured:
        hosts = {item.strip().lower() for item in configured.split(",") if item.strip()}
        if hosts:
            return hosts
    return set(_DEFAULT_ALLOWED_HOSTS)


def _subprocess_env() -> dict[str, str]:
    """构造给 orca CLI 的环境：移除 ORCA_* 连接变量，始终连接本机默认 runtime。"""
    env = dict(os.environ)
    for key in list(env):
        if key.upper().startswith("ORCA_"):
            env.pop(key, None)
    return env


def _safe_url(url: str) -> str:
    """日志/错误信息里只保留 scheme://host/path，去掉凭据、query 与 fragment。"""
    try:
        parts = urlsplit(str(url or ""))
        host = parts.hostname or ""
        try:
            port = parts.port
        except ValueError:
            port = None
        if port:
            host = f"{host}:{port}"
        return f"{parts.scheme}://{host}{parts.path}"[:200]
    except Exception:  # noqa: BLE001 - 仅用于展示
        return str(url or "")[:200]


# ---------------------------------------------------------------------------
# 校验与 URL 构造
# ---------------------------------------------------------------------------
class TabBridgeError(RuntimeError):
    """浏览器标签页桥接错误：带稳定错误码与中文可读文案。"""

    def __init__(self, code: str, message: str, *, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    def __str__(self) -> str:  # pragma: no cover - 简单转发
        return self.message

    def to_dict(self) -> dict[str, str]:
        data = {"code": self.code, "message": self.message}
        if self.detail:
            data["detail"] = self.detail
        return data


def validate_sku(sku: Any) -> str:
    text = str(sku if sku is not None else "").strip()
    if not _SKU_RE.fullmatch(text):
        raise TabBridgeError(
            ERR_INVALID_SKU,
            "SKU 格式不合法（需为 5-20 位数字）",
            detail=f"sku={text[:32]!r}",
        )
    return text


def build_product_url(sku: Any) -> str:
    return f"https://www.ozon.ru/product/{validate_sku(sku)}/"


def extract_sku_from_product_url(url: str) -> str:
    match = _PRODUCT_SKU_RE.search(urlsplit(str(url or "")).path or "")
    return match.group(1) if match else ""


def validate_product_url(url: Any, *, allowed_hosts: Iterable[str] | None = None) -> str:
    """只允许 https 的受控 Ozon 商品页 URL（拒绝 javascript:/file:/凭据/其他域名）。"""
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise TabBridgeError(ERR_INVALID_URL, "商品 URL 格式不合法", detail=str(exc)[:120]) from exc
    if parts.scheme != "https":
        raise TabBridgeError(ERR_INVALID_URL, "仅允许 https 商品链接")
    if "@" in (parts.netloc or ""):
        raise TabBridgeError(ERR_INVALID_URL, "商品链接不允许携带凭据")
    hosts = {h.lower() for h in (allowed_hosts or _allowed_hosts())}
    host = (parts.hostname or "").lower()
    if host not in hosts:
        raise TabBridgeError(
            ERR_INVALID_URL,
            f"不允许的域名：{host or 'unknown'}（仅允许 {', '.join(sorted(hosts))}）",
        )
    if not _PRODUCT_PATH_RE.match(parts.path or ""):
        raise TabBridgeError(ERR_INVALID_URL, "仅允许 Ozon 商品详情页链接（/product/<sku>/）")
    if not extract_sku_from_product_url(text):
        raise TabBridgeError(ERR_INVALID_URL, "商品链接中未找到有效 SKU")
    return text


# ---------------------------------------------------------------------------
# 状态机与数据对象
# ---------------------------------------------------------------------------
class TabState(str, Enum):
    OPENING = "opening"
    WAITING_HUMAN = "waiting_human"
    READY = "ready"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class PageVerdict(str, Enum):
    CHALLENGE = "challenge"
    READY_PRODUCT = "ready_product"
    NOT_FOUND = "not_found"
    LOADING = "loading"


@dataclass
class TabSnapshot:
    url: str = ""
    title: str = ""
    ready_state: str = ""
    state_node_count: int = 0
    body_text_length: int = 0
    body_text_head: str = ""
    captcha_markers: bool = False
    product_markers: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": _safe_url(self.url),
            "title": self.title[:120],
            "readyState": self.ready_state,
            "stateNodeCount": self.state_node_count,
            "bodyTextLength": self.body_text_length,
            "captchaMarkers": self.captcha_markers,
            "productMarkers": self.product_markers,
        }


@dataclass
class TabHandle:
    page_id: str
    url: str
    profile_id: str
    worktree: str
    created_at: float = field(default_factory=time.time)


StateCallback = Callable[[TabState, TabSnapshot | None], None]


def classify_page(snapshot: TabSnapshot, expected_sku: str | None = None) -> PageVerdict:
    """把页面快照归类为 challenge / ready_product / not_found / loading。"""
    url_l = (snapshot.url or "").lower()
    title_l = (snapshot.title or "").lower()
    if any(marker in url_l for marker in _CHALLENGE_URL_MARKERS):
        return PageVerdict.CHALLENGE
    if any(marker in title_l for marker in _CHALLENGE_TITLE_MARKERS):
        return PageVerdict.CHALLENGE
    if snapshot.captcha_markers:
        return PageVerdict.CHALLENGE

    path = (urlsplit(snapshot.url or "").path or "").lower()
    if expected_sku:
        # Ozon 对不存在/下架商品会重定向到搜索页或类目页；首页也视为未找到。
        if "/search" in path or "/category" in path or path.rstrip("/") == "":
            return PageVerdict.NOT_FOUND
        if "/product/" in path and expected_sku not in url_l:
            return PageVerdict.NOT_FOUND

    if snapshot.product_markers and snapshot.state_node_count >= 5 and snapshot.body_text_length >= 80:
        return PageVerdict.READY_PRODUCT
    if (
        "/product/" in path
        and snapshot.state_node_count >= 10
        and snapshot.body_text_length >= 80
        and snapshot.ready_state in ("interactive", "complete")
    ):
        return PageVerdict.READY_PRODUCT
    return PageVerdict.LOADING


# ---------------------------------------------------------------------------
# CLI 错误映射
# ---------------------------------------------------------------------------
def _is_navigation_message(message: str) -> bool:
    text = str(message or "").lower()
    return any(marker in text for marker in _NAVIGATION_MARKERS)


def _map_cli_error(payload: dict[str, Any], context: str) -> TabBridgeError:
    error = payload.get("error") if isinstance(payload, dict) else None
    code = str((error or {}).get("code") or "").strip()
    message = str((error or {}).get("message") or "").strip()
    detail = f"{context}: {code or 'unknown'}: {message[:300]}"
    if code in ("browser_tab_not_found", "browser_no_tab", "browser_tab_closed"):
        return TabBridgeError(ERR_NO_TAB, "浏览器标签页不存在或已被关闭", detail=detail)
    if code in ("runtime_unavailable", "browser_host_unavailable", "environment_unavailable"):
        return TabBridgeError(
            ERR_CLI_UNAVAILABLE,
            "无法连接本地 Orca runtime（请确认 Orca 正在运行）",
            detail=detail,
        )
    if code == "browser_eval_error":
        if _is_navigation_message(message):
            return TabBridgeError(ERR_NAVIGATION, "页面正在导航，稍后重试", detail=detail)
        return TabBridgeError(ERR_EVAL, "页面脚本执行失败", detail=detail)
    if code in ("browser_error", "browser_navigation_failed", "browser_navigation_timeout"):
        if _is_navigation_message(message) or "navigate" in message.lower() or "err_" in message.lower():
            return TabBridgeError(ERR_NAVIGATION, "页面导航失败", detail=detail)
        return TabBridgeError(ERR_INTERNAL, "Orca 浏览器操作失败", detail=detail)
    if code in ("browser_timeout", "timeout"):
        return TabBridgeError(ERR_TIMEOUT, "Orca 浏览器操作超时", detail=detail)
    if code == "selector_not_found":
        return TabBridgeError(
            ERR_TAB_CREATE_FAILED,
            "Orca 工作区选择器无效，无法创建标签页",
            detail=detail,
        )
    if code == "invalid_argument":
        return TabBridgeError(ERR_TAB_CREATE_FAILED, "创建标签页参数无效", detail=detail)
    return TabBridgeError(ERR_INTERNAL, "Orca 浏览器操作失败", detail=detail)


# ---------------------------------------------------------------------------
# 并发闸门：优先复用 erp.shared.concurrency.named_slot，缺省回退本地信号量
# ---------------------------------------------------------------------------
_LOCAL_TAB_SEMAPHORE = threading.BoundedSemaphore(max(1, _env_int("ORCA_TAB_CONCURRENCY", 1)))


@contextmanager
def _tab_slot(limit: int | None = None, timeout: float | None = None):
    resolved_limit = max(1, int(limit if limit is not None else _env_int("ORCA_TAB_CONCURRENCY", 1)))
    resolved_timeout = float(
        timeout if timeout is not None else _env_float("ORCA_TAB_GATE_TIMEOUT", 30.0)
    )
    named_slot = None
    gate_timeout_error: type[BaseException] | None = None
    try:
        from .concurrency import GateTimeoutError as _GateTimeoutError
        from .concurrency import named_slot as _named_slot

        named_slot, gate_timeout_error = _named_slot, _GateTimeoutError
    except Exception:  # noqa: BLE001 - 独立脚本运行且无法导入 core 配置时回退
        named_slot = None
    if named_slot is not None:
        try:
            with named_slot("browser_tab", resolved_limit, timeout=resolved_timeout):
                yield
            return
        except Exception as exc:  # noqa: BLE001
            if gate_timeout_error is not None and isinstance(exc, gate_timeout_error):
                raise TabBridgeError(
                    ERR_TIMEOUT,
                    "等待浏览器标签页并发槽位超时，请稍后重试",
                    detail=str(exc),
                ) from exc
            raise
    if not _LOCAL_TAB_SEMAPHORE.acquire(timeout=resolved_timeout):
        raise TabBridgeError(ERR_TIMEOUT, "等待浏览器标签页并发槽位超时，请稍后重试")
    try:
        yield
    finally:
        _LOCAL_TAB_SEMAPHORE.release()


# ---------------------------------------------------------------------------
# 解析脚本（复用 ozon_enricher 的 _PAGE_PARSE_SCRIPT，保证字段口径一致）
# ---------------------------------------------------------------------------
def build_product_extract_expression(sku: str) -> str:
    from .ozon_enricher import _PAGE_PARSE_SCRIPT

    clean_sku = validate_sku(sku)
    return """
(async () => {
    const domWs = {};
    document.querySelectorAll('[id^="state-"]').forEach(el => {
        const id = el.id.replace(/^state-/, '').replace(/-default-\\d+$/, '');
        const raw = el.getAttribute('data-state') || el.innerText;
        if (raw) { try { domWs[id] = JSON.parse(raw); } catch (e) { domWs[id] = raw; } }
    });
    let pdp2Ws = {};
    try {
        const u = new URL(location.href);
        u.searchParams.set('layout_container', 'pdpPage2column');
        u.searchParams.set('layout_page_index', '2');
        const target = encodeURIComponent(u.pathname + u.search);
        const resp = await fetch('/api/entrypoint-api.bx/page/json/v2?url=' + target, {
            headers: { 'Accept': 'application/json', 'x-o3-language': 'zh-Hans' }
        });
        if (resp.ok) { const data = await resp.json(); pdp2Ws = data.widgetStates || {}; }
    } catch (e) {}
    const parser = __PARSER__;
    const parsed = parser({ widgetStates: domWs }, { widgetStates: pdp2Ws }) || {};
    parsed.sku = '__SKU__';
    return JSON.stringify(parsed);
})()
""".replace("__SKU__", clean_sku).replace("__PARSER__", _PAGE_PARSE_SCRIPT)


def _str_list(value: Any, limit: int | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in value or []:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out[:limit] if limit is not None else out


def normalize_product_item(data: dict[str, Any], sku: str) -> dict[str, Any]:
    """规范化解析结果，字段与 ozon_enricher 输出保持一致。"""
    item: dict[str, Any] = dict(data or {})
    item["sku"] = str(sku)
    item["images"] = _str_list(item.get("images"), 30)
    item["videos"] = _str_list(item.get("videos"))
    item["videoCovers"] = _str_list(item.get("videoCovers"))
    item["tags"] = _str_list(item.get("tags"), 30)
    chars = []
    for entry in item.get("characteristics") or []:
        if isinstance(entry, dict):
            title = str(entry.get("title") or "").strip()
            value = str(entry.get("value") or "").strip()
            if title and value:
                chars.append({"title": title, "value": value})
    item["characteristics"] = chars[:100]
    for key in ("title", "roofTitle", "categoryPath", "description", "richAnnotation"):
        item[key] = str(item.get(key) or "").strip()
    item.setdefault("breadcrumbs", [])
    item.setdefault("richAnnotationJson", None)
    item.setdefault("richContent", "")
    item.setdefault("price", None)

    has_images = bool(item["images"])
    has_detail = bool(
        item["description"]
        or item["richContent"]
        or item["tags"]
        or item["characteristics"]
    )
    item["hasDetailContent"] = has_detail
    item["status"] = "success" if (has_images and has_detail) else "partial"
    if item["status"] == "partial":
        missing = []
        if not has_images:
            missing.append("图片")
        if not has_detail:
            missing.append("描述/标签/属性")
        item["error"] = "补全不完整，缺少：" + "、".join(missing)
    item["source"] = "orca_tab"
    return item


def _empty_result(sku: str, status: str, error: str = "", code: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {
        "sku": str(sku),
        "status": status,
        "images": [],
        "videos": [],
        "videoCovers": [],
        "title": "",
        "roofTitle": "",
        "categoryPath": "",
        "description": "",
        "tags": [],
        "characteristics": [],
        "source": "orca_tab",
    }
    if error:
        result["error"] = error
    if code:
        result["errorCode"] = code
    return result


def _status_for_error(code: str) -> str:
    if code == ERR_CLI_UNAVAILABLE:
        return "no_browser"
    if code in (ERR_CAPTCHA,):
        return "blocked"
    if code in (ERR_CANCELLED,):
        return "cancelled"
    return "failed"


# ---------------------------------------------------------------------------
# 桥接主体
# ---------------------------------------------------------------------------
class OrcaTabBridge:
    """驱动 Orca 内嵌浏览器标签页的只读采集桥接。"""

    def __init__(
        self,
        *,
        cli_path: str | None = None,
        worktree: str | None = None,
        profile: str | None = None,
        allowed_hosts: Iterable[str] | None = None,
        ready_timeout: float | None = None,
        human_timeout: float | None = None,
        call_timeout: float | None = None,
        create_timeout: float | None = None,
        poll_interval: float | None = None,
        max_payload_chars: int | None = None,
        max_expression_chars: int | None = None,
        max_transient_errors: int | None = None,
        cancel_event: threading.Event | None = None,
        on_state: StateCallback | None = None,
        runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
    ):
        self.cli_path = str(cli_path) if cli_path is not None else resolve_orca_cli()
        self.worktree = worktree or default_worktree_selector()
        self.profile = (
            profile
            if profile is not None
            else (os.getenv("ORCA_TAB_PROFILE", "").strip() or "default")
        )
        self.allowed_hosts = {h.lower() for h in (allowed_hosts or _allowed_hosts())}
        self.ready_timeout = float(
            ready_timeout if ready_timeout is not None else _env_float("ORCA_TAB_READY_TIMEOUT", 45.0)
        )
        self.human_timeout = float(
            human_timeout if human_timeout is not None else _env_float("ORCA_TAB_HUMAN_TIMEOUT", 180.0)
        )
        self.call_timeout = float(
            call_timeout if call_timeout is not None else _env_float("ORCA_TAB_CALL_TIMEOUT", 20.0)
        )
        self.create_timeout = float(
            create_timeout if create_timeout is not None else _env_float("ORCA_TAB_CREATE_TIMEOUT", 35.0)
        )
        self.poll_interval = float(
            poll_interval if poll_interval is not None else _env_float("ORCA_TAB_POLL_INTERVAL", 0.8)
        )
        self.max_payload_chars = int(
            max_payload_chars
            if max_payload_chars is not None
            else _env_int("ORCA_TAB_MAX_PAYLOAD_CHARS", 4_000_000)
        )
        self.max_expression_chars = int(
            max_expression_chars
            if max_expression_chars is not None
            else _env_int("ORCA_TAB_MAX_EXPRESSION_CHARS", 30_000)
        )
        self.max_transient_errors = int(
            max_transient_errors
            if max_transient_errors is not None
            else _env_int("ORCA_TAB_MAX_TRANSIENT_ERRORS", 15)
        )
        self.cancel_event = cancel_event
        self.on_state = on_state
        self._runner = runner
        self._owned_pages: set[str] = set()
        self._owned_lock = threading.Lock()

    # ---- CLI 调用 -----------------------------------------------------
    def _invoke(self, args: list[str], timeout: float) -> tuple[int, str, str]:
        if self._runner is not None:
            try:
                return self._runner(args, timeout)
            except FileNotFoundError as exc:
                raise TabBridgeError(
                    ERR_CLI_UNAVAILABLE,
                    "未找到 Orca CLI（orca.exe）；请确认已安装 Orca 或设置 ORCA_TAB_CLI",
                    detail=str(exc)[:200],
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise TabBridgeError(
                    ERR_CLI_TIMEOUT,
                    "Orca CLI 调用超时",
                    detail=f"args={args[:3]} timeout={timeout}s",
                ) from exc
            except OSError as exc:
                raise TabBridgeError(
                    ERR_CLI_UNAVAILABLE,
                    "无法执行 Orca CLI（Orca 可能未安装或权限不足）",
                    detail=str(exc)[:200],
                ) from exc
        if not self.cli_path:
            raise TabBridgeError(
                ERR_CLI_UNAVAILABLE,
                "未找到 Orca CLI（orca.exe）；请确认已安装 Orca 或设置 ORCA_TAB_CLI",
            )
        try:
            proc = subprocess.run(
                [self.cli_path, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=_subprocess_env(),
            )
        except FileNotFoundError as exc:
            raise TabBridgeError(
                ERR_CLI_UNAVAILABLE,
                "未找到 Orca CLI（orca.exe）；请确认已安装 Orca 或设置 ORCA_TAB_CLI",
                detail=str(exc)[:200],
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise TabBridgeError(
                ERR_CLI_TIMEOUT,
                "Orca CLI 调用超时",
                detail=f"args={args[:3]} timeout={timeout}s",
            ) from exc
        except OSError as exc:
            raise TabBridgeError(
                ERR_CLI_UNAVAILABLE,
                "无法执行 Orca CLI（Orca 可能未安装或权限不足）",
                detail=str(exc)[:200],
            ) from exc
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def _call_json(self, args: list[str], timeout: float, context: str) -> dict[str, Any]:
        returncode, stdout, stderr = self._invoke(args, timeout)
        try:
            payload = json.loads(stdout)
        except (ValueError, TypeError):
            payload = None
        if not isinstance(payload, dict):
            snippet = (stderr.strip() or stdout.strip() or f"exit={returncode}")[:300]
            raise TabBridgeError(
                ERR_CLI_UNAVAILABLE,
                "Orca CLI 返回无法解析的输出（Orca 可能未运行或版本不兼容）",
                detail=f"{context}: {snippet}",
            )
        if payload.get("ok") is not True:
            raise _map_cli_error(payload, context)
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    def _notify(self, state: TabState, snapshot: TabSnapshot | None) -> None:
        callback = self.on_state
        if callback is None:
            return
        try:
            callback(state, snapshot)
        except Exception as exc:  # noqa: BLE001 - 回调异常不影响采集
            logger.debug("[OrcaTabBridge] on_state 回调异常: %s", exc)

    # ---- 标签页生命周期 ------------------------------------------------
    def list_tabs(self, *, worktree: str = "all", timeout: float | None = None) -> list[dict[str, Any]]:
        result = self._call_json(
            ["tab", "list", "--worktree", worktree, "--json"],
            timeout or self.call_timeout,
            "tab list",
        )
        tabs = result.get("tabs")
        return list(tabs) if isinstance(tabs, list) else []

    def get_tab(self, page_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        result = self._call_json(
            ["tab", "show", "--page", str(page_id), "--json"],
            timeout or self.call_timeout,
            "tab show",
        )
        tab = result.get("tab")
        return tab if isinstance(tab, dict) else {}

    def open_tab(self, url: str, *, focus: bool = False) -> TabHandle:
        """新建独立标签页（指定 worktree/profile），并登记为本桥接所有。"""
        target = validate_product_url(url, allowed_hosts=self.allowed_hosts)
        args = [
            "tab", "create",
            "--url", target,
            "--worktree", self.worktree,
            "--profile", self.profile,
        ]
        if focus:
            args.append("--focus")
        args.append("--json")
        result = self._call_json(args, self.create_timeout, "tab create")
        page_id = str(result.get("browserPageId") or "").strip()
        if not page_id:
            raise TabBridgeError(
                ERR_TAB_CREATE_FAILED,
                "创建浏览器标签页失败（未返回 browserPageId）",
                detail=str(result)[:200],
            )
        with self._owned_lock:
            self._owned_pages.add(page_id)
        return TabHandle(
            page_id=page_id,
            url=target,
            profile_id=self.profile,
            worktree=self.worktree,
        )

    def open_product_tab(
        self,
        sku: Any | None = None,
        *,
        url: str | None = None,
        focus: bool = False,
    ) -> TabHandle:
        if url is not None:
            target = validate_product_url(url, allowed_hosts=self.allowed_hosts)
        elif sku is not None:
            target = build_product_url(sku)
        else:
            raise TabBridgeError(ERR_INVALID_SKU, "必须提供 SKU 或商品 URL")
        return self.open_tab(target, focus=focus)

    def close_tab(self, page_id: str, *, force: bool = False) -> bool:
        """关闭本桥接创建的标签页；绝不关闭用户已有标签页（非本桥接创建直接拒绝）。"""
        page = str(page_id or "").strip()
        if not page:
            return False
        with self._owned_lock:
            owned = page in self._owned_pages
        if not owned and not force:
            logger.warning("[OrcaTabBridge] 拒绝关闭非本桥接创建的标签页 page=%s", page)
            return False
        ok = False
        for attempt in range(2):
            try:
                self._call_json(
                    ["tab", "close", "--page", page, "--json"],
                    self.call_timeout,
                    "tab close",
                )
                ok = True
                break
            except TabBridgeError as exc:
                if exc.code == ERR_NO_TAB:
                    ok = True
                    break
                if attempt == 0:
                    time.sleep(0.4)
                    continue
                logger.warning(
                    "[OrcaTabBridge] 关闭标签页失败 page=%s code=%s detail=%s",
                    page,
                    exc.code,
                    exc.detail,
                )
        with self._owned_lock:
            self._owned_pages.discard(page)
        return ok

    def close_all_owned(self) -> int:
        with self._owned_lock:
            pages = list(self._owned_pages)
        closed = 0
        for page in pages:
            if self.close_tab(page):
                closed += 1
        return closed

    def owned_pages(self) -> list[str]:
        with self._owned_lock:
            return list(self._owned_pages)

    # ---- 页面读取 ------------------------------------------------------
    def eval_raw(self, page_id: str, expression: str, *, timeout: float | None = None) -> Any:
        page = str(page_id or "").strip()
        if not page:
            raise TabBridgeError(ERR_NO_TAB, "缺少 browserPageId")
        if len(expression) > self.max_expression_chars:
            raise TabBridgeError(
                ERR_PAYLOAD_TOO_LARGE,
                "页面脚本过长（超过单次 eval 限制）",
                detail=f"len={len(expression)} limit={self.max_expression_chars}",
            )
        result = self._call_json(
            ["eval", "--page", page, "--expression", expression, "--json"],
            timeout or self.call_timeout,
            "eval",
        )
        value = result.get("result")
        if isinstance(value, str) and len(value) > self.max_payload_chars:
            raise TabBridgeError(
                ERR_PAYLOAD_TOO_LARGE,
                "页面返回数据过大",
                detail=f"len={len(value)} limit={self.max_payload_chars}",
            )
        return value

    def eval_json(self, page_id: str, expression: str, *, timeout: float | None = None) -> Any:
        raw = self.eval_raw(page_id, expression, timeout=timeout)
        if raw is None:
            return None
        if isinstance(raw, (dict, list)):
            return raw
        text = str(raw)
        if len(text) > self.max_payload_chars:
            raise TabBridgeError(ERR_PAYLOAD_TOO_LARGE, "页面返回数据过大")
        try:
            return json.loads(text)
        except (ValueError, TypeError) as exc:
            raise TabBridgeError(
                ERR_EVAL,
                "页面返回的 JSON 无法解析",
                detail=str(exc)[:200],
            ) from exc

    def page_snapshot(self, page_id: str, *, timeout: float | None = None) -> TabSnapshot:
        data = self.eval_json(page_id, _SNAPSHOT_EXPRESSION, timeout=timeout)
        if not isinstance(data, dict):
            raise TabBridgeError(ERR_EVAL, "页面状态探测返回格式异常")
        return TabSnapshot(
            url=str(data.get("href") or ""),
            title=str(data.get("title") or ""),
            ready_state=str(data.get("readyState") or ""),
            state_node_count=int(data.get("stateNodeCount") or 0),
            body_text_length=int(data.get("bodyTextLength") or 0),
            body_text_head=str(data.get("bodyTextHead") or ""),
            captcha_markers=bool(data.get("captchaMarkers")),
            product_markers=bool(data.get("productMarkers")),
        )

    # ---- 状态机等待 ----------------------------------------------------
    def wait_until_ready(
        self,
        page_id: str,
        *,
        expected_sku: str | None = None,
        ready_timeout: float | None = None,
        human_timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TabSnapshot:
        """轮询页面直到商品页就绪；挑战页保持标签页打开并等待人工验证。"""
        ready_limit = float(ready_timeout if ready_timeout is not None else self.ready_timeout)
        human_limit = float(human_timeout if human_timeout is not None else self.human_timeout)
        cancel = cancel_event if cancel_event is not None else self.cancel_event
        started = time.monotonic()
        deadline = started + ready_limit
        human_deadline: float | None = None
        state = TabState.OPENING
        last_snapshot: TabSnapshot | None = None
        transient_errors = 0
        self._notify(state, None)

        while True:
            if cancel is not None and cancel.is_set():
                self._notify(TabState.CANCELLED, last_snapshot)
                raise TabBridgeError(ERR_CANCELLED, "采集已取消")

            try:
                snapshot = self.page_snapshot(page_id)
                transient_errors = 0
            except TabBridgeError as exc:
                if exc.code in (ERR_NAVIGATION, ERR_EVAL):
                    transient_errors += 1
                    if transient_errors > self.max_transient_errors:
                        self._notify(TabState.FAILED, last_snapshot)
                        raise TabBridgeError(
                            ERR_NAVIGATION,
                            "页面导航持续中断，无法读取页面",
                            detail=exc.detail,
                        ) from exc
                    time.sleep(self.poll_interval)
                    continue
                if exc.code == ERR_NO_TAB:
                    self._notify(TabState.FAILED, last_snapshot)
                raise

            last_snapshot = snapshot
            verdict = classify_page(snapshot, expected_sku)
            now = time.monotonic()

            if verdict is PageVerdict.CHALLENGE:
                if state is not TabState.WAITING_HUMAN:
                    state = TabState.WAITING_HUMAN
                    human_deadline = now + human_limit
                    self._notify(state, snapshot)
                if human_deadline is not None and now >= human_deadline:
                    self._notify(TabState.TIMEOUT, snapshot)
                    raise TabBridgeError(
                        ERR_CAPTCHA,
                        "等待人工完成 Ozon 验证超时（请在浏览器标签页中完成验证后重试）",
                        detail=f"url={_safe_url(snapshot.url)} title={snapshot.title[:80]}",
                    )
                time.sleep(self.poll_interval)
                continue

            # 已离开挑战页（人工验证通过或 Ozon 自动过盾）：回到加载态并重置就绪计时
            if state is TabState.WAITING_HUMAN:
                state = TabState.OPENING
                human_deadline = None
                deadline = now + ready_limit
                self._notify(state, snapshot)

            if verdict is PageVerdict.READY_PRODUCT:
                state = TabState.READY
                self._notify(state, snapshot)
                return snapshot
            if verdict is PageVerdict.NOT_FOUND:
                self._notify(TabState.FAILED, snapshot)
                raise TabBridgeError(
                    ERR_NOT_FOUND,
                    "Ozon 未找到该商品（页面已跳转到搜索/类目页）",
                    detail=f"url={_safe_url(snapshot.url)} title={snapshot.title[:80]}",
                )
            if now >= deadline:
                self._notify(TabState.TIMEOUT, snapshot)
                raise TabBridgeError(
                    ERR_TIMEOUT,
                    "等待 Ozon 商品页加载超时",
                    detail=(
                        f"url={_safe_url(snapshot.url)} title={snapshot.title[:80]} "
                        f"stateNodes={snapshot.state_node_count} bodyLen={snapshot.body_text_length}"
                    ),
                )
            time.sleep(self.poll_interval)

    # ---- 商品提取 ------------------------------------------------------
    def extract_product(self, page_id: str, sku: Any, *, timeout: float | None = None) -> dict[str, Any]:
        clean_sku = validate_sku(sku)
        expression = build_product_extract_expression(clean_sku)
        data = self.eval_json(page_id, expression, timeout=timeout)
        if not isinstance(data, dict):
            raise TabBridgeError(ERR_EVAL, "商品解析脚本返回格式异常")
        return normalize_product_item(data, clean_sku)

    # ---- 健康探测 ------------------------------------------------------
    def probe(self, *, timeout: float | None = None) -> dict[str, Any]:
        """探测 Orca CLI / runtime 可用性（供能力状态页/启动自检）。"""
        info: dict[str, Any] = {
            "available": False,
            "cliPath": self.cli_path or "",
            "appRunning": False,
            "runtimeReachable": False,
            "runtimeId": "",
            "error": "",
            "errorCode": "",
        }
        if not self.cli_path and self._runner is None:
            info["error"] = "未找到 Orca CLI（orca.exe）；请确认已安装 Orca 或设置 ORCA_TAB_CLI"
            info["errorCode"] = ERR_CLI_UNAVAILABLE
            return info
        try:
            result = self._call_json(["status", "--json"], timeout or self.call_timeout, "status")
        except TabBridgeError as exc:
            info["error"] = exc.message
            info["errorCode"] = exc.code
            return info
        app = result.get("app") if isinstance(result.get("app"), dict) else {}
        runtime = result.get("runtime") if isinstance(result.get("runtime"), dict) else {}
        info["available"] = True
        info["appRunning"] = bool(app.get("running"))
        info["runtimeReachable"] = bool(runtime.get("reachable"))
        info["runtimeId"] = str(runtime.get("runtimeId") or "")
        return info


# ---------------------------------------------------------------------------
# 高层便捷入口（供导入补全 / 巡查跟卖复用）
# ---------------------------------------------------------------------------
def extract_product_by_sku(
    sku: Any,
    *,
    bridge: OrcaTabBridge | None = None,
    bridge_factory: Callable[[], OrcaTabBridge] | None = None,
    ready_timeout: float | None = None,
    human_timeout: float | None = None,
    on_state: Callable[[str, TabState, TabSnapshot | None], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """打开商品标签页 → 等待/人工验证 → 提取 → 关闭；失败返回带 status/error 的空结果。"""
    try:
        clean_sku = validate_sku(sku)
    except TabBridgeError as exc:
        return _empty_result(str(sku), "failed", exc.message, exc.code)

    state_cb: StateCallback | None = None
    if on_state is not None:
        def state_cb(state: TabState, snapshot: TabSnapshot | None) -> None:  # type: ignore[misc]
            on_state(clean_sku, state, snapshot)

    if bridge is not None:
        active_bridge = bridge
        if state_cb is not None and active_bridge.on_state is None:
            active_bridge.on_state = state_cb
    elif bridge_factory is not None:
        active_bridge = bridge_factory()
        if state_cb is not None and active_bridge.on_state is None:
            active_bridge.on_state = state_cb
    else:
        active_bridge = OrcaTabBridge(cancel_event=cancel_event, on_state=state_cb)

    handle: TabHandle | None = None
    try:
        with _tab_slot():
            handle = active_bridge.open_product_tab(clean_sku)
            active_bridge.wait_until_ready(
                handle.page_id,
                expected_sku=clean_sku,
                ready_timeout=ready_timeout,
                human_timeout=human_timeout,
                cancel_event=cancel_event,
            )
            return active_bridge.extract_product(handle.page_id, clean_sku)
    except TabBridgeError as exc:
        status = _status_for_error(exc.code)
        logger.warning(
            "[OrcaTabBridge] SKU %s 采集失败 status=%s code=%s: %s",
            clean_sku,
            status,
            exc.code,
            exc.message,
        )
        return _empty_result(clean_sku, status, exc.message, exc.code)
    except Exception as exc:  # noqa: BLE001 - 单条失败不阻断批量
        logger.warning("[OrcaTabBridge] SKU %s 采集异常: %s", clean_sku, exc)
        return _empty_result(clean_sku, "failed", "浏览器标签页采集异常", ERR_INTERNAL)
    finally:
        if handle is not None:
            active_bridge.close_tab(handle.page_id)


def batch_fetch_product_details(
    skus: Iterable[Any],
    *,
    bridge_factory: Callable[[], OrcaTabBridge] | None = None,
    ready_timeout: float | None = None,
    human_timeout: float | None = None,
    on_state: Callable[[str, TabState, TabSnapshot | None], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, dict[str, Any]]:
    """批量 SKU 补全：逐条新开标签页、提取后立即关闭；返回 ``{sku: result}``。"""
    clean: list[str] = []
    seen: set[str] = set()
    for raw in skus or []:
        text = str(raw if raw is not None else "").strip()
        if text and text not in seen:
            seen.add(text)
            clean.append(text)
    results: dict[str, dict[str, Any]] = {}
    for sku in clean:
        if cancel_event is not None and cancel_event.is_set():
            results[sku] = _empty_result(sku, "cancelled", "采集已取消", ERR_CANCELLED)
            continue
        results[sku] = extract_product_by_sku(
            sku,
            bridge_factory=bridge_factory,
            ready_timeout=ready_timeout,
            human_timeout=human_timeout,
            on_state=on_state,
            cancel_event=cancel_event,
        )
    return results


__all__ = [
    "ERR_CANCELLED",
    "ERR_CAPTCHA",
    "ERR_CLI_TIMEOUT",
    "ERR_CLI_UNAVAILABLE",
    "ERR_EVAL",
    "ERR_INTERNAL",
    "ERR_INVALID_SKU",
    "ERR_INVALID_URL",
    "ERR_NAVIGATION",
    "ERR_NOT_FOUND",
    "ERR_NO_TAB",
    "ERR_PAYLOAD_TOO_LARGE",
    "ERR_TAB_CREATE_FAILED",
    "ERR_TIMEOUT",
    "OrcaTabBridge",
    "PageVerdict",
    "TabBridgeError",
    "TabHandle",
    "TabSnapshot",
    "TabState",
    "batch_fetch_product_details",
    "build_product_extract_expression",
    "build_product_url",
    "classify_page",
    "default_worktree_selector",
    "extract_product_by_sku",
    "extract_sku_from_product_url",
    "normalize_product_item",
    "resolve_orca_cli",
    "validate_product_url",
    "validate_sku",
]
