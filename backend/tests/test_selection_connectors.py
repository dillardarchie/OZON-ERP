from copy import deepcopy
import json
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from erp.core.database import Base, get_session
from erp.modules.selection import service
from erp.modules.selection.models import (SelectionAsset, SelectionConnector, SelectionInquiryConfig,
                                          SelectionObservation, SelectionSafetyConfig, SelectionSource)
from erp.modules.selection.router import router


def event(revision=1, sku="990000000001"):
    return {"event_id": str(uuid4()), "adapter": "bcs.smart_selection.v264", "operation": "upsert",
            "observed_at": f"2026-09-20T12:{revision:02d}:00+08:00",
            "source": {"app_version": "2.6.4", "task_id": "task-a", "row_id": sku, "revision": revision},
            "data": {"product_sku": sku, "product_name": "测试商品", "category": "玩具/积木",
                     "product_link": "https://www.ozon.ru/product/990000000001/",
                     "length_mm": 100, "width_mm": 80, "height_mm": 50, "weight": 200,
                     "offer_id": "990000000002", "product_price": "23.80", "domestic_freight": "5",
                     "commission_fee_scale": "18.0", "profit_rate": "71.56", "reply_status": "未回盘",
                     "cny_to_rub": "12.737", "label_fee": "1.5", "ad_fee_rate": "6.0",
                     "other_fee_rate": "1.0", "target_profit_rate": "20.0", "target_profit": "30"}}


def send(client, *events, token, connector):
    return client.post("/api/selection/intake/v1/batches", headers={"Authorization": f"Bearer {token}"},
                       json={"schema_version": "1.0", "connector_id": connector,
                             "batch_id": str(uuid4()), "events": list(events)})


def create(client, name="1号机", note="旧备注"):
    response = client.post("/api/selection/connectors", json={"name": name, "note": note})
    assert response.status_code == 200
    return response.json()


@pytest.fixture()
def connector_env(monkeypatch):
    # 空注册表环境：改 ID 后旧 ID 不会回退到 .env 旧配置，便于断言旧 ID 已失效。
    monkeypatch.setenv("GEEKOZON_SELECTION_CONNECTORS", "{}")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    tables = [SelectionAsset.__table__, SelectionSource.__table__, SelectionObservation.__table__,
              SelectionInquiryConfig.__table__, SelectionSafetyConfig.__table__,
              SelectionConnector.__table__]
    Base.metadata.create_all(engine, tables=tables)
    factory = sessionmaker(engine, expire_on_commit=False)

    def session_dependency():
        with factory() as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session] = session_dependency
    with TestClient(app) as client:
        yield client, factory
    engine.dispose()


def test_update_connector_name_note_and_enabled_compat(connector_env):
    client, _ = connector_env
    created = create(client)
    connector_id, token = created["connector_id"], created["token"]

    updated = client.put(f"/api/selection/connectors/{connector_id}",
                         json={"name": "1号机-新", "note": "操作人：张三"})
    assert updated.status_code == 200
    body = updated.json()
    assert body["name"] == "1号机-新"
    assert body["note"] == "操作人：张三"
    assert body["connector_id"] == connector_id
    assert body["token"] == token
    assert body["enabled"] is True

    disabled = client.put(f"/api/selection/connectors/{connector_id}", json={"enabled": False}).json()
    assert disabled["enabled"] is False
    assert disabled["name"] == "1号机-新" and disabled["note"] == "操作人：张三"
    assert disabled["token"] == token

    enabled = client.put(f"/api/selection/connectors/{connector_id}", json={"enabled": True}).json()
    assert enabled["enabled"] is True

    renamed = client.put(f"/api/selection/connectors/{connector_id}", json={"name": "仅改名称"}).json()
    assert renamed["name"] == "仅改名称"
    assert renamed["note"] == "操作人：张三"
    assert renamed["connector_id"] == connector_id
    assert renamed["token"] == token


def test_update_connector_id_migrates_observations_and_keeps_token(connector_env):
    client, factory = connector_env
    created = create(client)
    old_id, token = created["connector_id"], created["token"]
    first = event()
    assert send(client, first, token=token, connector=old_id).json()["results"][0]["status"] == "created"

    with factory() as session:
        before = session.get(SelectionConnector, old_id)
        old_hash, old_cipher = before.token_hash, before.token_cipher
        assert before.event_count == 1
        assert session.scalar(select(func.count()).select_from(SelectionObservation)
                              .where(SelectionObservation.connector_id == old_id)) == 1

    new_id = str(uuid4())
    response = client.put(f"/api/selection/connectors/{old_id}",
                          json={"connector_id": new_id.upper()})
    assert response.status_code == 200
    body = response.json()
    assert body["connector_id"] == new_id
    assert body["token"] == token
    assert body["eventCount"] == 1
    assert body["lastSeenAt"] is not None
    assert body["lastBatchAt"] is not None

    with factory() as session:
        assert session.get(SelectionConnector, old_id) is None
        row = session.get(SelectionConnector, new_id)
        assert row is not None
        assert row.token_hash == old_hash and row.token_cipher == old_cipher
        assert row.event_count == 1
        assert session.scalar(select(func.count()).select_from(SelectionObservation)
                              .where(SelectionObservation.connector_id == old_id)) == 0
        assert session.scalar(select(func.count()).select_from(SelectionObservation)
                              .where(SelectionObservation.connector_id == new_id)) == 1

    listed = client.get("/api/selection/connectors").json()["list"]
    assert [item["connector_id"] for item in listed] == [new_id]
    options = client.get("/api/selection/filter-options").json()["connectors"]
    assert [item["connector_id"] for item in options] == [new_id]

    # 旧 ID 已失效，新 ID + 原令牌可继续入库；历史记录已迁移到新 ID 下。
    assert send(client, event(2), token=token, connector=old_id).status_code == 503
    assert send(client, event(2), token=token, connector=new_id).json()["results"][0]["status"] == "updated"
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(SelectionObservation)
                              .where(SelectionObservation.connector_id == new_id)) == 2


def test_update_connector_id_validation_and_conflicts(connector_env):
    client, factory = connector_env
    first = create(client, "1号机")
    second = create(client, "2号机")
    first_id, second_id = first["connector_id"], second["connector_id"]
    assert send(client, event(), token=first["token"], connector=first_id).status_code == 200

    duplicate = client.put(f"/api/selection/connectors/{first_id}", json={"connector_id": second_id})
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "连接器 ID 已存在"

    invalid = client.put(f"/api/selection/connectors/{first_id}", json={"connector_id": "not-a-uuid"})
    assert invalid.status_code == 422
    assert invalid.json()["detail"] == "连接器 ID 必须是有效的 UUID"

    unknown = client.put(f"/api/selection/connectors/{uuid4()}", json={"connector_id": str(uuid4())})
    assert unknown.status_code == 404

    # 失败不改变原连接器和历史记录。
    with factory() as session:
        assert session.get(SelectionConnector, first_id) is not None
        assert session.get(SelectionConnector, second_id) is not None
        assert session.scalar(select(func.count()).select_from(SelectionObservation)
                              .where(SelectionObservation.connector_id == first_id)) == 1

    # 传回自身 ID（大小写不同但规范化后相同）视为无变化。
    same = client.put(f"/api/selection/connectors/{first_id}", json={"connector_id": first_id.upper()})
    assert same.status_code == 200
    assert same.json()["connector_id"] == first_id

    with factory() as session:
        with pytest.raises(ValueError, match="连接器 ID 必须是有效的 UUID"):
            service.update_connector(session, first_id, new_connector_id="bad")
        with pytest.raises(ValueError, match="连接器 ID 已存在"):
            service.update_connector(session, first_id, new_connector_id=second_id)


def test_connector_id_change_then_rotate_and_delete(connector_env):
    client, factory = connector_env
    created = create(client)
    old_id, token = created["connector_id"], created["token"]
    assert send(client, event(), token=token, connector=old_id).status_code == 200
    new_id = str(uuid4())
    assert client.put(f"/api/selection/connectors/{old_id}", json={"connector_id": new_id}).status_code == 200

    assert client.post(f"/api/selection/connectors/{old_id}/rotate").status_code == 404
    rotated = client.post(f"/api/selection/connectors/{new_id}/rotate")
    assert rotated.status_code == 200
    new_token = rotated.json()["token"]
    assert new_token and new_token != token
    with factory() as session:
        assert session.get(SelectionConnector, new_id).token_hash != ""

    assert send(client, event(2), token=token, connector=new_id).status_code == 403
    assert send(client, event(2), token=new_token, connector=new_id).json()["results"][0]["status"] == "updated"

    assert client.delete(f"/api/selection/connectors/{old_id}").status_code == 404
    deleted = client.delete(f"/api/selection/connectors/{new_id}")
    assert deleted.status_code == 200 and deleted.json() == {"deleted": True}
    assert client.get("/api/selection/connectors").json()["list"] == []
    assert client.post(f"/api/selection/connectors/{new_id}/rotate").status_code == 404
    assert send(client, event(3), token=new_token, connector=new_id).status_code == 503
