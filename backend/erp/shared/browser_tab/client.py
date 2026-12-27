from __future__ import annotations

import logging
from typing import Any, Callable

from ..browser_tab_bridge import (
    ERR_CAPTCHA, ERR_CLI_UNAVAILABLE, ERR_NOT_FOUND, OrcaTabBridge, TabBridgeError,
    TabState, extract_sku_from_product_url, validate_product_url,
)
from ..ozon_page_parser import parse_product_page_payload
from .contracts import BrowserTabPort, OnTabState, TabJobSpec, TabResult, TabVerification

logger = logging.getLogger("erp.browser_tab")


class OrcaBrowserTabPort:
    def __init__(
        self,
        bridge_factory: Callable[[], OrcaTabBridge] | None = None,
        *,
        human_timeout: float = 180,
    ) -> None:
        self.bridge_factory = bridge_factory or OrcaTabBridge
        self.human_timeout = human_timeout

    def run_job(self, spec: TabJobSpec, on_state: OnTabState | None = None) -> TabResult:
        try:
            target = validate_product_url(spec.url)
            sku = extract_sku_from_product_url(target)
        except TabBridgeError as exc:
            return TabResult(ok=False, status="failed", error=exc.message)

        handle = None

        def state_cb(state: TabState, snapshot: Any = None) -> None:
            if on_state is None:
                return
            if state is TabState.WAITING_HUMAN:
                verification = TabVerification(
                    need_human=True, reason="antibot_challenge",
                    message="请在浏览器标签页中完成 Ozon 验证", sku=sku,
                    tab_url=getattr(snapshot, "url", None),
                )
                on_state("waiting_verification", verification)
            elif state is TabState.READY:
                # 人工验证通过后恢复普通采集状态，让等待中的作业退出 waiting_verification。
                on_state("running", None)

        bridge = self.bridge_factory()
        bridge.on_state = state_cb

        try:
            handle = bridge.open_product_tab(url=target)
            bridge.wait_until_ready(
                handle.page_id, expected_sku=sku,
                ready_timeout=spec.timeout_sec, human_timeout=self.human_timeout,
            )
            raw = bridge.extract_product(handle.page_id, sku)
            data = parse_product_page_payload(raw, sku)
            status = str(data.get("status") or "failed")
            ok = status in {"success", "partial"}
            return TabResult(ok=ok, status=status if status in {"success", "partial"} else "failed", data=data, error=data.get("error"))
        except TabBridgeError as exc:
            if exc.code == ERR_CAPTCHA:
                verification = TabVerification(need_human=True, reason="verification_timeout", message=exc.message, sku=sku, tab_url=target)
                if on_state is not None:
                    on_state("waiting_verification", verification)
                return TabResult(ok=False, status="blocked", error=exc.message, verification=verification)
            status = "no_browser" if exc.code == ERR_CLI_UNAVAILABLE else "not_found" if exc.code == ERR_NOT_FOUND else "failed"
            return TabResult(ok=False, status=status, error=exc.message)
        except Exception as exc:  # pragma: no cover - defensive adapter boundary
            logger.warning("browser tab job failed sku=%s: %s", sku, exc)
            return TabResult(ok=False, status="error", error="浏览器标签页采集异常")
        finally:
            if handle is not None and spec.close_on_finish:
                bridge.close_tab(handle.page_id)


def default_browser_tab_port() -> BrowserTabPort:
    return OrcaBrowserTabPort()
