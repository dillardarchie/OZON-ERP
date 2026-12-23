"""店铺指标刷新后台任务：迁移、幂等、进度、隔离与重启核对。"""
from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from erp.modules.store import metrics_jobs, service as store_service
from erp.modules.store.models import StoreMetricsRefreshJob
from erp.shared import ozon_client


def _revision(name: str):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rub_body(amount=577.72, currency="RUB"):
    return {
        "result": {
            "cash_flows": [{"currency_code": currency}],
            "details": [{"end_balance_amount": amount}],
        }
    }


def _mock_ozon(monkeypatch, cash_flow_fn):
    monkeypatch.setattr(ozon_client, "get_key_expiry", lambda **_: {"expires_at": "2027-01-01T00:00:00Z"})
    monkeypatch.setattr(
        ozon_client,
        "get_product_limit",
        lambda **_: {
            "data": {
                "daily_create": {"limit": 10, "usage": 1},
                "total": {"limit": 100, "usage": 1},
            }
        },
    )
    monkeypatch.setattr(ozon_client, "list_warehouses", lambda **_: {"warehouses": [], "has_next": False})
    monkeypatch.setattr(ozon_client, "list_cash_flow", cash_flow_fn)


def _create_store(api_client, store_id: str, alias: str, *, client_id=None, api_key="secret-key"):
    response = api_client.post(
        "/api/stores",
        json={
            "storeId": store_id,
            "alias": alias,
            "currency": "CNY",
            "clientId": client_id or store_id,
            "apiKey": api_key,
            "authStatus": "active",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _sync_worker(monkeypatch):
    def _run(job_id, factory, scope, store_id):
        metrics_jobs._run_job(job_id, factory, scope, store_id)

    monkeypatch.setattr(metrics_jobs, "_start_worker", _run)


def _noop_worker(monkeypatch):
    monkeypatch.setattr(metrics_jobs, "_start_worker", lambda *args, **kwargs: None)


def test_store_metrics_jobs_migration_upgrade_downgrade_and_reupgrade():
    revision = _revision("0042_store_metrics_refresh_jobs")
    assert revision.revision == "0042_store_metrics_refresh_jobs"
    assert revision.down_revision == "0041_online_product_status_issues"
    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        revision.upgrade()
        columns = {column["name"] for column in inspect(conn).get_columns("store_metrics_refresh_jobs")}
        assert {
            "id",
            "scope",
            "store_id",
            "status",
            "total",
            "processed",
            "succeeded",
            "failed",
            "error",
            "result_json",
            "created_at",
            "started_at",
            "finished_at",
            "updated_at",
        }.issubset(columns)
        indexes = {
            index["name"]: index["column_names"]
            for index in inspect(conn).get_indexes("store_metrics_refresh_jobs")
        }
        assert indexes["ix_store_metrics_refresh_jobs_scope_status_created_at"] == [
            "scope",
            "status",
            "created_at",
        ]
        assert indexes["ix_store_metrics_refresh_jobs_store_id_status_created_at"] == [
            "store_id",
            "status",
            "created_at",
        ]
        conn.exec_driver_sql(
            "INSERT INTO store_metrics_refresh_jobs(id, scope, status, result_json) "
            "VALUES ('job-1', 'all', 'queued', '{}')"
        )
        assert conn.exec_driver_sql(
            "SELECT scope, status, total, processed, succeeded, failed "
            "FROM store_metrics_refresh_jobs WHERE id='job-1'"
        ).one() == ("all", "queued", 0, 0, 0, 0)

        revision.downgrade()
        assert "store_metrics_refresh_jobs" not in inspect(conn).get_table_names()

        revision.upgrade()
        assert "result_json" in {
            column["name"] for column in inspect(conn).get_columns("store_metrics_refresh_jobs")
        }
        conn.exec_driver_sql(
            "INSERT INTO store_metrics_refresh_jobs(id, scope, status) "
            "VALUES ('job-2', 'store', 'running')"
        )
        assert conn.exec_driver_sql(
            "SELECT scope FROM store_metrics_refresh_jobs"
        ).scalar_one() == "store"


def test_create_job_idempotent_active_and_new_after_terminal(api_env, monkeypatch):
    client = api_env["client"]
    factory = api_env["factory"]
    _noop_worker(monkeypatch)
    store = _create_store(client, "580015", "AI-15")

    first = client.post("/api/stores/metrics-refresh-jobs", json={"storeId": store["id"]})
    assert first.status_code == 202, first.text
    payload = first.json()
    assert payload["jobId"] and payload["scope"] == "store"
    assert payload["storePk"] == store["id"] and payload["status"] == "queued"
    assert payload["total"] == 1 and payload["processed"] == 0

    second = client.post("/api/stores/metrics-refresh-jobs", json={"storeId": store["id"]})
    assert second.status_code == 202
    assert second.json()["jobId"] == payload["jobId"]

    all_job = client.post("/api/stores/metrics-refresh-jobs", json={})
    assert all_job.status_code == 202
    assert all_job.json()["jobId"] != payload["jobId"]
    assert all_job.json()["scope"] == "all"

    active = client.get("/api/stores/metrics-refresh-jobs/active")
    assert active.status_code == 200
    assert {item["jobId"] for item in active.json()["items"]} == {
        payload["jobId"],
        all_job.json()["jobId"],
    }

    with factory() as db:
        job = db.get(StoreMetricsRefreshJob, payload["jobId"])
        job.status = "succeeded"
        db.commit()

    third = client.post("/api/stores/metrics-refresh-jobs", json={"storeId": store["id"]})
    assert third.status_code == 202
    assert third.json()["jobId"] != payload["jobId"]

    latest = client.get(
        "/api/stores/metrics-refresh-jobs/latest",
        params={"scope": "store", "storeId": store["id"]},
    )
    assert latest.status_code == 200
    assert latest.json()["jobId"] == third.json()["jobId"]
    assert client.get("/api/stores/metrics-refresh-jobs/not-found").status_code == 404
    assert client.post("/api/stores/metrics-refresh-jobs", json={"storeId": 999999}).status_code == 404
    assert client.get("/api/stores/metrics-refresh-jobs/latest", params={"scope": "bad"}).status_code == 422


def test_single_store_job_refreshes_ai15_and_never_exposes_secret(api_client, db_session, monkeypatch):
    store = _create_store(api_client, "580015", "AI-15", api_key="secret-ai-15")
    db_session.commit()
    _sync_worker(monkeypatch)
    _mock_ozon(monkeypatch, lambda *_a, **_k: _rub_body(12.67, "RUB"))

    response = api_client.post("/api/stores/metrics-refresh-jobs", json={"storeId": store["id"]})
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "succeeded"
    assert body["scope"] == "store" and body["storePk"] == store["id"]
    assert body["total"] == 1 and body["processed"] == 1
    assert body["succeeded"] == 1 and body["failed"] == 0 and body["percent"] == 100
    result = body["result"]["results"][0]
    assert result["alias"] == "AI-15"
    assert result["ok"] is True and result["balanceOk"] is True
    assert result["balanceCurrency"] == "RUB"
    assert result["balanceCnyAmount"] == 1.01
    assert result["balanceRateSource"] == "pricing_config"
    assert "secret-ai-15" not in response.text
    assert "apiKey" not in response.text and "api_key" not in response.text

    polled = api_client.get(f"/api/stores/metrics-refresh-jobs/{body['jobId']}")
    assert polled.status_code == 200
    assert polled.json()["status"] == "succeeded"

    listed = api_client.get("/api/stores").json()["list"]
    assert listed[0]["balanceAmount"] == 12.67
    assert listed[0]["balanceCurrency"] == "RUB"
    assert listed[0]["metricsError"] is None


def test_all_stores_job_partial_failure_keeps_cached_balance(api_client, db_session, monkeypatch):
    first = _create_store(api_client, "580015", "AI-15", client_id="client-15")
    second = _create_store(api_client, "580016", "AI-16", client_id="client-16")
    db_session.commit()
    _mock_ozon(monkeypatch, lambda *_a, **_k: _rub_body(577.72, "RUB"))
    seeded = store_service.fetch_store_metrics(db_session, second["id"])
    assert seeded["balanceCurrency"] == "RUB"
    db_session.commit()

    def cash_flow(_from, _to, *, client_id=None, api_key=None):
        if client_id == "client-16":
            raise RuntimeError("balance upstream 500")
        return _rub_body(12.67, "RUB")

    _mock_ozon(monkeypatch, cash_flow)
    _sync_worker(monkeypatch)
    response = api_client.post("/api/stores/metrics-refresh-jobs", json={})
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["scope"] == "all"
    assert body["status"] == "partial"
    assert body["total"] == 2 and body["processed"] == 2
    assert body["succeeded"] == 1 and body["failed"] == 1
    by_alias = {item["alias"]: item for item in body["result"]["results"]}
    assert by_alias["AI-15"]["ok"] is True
    assert by_alias["AI-15"]["balanceCnyAmount"] == 1.01
    assert by_alias["AI-16"]["ok"] is False
    assert "balance upstream 500" in by_alias["AI-16"]["balanceError"]
    assert "AI-16" in body["error"] and "balance upstream 500" in body["error"]

    db_session.expire_all()
    failed_row = db_session.get(store_service.Store, second["id"])
    assert failed_row.balance_amount == 577.72
    assert failed_row.balance_currency == "RUB"
    assert "balance:" in failed_row.metrics_error and "balance upstream 500" in failed_row.metrics_error


def test_missing_credentials_and_progress_dto(api_env, monkeypatch):
    client = api_env["client"]
    factory = api_env["factory"]
    _sync_worker(monkeypatch)
    store = _create_store(client, "580017", "AI-17", api_key="")

    response = client.post("/api/stores/metrics-refresh-jobs", json={"storeId": store["id"]})
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "failed" and body["failed"] == 1
    assert "API 凭证" in body["result"]["results"][0]["error"]

    with factory() as db:
        db.add(
            StoreMetricsRefreshJob(
                id="job-progress",
                scope="all",
                store_id=None,
                status="running",
                total=6,
                processed=2,
                succeeded=1,
                failed=1,
                error="",
                result_json={"targets": [], "results": []},
            )
        )
        db.commit()
    progress = client.get("/api/stores/metrics-refresh-jobs/job-progress").json()
    assert progress["total"] == 6 and progress["processed"] == 2
    assert progress["percent"] == 33
    assert progress["heartbeatAt"]


def test_active_jobs_restore_then_restart_marks_interrupted(api_env, monkeypatch):
    client = api_env["client"]
    factory = api_env["factory"]
    _noop_worker(monkeypatch)
    store = _create_store(client, "580018", "AI-18")

    created = client.post("/api/stores/metrics-refresh-jobs", json={"storeId": store["id"]}).json()
    restored = client.get("/api/stores/metrics-refresh-jobs/active").json()["items"]
    assert [item["jobId"] for item in restored] == [created["jobId"]]

    assert metrics_jobs.mark_interrupted(factory) == 1
    polled = client.get(f"/api/stores/metrics-refresh-jobs/{created['jobId']}").json()
    assert polled["status"] == "interrupted"
    assert "服务重启" in polled["error"]
    assert client.get("/api/stores/metrics-refresh-jobs/active").json()["items"] == []

    retried = client.post("/api/stores/metrics-refresh-jobs", json={"storeId": store["id"]}).json()
    assert retried["jobId"] != created["jobId"]
