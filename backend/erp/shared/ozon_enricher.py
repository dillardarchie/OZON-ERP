"""Ozon 买家前台全量多模态数据补全引擎 (Modular Ozon Detail Enricher) - 全量增强版。

提取字段包括：
  1. 高清大图池 (webGallery): 轮播图/主图/详情图 (自动去重、高分辨率、限 30 张)
  2. 视频与封面 (webListPhotos / webGallery): MP4 直链、封面图
  3. 标题与屋顶标题 (webProductHeading): 官方完整俄文标题、顶部面包屑/短类目标题
  4. 描述与副内容 (webDescription):
     - richAnnotation: 纯文本长描述 (写入属性 4191)
     - richAnnotationJson: 富文本排版长图 JSON (写入属性 4191 或 richContent)
  5. 标签池 (tagList / webHashtags): 官方关联标签列表 (写入属性 23171)
  6. 核心规格参数 (webShortCharacteristics / webCharacteristics):
     - 材质 (Материал)、颜色 (Цвет)、尺寸 (Размер)、适用年龄等键值对
  7. 面包屑与类目路径 (breadCrumbs): L1 > L2 > L3 官方俄文类目导航

特性：
  - 纯自主协议反代，无需卖家登录态，无需向第三方服务付费。
  - 首条秒级过盾建会话，后续条目复用会话并发 1.2s~1.5s/SKU。
  - 自动安全降级：抓取失败时不阻断发布，保底使用选品底稿。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("erp.ozon_enricher")

from .ozon_page_parser import (
    _CHALLENGE_TITLE_MARKERS,
    _PAGE_PARSE_SCRIPT,
    _detect_antibot_challenge,
    _is_challenge_url,
    parse_product_page_payload,
)

_CAMOUFOX_PREFS = {
    "dom.timeout.enable_budget_timer_throttling": False,
    "dom.min_background_timeout_value": 4,
    "dom.min_tracking_background_timeout_value": 4,
    "dom.timeout.throttling_delay": 0,
    "dom.timeout.tracking_throttling_delay": 0,
    "dom.timeout.background_budget_regeneration_rate": 1,
    "dom.timeout.background_throttling_max_budget": -1,
    "dom.timeout.budget_throttling_max_delay": 0,
    "network.http.throttle.enable": False,
    "widget.windows.window_occlusion_tracking.enabled": False,
    "layout.throttled_frame_rate": 60,
    "browser.tabs.unloadOnLowMemory": False,
    "gfx.webrender.enabled": False,
    "gfx.webrender.all": False,
    "layers.acceleration.disabled": True,
    "layers.offmainthreadcomposition.enabled": False,
}

_CAMOUFOX_EXECUTABLE_CANDIDATES = [
    Path(r"C:\Users\Administrator\AppData\Local\camoufox\camoufox\Cache\camoufox.exe"),
    Path.home() / "AppData" / "Local" / "camoufox" / "camoufox" / "Cache" / "camoufox.exe",
]


_LOCK = threading.RLock()


def _resolve_camoufox_executable() -> str | None:
    for candidate in _CAMOUFOX_EXECUTABLE_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    return None


def _empty_enrichment(sku: str, status: str, error: str = "") -> dict[str, Any]:
    """构造非成功状态的空补全结果（字段齐全，调用方可安全降级）。"""
    result: dict[str, Any] = {
        "sku": sku,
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
    }
    if error:
        result["error"] = error
    return result




# 页面导航/重定向期间执行上下文销毁等可重试的 Playwright 异常特征（小写匹配）。
_NAVIGATION_ERROR_MARKERS = (
    "execution context was destroyed",
    "most likely because of a navigation",
    "target closed",
    "has been closed",
    "frame was detached",
    "cannot find context with specified id",
    "execution context is not available",
    "interrupted by another navigation",
    "page is navigating",
    "unable to retrieve content",
    "net::err_aborted",
)

_FINAL_STATE_READ_ATTEMPTS = 5
_FINAL_STATE_READ_DELAY_MS = 400
_PARSE_EVAL_ATTEMPTS = 3
_PARSE_EVAL_DELAY_MS = 400

_NAVIGATION_FAILURE_REASON = "Ozon 商品页跳转/导航异常，页面内容读取失败，请稍后重试"
_GENERIC_FAILURE_REASON = "Ozon 商品详情抓取失败，请稍后重试"
_BROWSER_CONTEXT_ERROR_REASON = "浏览器补全上下文启动或运行异常，请稍后重试"


def _is_navigation_error(exc: BaseException | str | None) -> bool:
    """判断异常是否由页面导航/重定向期间执行上下文销毁或目标关闭引起。"""
    text = str(exc or "").lower()
    return any(marker in text for marker in _NAVIGATION_ERROR_MARKERS)


def _user_facing_failure_reason(exc: BaseException | str | None) -> str:
    """把底层异常转换为可读中文原因，避免把 Playwright 英文异常直接展示给用户。"""
    if _is_navigation_error(exc):
        return _NAVIGATION_FAILURE_REASON
    return _GENERIC_FAILURE_REASON


def _safe_wait(page: Any, ms: int) -> None:
    """尽力等待；页面关闭/导航中导致的等待异常忽略，由后续读取重试兜底。"""
    try:
        page.wait_for_timeout(ms)
    except Exception as exc:  # noqa: BLE001 - 等待失败不应中断轮询
        logger.debug("[OzonEnricher] wait_for_timeout(%dms) 异常（忽略继续）: %s", ms, exc)


def _wait_for_challenge_to_clear(page: Any, sku: str) -> None:
    """等待页面离开反爬挑战/重定向完成；导航期间读取 title 抛错时继续轮询。"""
    for _ in range(25):
        _safe_wait(page, 400)
        try:
            current_url = str(getattr(page, "url", "") or "")
            current_title = str(page.title() or "")
        except Exception as exc:
            if _is_navigation_error(exc):
                logger.debug(
                    "[OzonEnricher] SKU %s 等待挑战页期间页面导航中，继续轮询: %s",
                    sku, exc,
                )
                continue
            raise
        if not _is_challenge_url(current_url) and not any(
            marker in current_title.lower() for marker in _CHALLENGE_TITLE_MARKERS
        ):
            break


def _wait_for_state_widgets(page: Any, sku: str) -> int:
    """等待 Ozon 客户端注水完成，返回最后观测到的 state-* 节点数。"""
    widget_count = 0
    for _ in range(20):
        try:
            widget_count = int(
                page.evaluate("() => document.querySelectorAll('[id^=\"state-\"]').length") or 0
            )
        except Exception as exc:
            if _is_navigation_error(exc):
                logger.debug(
                    "[OzonEnricher] SKU %s 等待商品数据节点期间页面导航中，继续轮询: %s",
                    sku, exc,
                )
                widget_count = 0
                _safe_wait(page, 300)
                continue
            raise
        if widget_count >= 10:
            break
        _safe_wait(page, 300)
    return widget_count


def _read_final_page_state(
    page: Any, sku: str
) -> tuple[tuple[str, str, int] | None, Exception | None]:
    """读取最终 URL/title/正文长度；导航期间短退避重试，仍失败返回 (None, 异常)。"""
    last_exc: Exception | None = None
    attempts_used = 0
    for attempt in range(_FINAL_STATE_READ_ATTEMPTS):
        attempts_used = attempt + 1
        try:
            final_url = str(getattr(page, "url", "") or "")
            page_title = str(page.title() or "")
            body_text_length = int(
                page.evaluate(
                    "() => ((document.body && document.body.innerText) || '').trim().length"
                )
                or 0
            )
            return (final_url, page_title, body_text_length), None
        except Exception as exc:
            last_exc = exc
            if not _is_navigation_error(exc):
                break
            logger.debug(
                "[OzonEnricher] SKU %s 读取最终页面状态遇到导航（重试 %d/%d）: %s",
                sku, attempt + 1, _FINAL_STATE_READ_ATTEMPTS, exc,
            )
            if attempt + 1 < _FINAL_STATE_READ_ATTEMPTS:
                _safe_wait(page, _FINAL_STATE_READ_DELAY_MS)
    logger.warning(
        "[OzonEnricher] SKU %s 最终页面状态读取失败（已尝试 %d 次）: %s",
        sku, attempts_used, last_exc,
    )
    return None, last_exc


def _evaluate_with_navigation_retry(
    page: Any, script: str, sku: str, *, attempts: int = _PARSE_EVAL_ATTEMPTS
) -> Any:
    """执行页面解析脚本；导航导致执行上下文销毁时短退避重试，仍失败抛出最后异常。"""
    last_exc: Exception | None = None
    for attempt in range(max(1, attempts)):
        try:
            return page.evaluate(script)
        except Exception as exc:
            last_exc = exc
            if not _is_navigation_error(exc):
                raise
            logger.debug(
                "[OzonEnricher] SKU %s 页面解析脚本执行遇到导航（重试 %d/%d）: %s",
                sku, attempt + 1, attempts, exc,
            )
            if attempt + 1 < attempts:
                _safe_wait(page, _PARSE_EVAL_DELAY_MS)
    assert last_exc is not None
    raise last_exc


def _camoufox_launch(executable_path: str) -> Any:
    """构造 ERP 独立浏览器（Camoufox）启动管理器；智选采集与巡查报价共用同一套参数。"""
    from camoufox.sync_api import Camoufox
    from camoufox import DefaultAddons

    return Camoufox(
        executable_path=executable_path,
        headless=False,
        humanize=True,
        ff_version=135,
        i_know_what_im_doing=True,
        locale="ru-RU",
        os="windows",
        window=(1280, 900),
        exclude_addons=[DefaultAddons.UBO],
        firefox_user_prefs=_CAMOUFOX_PREFS,
    )


def fetch_product_full_detail(sku: str, timeout_sec: int = 35) -> dict[str, Any]:
    """单条 SKU 买家全量多模态数据补全。失败时安全返回空包，不抛出异常。"""
    res = batch_fetch_product_details([sku], timeout_sec=timeout_sec)
    return res.get(str(sku)) or {
        "sku": str(sku),
        "status": "fallback",
        "images": [],
        "videos": [],
        "videoCovers": [],
        "title": "",
        "roofTitle": "",
        "categoryPath": "",
        "description": "",
        "tags": [],
        "characteristics": [],
    }


def batch_fetch_product_details(skus: list[str], timeout_sec: int = 60) -> dict[str, dict[str, Any]]:
    """批量 SKU 买家多模态详情拉取（大图池、视频、长描述、屋顶标题、标签、规格特征与类目路径）。"""
    clean_skus = [str(s).strip() for s in skus if str(s).strip()]
    if not clean_skus:
        return {}

    exe = _resolve_camoufox_executable()
    if not exe:
        logger.warning(
            "[OzonEnricher] 未找到 Camoufox 执行文件 status=no_browser skus=%s，跳过买家详情抓取，使用已有底稿",
            ",".join(clean_skus),
        )
        return {
            s: _empty_enrichment(s, "no_browser", "未找到 Camoufox 执行文件，无法抓取买家详情")
            for s in clean_skus
        }

    results: dict[str, dict[str, Any]] = {}

    with _LOCK:
        try:
            with _camoufox_launch(exe) as browser:
                page = browser.new_page()

                for sku in clean_skus:
                    t0 = time.time()
                    try:
                        url = f"https://www.ozon.ru/product/{sku}/"
                        try:
                            page.goto(url, wait_until="domcontentloaded", timeout=timeout_sec * 1000)
                        except Exception as goto_exc:
                            # 跳转/重定向打断导航（如 ERR_ABORTED、目标被新导航替换）时继续等待页面稳定，
                            # 由后续轮询与最终状态读取决定结果，不直接判整条失败。
                            if not _is_navigation_error(goto_exc):
                                raise
                            logger.debug(
                                "[OzonEnricher] SKU %s goto 遇到导航重定向（继续等待页面稳定）: %s",
                                sku, goto_exc,
                            )
                        _wait_for_challenge_to_clear(page, sku)
                        # 等待 Ozon 客户端注水完成，确保 DOM 中挂载了核心 state-* 节点
                        widget_count = _wait_for_state_widgets(page, sku)
                        _safe_wait(page, 400)

                        # 等待结束后显式识别反爬挑战页，避免继续解析空页面后把拦截误报为普通 partial。
                        state, state_exc = _read_final_page_state(page, sku)
                        if state is None:
                            fallback_url = ""
                            try:
                                fallback_url = str(getattr(page, "url", "") or "")
                            except Exception:  # noqa: BLE001 - 读取失败时仅用于兜底判定
                                fallback_url = ""
                            if _is_challenge_url(fallback_url):
                                blocked_reason = "Ozon 反爬挑战页拦截（页面重定向至验证地址）"
                                results[sku] = _empty_enrichment(sku, "blocked", blocked_reason)
                                logger.warning(
                                    "[OzonEnricher] SKU %s 补全被拦截 status=blocked (耗时 %dms): %s",
                                    sku, int((time.time() - t0) * 1000), blocked_reason,
                                )
                                continue
                            reason = _user_facing_failure_reason(state_exc)
                            results[sku] = _empty_enrichment(sku, "failed", reason)
                            logger.warning(
                                "[OzonEnricher] SKU %s 抓取失败 status=failed: %s（技术细节: %s）",
                                sku, reason, state_exc,
                            )
                            continue
                        final_url, page_title, body_text_length = state
                        blocked_reason = _detect_antibot_challenge(
                            final_url, page_title, widget_count, body_text_length
                        )
                        if blocked_reason:
                            results[sku] = _empty_enrichment(sku, "blocked", blocked_reason)
                            logger.warning(
                                "[OzonEnricher] SKU %s 补全被拦截 status=blocked (耗时 %dms): %s",
                                sku, int((time.time() - t0) * 1000), blocked_reason,
                            )
                            continue

                        js_runner = """
                        (async () => {
                            const collectDomWs = () => {
                                const ws = {};
                                document.querySelectorAll('[id^="state-"]').forEach(el => {
                                    const id = el.id.replace(/^state-/, '').replace(/-default-\\d+$/, '');
                                    const raw = el.getAttribute('data-state') || el.innerText;
                                    if (raw) {
                                        try { ws[id] = JSON.parse(raw); } catch(e) { ws[id] = raw; }
                                    }
                                });
                                return ws;
                            };

                            // 1. Layout 1 from DOM
                            const domWs = collectDomWs();

                            // 2. Layout 2 via fetch using current URL search parameters
                            let pdp2Ws = {};
                            try {
                                const u = new URL(location.href);
                                u.searchParams.set('layout_container', 'pdpPage2column');
                                u.searchParams.set('layout_page_index', '2');
                                const target = encodeURIComponent(u.pathname + u.search);
                                const resp = await fetch('/api/entrypoint-api.bx/page/json/v2?url=' + target, {
                                    headers: { 'Accept': 'application/json', 'x-o3-language': 'zh-Hans' }
                                });
                                if (resp.ok) {
                                    const data = await resp.json();
                                    pdp2Ws = data.widgetStates || {};
                                }
                            } catch(e) {}

                            // 3. 页面注水可能在 layout2 请求期间继续挂载 state-*（如 webGallery），解析前再采集一次补齐
                            Object.assign(domWs, collectDomWs());

                            const parser = __PARSER__;
                            const parsed = parser({ widgetStates: domWs }, { widgetStates: pdp2Ws }) || {};
                            parsed.sku = '__SKU__';
                            return JSON.stringify(parsed);
                        })()
                        """.replace("__SKU__", sku).replace("__PARSER__", _PAGE_PARSE_SCRIPT)

                        raw_json = _evaluate_with_navigation_retry(page, js_runner, sku)
                        item_data = json.loads(raw_json)
                        has_images = bool(item_data.get("images"))
                        has_detail = bool(
                            item_data.get("hasDetailContent")
                            or item_data.get("description")
                            or item_data.get("richContent")
                            or item_data.get("tags")
                            or item_data.get("characteristics")
                        )
                        status = "success" if has_images and has_detail else "partial"
                        item_data["status"] = status
                        if status == "partial":
                            missing = []
                            if not has_images:
                                missing.append("图片")
                            if not has_detail:
                                missing.append("描述/标签/属性")
                            item_data["error"] = "补全不完整，缺少：" + "、".join(missing)
                        results[sku] = item_data
                        cost_ms = int((time.time() - t0) * 1000)
                        if status == "success":
                            logger.info(
                                "[OzonEnricher] SKU %s 全量补全成功 (耗时 %dms): %d 张大图, %d 个视频, 描述 %d 字, %d 个标签, %d 项特征",
                                sku, cost_ms, len(item_data.get("images", [])), len(item_data.get("videos", [])),
                                len(item_data.get("description", "")), len(item_data.get("tags", [])), len(item_data.get("characteristics", []))
                            )
                        else:
                            logger.warning(
                                "[OzonEnricher] SKU %s 补全不完整 status=%s (耗时 %dms): %s；已获取 %d 张大图, 描述 %d 字, %d 个标签, %d 项特征",
                                sku, status, cost_ms, item_data.get("error") or "缺少有效内容",
                                len(item_data.get("images", [])), len(item_data.get("description", "")),
                                len(item_data.get("tags", [])), len(item_data.get("characteristics", [])),
                            )
                    except Exception as exc:
                        logger.warning("[OzonEnricher] SKU %s 抓取失败 status=failed: %s", sku, exc)
                        results[sku] = _empty_enrichment(
                            sku, "failed", _user_facing_failure_reason(exc)
                        )
        except Exception as e:
            logger.warning(
                "[OzonEnricher] 浏览器上下文启动或运行异常 status=error skus=%s: %s",
                ",".join(clean_skus), e,
            )
            for sku in clean_skus:
                if sku not in results:
                    results[sku] = _empty_enrichment(
                        sku, "error", _BROWSER_CONTEXT_ERROR_REASON
                    )

    return results
