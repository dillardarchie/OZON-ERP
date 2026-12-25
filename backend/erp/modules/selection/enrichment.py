from __future__ import annotations

from typing import Callable, Protocol

from ...shared.browser_tab import BrowserTabPort, TabJobSpec, TabVerification, default_browser_tab_port


class EnrichmentProvider(Protocol):
    def fetch(self, skus: list[str], on_state: Callable[[str, TabVerification | dict | None], None] | None = None) -> dict[str, dict]:
        ...


class CamoufoxEnrichmentProvider:
    def fetch(self, skus: list[str], on_state=None) -> dict[str, dict]:
        from ...shared.ozon_enricher import batch_fetch_product_details

        return batch_fetch_product_details(skus)


class BrowserTabEnrichmentProvider:
    def __init__(self, port: BrowserTabPort | None = None, port_factory: Callable[[], BrowserTabPort] | None = None) -> None:
        self.port = port
        self.port_factory = port_factory or default_browser_tab_port

    def fetch(self, skus: list[str], on_state=None) -> dict[str, dict]:
        port = self.port or self.port_factory()
        results: dict[str, dict] = {}
        total = len(skus)
        for index, sku in enumerate(skus):
            spec = TabJobSpec(url=f"https://www.ozon.ru/product/{sku}/", extract_script_id="ozon_product", close_on_finish=True)
            if on_state is not None:
                # processed 表示当前 SKU 之前已处理的商品数（0 起始），前端据此显示“第 x/y 个商品”。
                on_state("collecting", {"processed": index, "total": total, "currentSku": sku})
            def state(stage, verification, current_sku=sku):
                if on_state is not None:
                    on_state(stage, verification)
            result = port.run_job(spec, state)
            item = dict(result.data or {})
            item.setdefault("sku", sku)
            item.setdefault("status", result.status)
            if result.error and not item.get("error"):
                item["error"] = result.error
            if result.verification is not None:
                item["verification"] = result.verification.model_dump(by_alias=True)
            results[sku] = item
        return results


def provider_for_mode(collect_mode: str, *, browser_tab_port: BrowserTabPort | None = None) -> EnrichmentProvider:
    if collect_mode == "browser_tab":
        return BrowserTabEnrichmentProvider(port=browser_tab_port)
    return CamoufoxEnrichmentProvider()
