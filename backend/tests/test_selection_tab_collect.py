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
