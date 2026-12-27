from __future__ import annotations

import time
from threading import Event

import pytest
from pydantic import ValidationError

from erp.core.jobs import JobStore
from erp.modules.selection import service as selection_service
from erp.modules.selection.enrichment import BrowserTabEnrichmentProvider, CamoufoxEnrichmentProvider
from erp.modules.selection.schemas import ToCatalogRequest
from erp.shared.browser_tab import TabResult, TabVerification
from tests.test_attribute_status import _create_selection_asset, _enriched_payload, _forbid_network
from tests.test_publish_attributes_pipeline import _seed_category


class _FakePort:
    def __init__(self, results, *, waiting=False):
        self.results = results
        self.waiting = waiting
        self.calls = []

    def run_job(self, spec, on_state=None):
        self.calls.append(spec)
        sku = spec.url.rstrip("/").split("/")[-1]
        if self.waiting and on_state is not None:
            on_state(
                "waiting_verification",
                TabVerification(need_human=True, reason="antibot_challenge", message="完成浏览器验证后继续", sku=sku, tab_url=spec.url),
            )
        return self.results[sku]


class _SyncJobs:
    def __init__(self):
        self.results = {}
        self.progress = []

    def submit(self, module, title, worker):
        job_id = f"job-{len(self.results) + 1}"

        def report_progress(completed, total, partial_result=None):
            self.progress.append(partial_result)

        self.results[job_id] = worker(report_progress)
        return {"id": job_id, "status": "completed"}


def _complete_result(sku):
    return TabResult(ok=True, status="success", data={"sku": sku, **_enriched_payload()})


def test_collect_mode_defaults_and_validates():
    assert ToCatalogRequest(ids=["asset-1"]).collectMode == "camoufox"
    assert ToCatalogRequest(ids=["asset-1"], collectMode="browser_tab").collectMode == "browser_tab"
    with pytest.raises(ValidationError):
        ToCatalogRequest(ids=["asset-1"], collectMode="other")


def test_browser_tab_provider_injects_fake_port_and_preserves_shape():
    port = _FakePort({"5068825422": _complete_result("5068825422")})
    result = BrowserTabEnrichmentProvider(port=port).fetch(["5068825422"])
    assert result["5068825422"]["status"] == "success"
    assert result["5068825422"]["images"]
    assert result["5068825422"]["description"]
    assert port.calls[0].close_on_finish is True


@pytest.mark.parametrize("status", ["blocked", "failed", "not_found"])
def test_browser_tab_provider_keeps_blocked_and_failed_status(status):
    port = _FakePort({"5068825422": TabResult(ok=False, status=status, error=f"{status} reason")})
    result = BrowserTabEnrichmentProvider(port=port).fetch(["5068825422"])
    assert result["5068825422"]["status"] == status
    assert result["5068825422"]["error"] == f"{status} reason"


def test_submit_browser_tab_success_uses_provider_and_creates_product(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(db_session)
    db_session.commit()
    provider = type("Provider", (), {"fetch": lambda self, skus, on_state=None: {skus[0]: {"sku": skus[0], **_enriched_payload()}}})()
    monkeypatch.setattr("erp.modules.selection.enrichment.provider_for_mode", lambda mode: provider)
    jobs = _SyncJobs()
    monkeypatch.setattr("erp.core.jobs.jobs", jobs)

    submitted = selection_service.submit_assets_to_catalog([asset.id], collect_mode="browser_tab")
    result = jobs.results[submitted["jobId"]]
    assert result["converted"] == 1
    assert result["skipped"] == 0
    assert result["collectMode"] == "browser_tab"


@pytest.mark.parametrize("status", ["blocked", "failed", "not_found"])
def test_submit_browser_tab_failure_skips_without_draft(api_env, db_session, monkeypatch, status):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    asset = _create_selection_asset(db_session)
    db_session.commit()
    provider = type("Provider", (), {"fetch": lambda self, skus, on_state=None: {skus[0]: {"sku": skus[0], "status": status, "error": status}}})()
    monkeypatch.setattr("erp.modules.selection.enrichment.provider_for_mode", lambda mode: provider)
    jobs = _SyncJobs()
    monkeypatch.setattr("erp.core.jobs.jobs", jobs)

    submitted = selection_service.submit_assets_to_catalog([asset.id], collect_mode="browser_tab")
    result = jobs.results[submitted["jobId"]]
    assert result["converted"] == 0
    assert result["skipped"] == 1
    assert result["skippedProducts"][0]["status"] == status


def test_waiting_verification_job_status_recovers_to_running(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    started = Event()
    running = Event()
    verification_release = Event()
    finish = Event()

    def worker(report):
        report(0, 1, {"stage": "waiting_verification", "message": "完成浏览器验证"})
        started.set()
        verification_release.wait(5)
        report(0, 1, {"stage": "enriching", "message": "继续采集"})
        running.set()
        finish.wait(5)
        return {"ok": True}

    job = store.submit("selection", "tab collect", worker)
    assert started.wait(2)
    waiting = store.get(job["id"])
    assert waiting["status"] == "waiting_verification"
    assert waiting["partial_result"]["stage"] == "waiting_verification"
    verification_release.set()
    assert running.wait(2)
    assert store.get(job["id"])["status"] == "running"
    finish.set()
    deadline = time.time() + 3
    while time.time() < deadline:
        current = store.get(job["id"])
        if current["status"] == "completed":
            break
        time.sleep(0.02)
    assert store.get(job["id"])["status"] == "completed"


def test_default_provider_remains_camoufox():
    assert isinstance(CamoufoxEnrichmentProvider(), CamoufoxEnrichmentProvider)


def test_browser_tab_provider_emits_collecting_progress_for_each_sku():
    port = _FakePort({"111": _complete_result("111"), "222": _complete_result("222")})
    events = []
    result = BrowserTabEnrichmentProvider(port=port).fetch(
        ["111", "222"], on_state=lambda stage, value: events.append((stage, value))
    )
    assert result["111"]["status"] == "success"
    assert result["222"]["status"] == "success"
    assert events == [
        ("collecting", {"processed": 0, "total": 2, "currentSku": "111"}),
        ("collecting", {"processed": 1, "total": 2, "currentSku": "222"}),
    ]


def test_submit_reports_waiting_verification_processed_index_and_recovery(api_env, db_session, monkeypatch):
    _forbid_network(monkeypatch)
    _seed_category(db_session)
    first = _create_selection_asset(db_session, asset_id="asset-tab-1", sku="111", offer_id="777000111")
    second = _create_selection_asset(db_session, asset_id="asset-tab-2", sku="222", offer_id="777000112")
    db_session.commit()
    seen_skus = []

    class StatefulProvider:
        def fetch(self, skus, on_state=None):
            seen_skus.extend(skus)
            assert len(skus) == 2
            on_state("collecting", {"processed": 0, "total": 2, "currentSku": skus[0]})
            on_state(
                "waiting_verification",
                TabVerification(
                    need_human=True, reason="antibot_challenge", message="请在浏览器标签页中完成 Ozon 验证",
                    sku=skus[0], tab_url=f"https://www.ozon.ru/product/{skus[0]}/",
                ),
            )
            # 人工验证通过：浏览器标签页恢复 READY，作业退出 waiting_verification。
            on_state("running", None)
            on_state("collecting", {"processed": 1, "total": 2, "currentSku": skus[1]})
            return {sku: {"sku": sku, **_enriched_payload()} for sku in skus}

    monkeypatch.setattr("erp.modules.selection.enrichment.provider_for_mode", lambda mode: StatefulProvider())
    jobs = _SyncJobs()
    monkeypatch.setattr("erp.core.jobs.jobs", jobs)

    submitted = selection_service.submit_assets_to_catalog([first.id, second.id], collect_mode="browser_tab")
    result = jobs.results[submitted["jobId"]]
    assert result["converted"] == 2
    assert result["collectMode"] == "browser_tab"
    assert len(result["verificationSummary"]) == 1
    assert result["verificationSummary"][0]["needHuman"] is True
    assert result["verificationSummary"][0]["sku"] == seen_skus[0]

    waiting = [item for item in jobs.progress if item and item.get("stage") == "waiting_verification"]
    assert len(waiting) == 1
    assert waiting[0]["processed"] == 0
    assert waiting[0]["total"] == 2
    assert waiting[0]["currentSku"] == seen_skus[0]
    assert waiting[0]["verification"]["reason"] == "antibot_challenge"
    assert waiting[0]["message"] == "请在浏览器标签页中完成 Ozon 验证"

    collecting = [item for item in jobs.progress if item and item.get("stage") == "collecting"]
    # 首个 SKU 开始 → 验证通过恢复 → 第二个 SKU 开始
    assert [item["processed"] for item in collecting] == [0, 0, 1]
    assert [item["currentSku"] for item in collecting] == [seen_skus[0], seen_skus[0], seen_skus[1]]
    assert all(item["total"] == 2 for item in collecting)


def test_orca_browser_tab_port_emits_ready_recovery_after_human_verification():
    from types import SimpleNamespace

    from erp.shared.browser_tab import TabJobSpec
    from erp.shared.browser_tab.client import OrcaBrowserTabPort
    from erp.shared.browser_tab_bridge import TabState

    class FakeBridge:
        def __init__(self):
            self.on_state = None
            self.closed = []

        def open_product_tab(self, *, url):
            self.url = url
            return SimpleNamespace(page_id="page-1")

        def wait_until_ready(self, page_id, *, expected_sku, ready_timeout, human_timeout):
            snapshot = SimpleNamespace(url=self.url)
            self.on_state(TabState.OPENING, snapshot)
            self.on_state(TabState.WAITING_HUMAN, snapshot)
            self.on_state(TabState.OPENING, snapshot)
            self.on_state(TabState.READY, snapshot)
            return snapshot

        def extract_product(self, page_id, sku):
            return {"sku": sku, "images": ["https://cdn.example/1.jpg"], "description": "desc", "tags": ["t"]}

        def close_tab(self, page_id):
            self.closed.append(page_id)

    bridge = FakeBridge()
    port = OrcaBrowserTabPort(bridge_factory=lambda: bridge, human_timeout=1)
    events = []
    result = port.run_job(
        TabJobSpec(url="https://www.ozon.ru/product/5068825422/"),
        on_state=lambda stage, value: events.append((stage, value)),
    )
    assert result.ok is True
    assert result.status == "success"
    assert [stage for stage, _ in events] == ["waiting_verification", "running"]
    assert events[0][1].need_human is True
    assert events[0][1].sku == "5068825422"
    assert events[0][1].tab_url == "https://www.ozon.ru/product/5068825422/"
    assert events[1][1] is None
    assert bridge.closed == ["page-1"]
