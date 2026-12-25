"""踢跟卖：清单/PSD/配置/执行（诚实失败）/进度/记录。"""
from __future__ import annotations

import hashlib

from sqlalchemy import select

from erp.core import config as core_config
from erp.modules.patrol import kick
from erp.modules.patrol.models import (
    PatrolKickItem, PatrolKickRecord, PatrolKickRun, PatrolOperationLog, PatrolProduct,
    PatrolPsdFile, PatrolSetting,
)
from erp.modules.pricing.models import PricingConfig
from erp.modules.store.models import OzonSellerShop, Store
from erp.shared.security import encrypt_secret


def _store(db, store_id="shop-1", alias="店铺一", currency="CNY", *, client_id=None, api_key=None):
    store = Store(
        store_id=store_id, alias=alias, currency=currency, client_id=client_id,
        api_key=encrypt_secret(api_key) if api_key else None,
        auth_status="active" if (api_key or client_id) else "pending",
    )
    db.add(store)
    db.flush()
    return store


def _product(db, store, **kw):
    data = {
        "store_pk": store.id, "store_id": store.store_id, "shop_name": store.alias,
        "care_status": "0", "patrol_status": "0", "patrol_staos": "0",
        "currency_code": store.currency, "filter": "IN_SALE",
    }
    data.update(kw)
    row = PatrolProduct(**data)
    db.add(row)
    db.flush()
    return row


def _bind_cookie(db, store):
    db.add(OzonSellerShop(
        shop_name=store.alias, client_id=store.client_id or store.store_id,
        cookie_header="session=bound", profile_dir="test-profile", ck_status="active",
    ))


def _kick_map(client):
    rows = client.get("/api/patrol/kick/list", params={"page": 1, "pageSize": 100}).json()["items"]
    return {row["userShopId"]: row for row in rows}


def test_kick_add_list_dedupe_delete_and_refresh(api_env, db_session):
    client = api_env["client"]
    store = _store(db_session)
    p1 = _product(db_session, store, product_id="9001", sku="30101", offer_id="OFF-1", name="One",
                  image="https://img/1.jpg", xh="M-1", price=100, patrol_number=2)
    p2 = _product(db_session, store, product_id="9002", sku="30102", offer_id="OFF-2", name="Two",
                  price=50, patrol_number=None)
    p3 = _product(db_session, store, product_id="9003", sku="30103", offer_id="OFF-3", name="Three",
                  price=30, patrol_number=0)
    p4 = _product(db_session, store, product_id="9004", sku="30104", offer_id="OFF-4", name="Four",
                  filter="TO_SUPPLY", price=20)
    db_session.commit()

    added = client.post("/api/patrol/kick/batch-add",
                        json={"productIds": [p1.id, p2.id, p4.id, p1.id]})
    assert added.status_code == 200, added.text
    assert added.json() == {"added": 2, "duplicates": 1, "skipped": 1}
    again = client.post("/api/patrol/kick/batch-add",
                        json={"productIds": [p1.id, p2.id, p4.id, p1.id]})
    assert again.json() == {"added": 0, "duplicates": 3, "skipped": 1}
    assert client.post("/api/patrol/kick/batch-add", json={"productIds": []}).status_code == 422
    assert client.post("/api/patrol/kick/batch-add", json={"productIds": [99999]}).json() == {
        "added": 0, "duplicates": 0, "skipped": 1,
    }

    listing = client.get("/api/patrol/kick/list").json()
    assert listing["total"] == 2 and listing["page"] == 1 and listing["pageSize"] == 10
    by_user = {row["userShopId"]: row for row in listing["items"]}
    row1 = by_user[p1.id]
    assert row1["shopId"] == store.id and row1["shopName"] == "店铺一"
    assert row1["productId"] == "9001" and row1["sku"] == "30101" and row1["offerId"] == "OFF-1"
    assert row1["name"] == "One" and row1["image"] == "https://img/1.jpg" and row1["xh"] == "M-1"
    assert row1["price"] == 100.0 and row1["currencyCode"] == "CNY"
    assert row1["patrolNumber"] == 2
    assert row1["psdStatus"] is None and row1["psdErrorMsg"] is None
    assert row1["psdOssUrl"] is None and row1["psdDiskUrl"] is None
    assert by_user[p2.id]["patrolNumber"] is None
    assert client.get("/api/patrol/kick/list", params={"shopId": 99999}).json()["total"] == 0

    single = client.delete(f"/api/patrol/kick/{row1['id']}")
    assert single.status_code == 200 and single.json() == {"ok": True}
    assert client.delete(f"/api/patrol/kick/{row1['id']}").status_code == 404

    added3 = client.post("/api/patrol/kick/batch-add", json={"productIds": [p1.id, p3.id]})
    assert added3.json() == {"added": 2, "duplicates": 0, "skipped": 0}
    rows = _kick_map(client)
    assert client.post("/api/patrol/kick/batch-delete", json={"ids": [rows[p2.id]["id"]]}).status_code == 422
    assert client.post("/api/patrol/kick/batch-delete",
                       json={"ids": [rows[p2.id]["id"]], "confirm": False}).status_code == 422
    removed = client.post("/api/patrol/kick/batch-delete",
                          json={"ids": [rows[p2.id]["id"], rows[p3.id]["id"]], "confirm": True})
    assert removed.status_code == 200 and removed.json() == {"deleted": 2}

    rows = _kick_map(client)
    assert set(rows) == {p1.id}
    db_session.expire_all()
    db_session.get(PatrolProduct, p2.id).patrol_number = 5
    db_session.commit()
    refreshed = client.post("/api/patrol/kick/refresh-counts", json={
        "ids": [rows[p1.id]["id"], 99999],
    })
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json() == {"items": [
        {"id": rows[p1.id]["id"], "ok": True, "patrolNumber": 2},
        {"id": 99999, "ok": False, "patrolNumber": None},
    ]}
    added2 = client.post("/api/patrol/kick/batch-add", json={"productIds": [p2.id]})
    assert added2.json()["added"] == 1
    rows = _kick_map(client)
    refreshed2 = client.post("/api/patrol/kick/refresh-counts",
                             json={"ids": [rows[p2.id]["id"]]}).json()
    assert refreshed2 == {"items": [{"id": rows[p2.id]["id"], "ok": True, "patrolNumber": 5}]}
    db_session.expire_all()
    assert db_session.get(PatrolKickItem, rows[p2.id]["id"]).patrol_number == 5
    assert db_session.scalar(select(PatrolOperationLog).where(PatrolOperationLog.action == "kick-add")) is not None


def test_kick_psd_upload_validation_and_download(api_env, db_session, monkeypatch):
    client = api_env["client"]
    store = _store(db_session)
    other_store = _store(db_session, "shop-2", "店铺二")
    product = _product(db_session, store, product_id="9001", sku="30101", offer_id="OFF-1", name="One")
    db_session.commit()
    assert client.post("/api/patrol/kick/batch-add", json={"productIds": [product.id]}).json()["added"] == 1
    kick_row = _kick_map(client)[product.id]

    content = b"8BPS-test-proof-bytes"
    upload = client.post(
        "/api/patrol/kick/upload-psd",
        files={"file": ("Proof.PSD", content, "image/vnd.adobe.photoshop")},
        data={"shopId": str(store.id), "userShopId": str(product.id)},
    )
    assert upload.status_code == 200, upload.text
    payload = upload.json()
    assert payload["psdOssUrl"] is None and payload["status"] == 1
    assert payload["message"] == "上传成功"
    assert payload["psdDiskUrl"].startswith("/api/patrol/files/")
    assert payload["psdDiskUrl"].endswith("/download")

    db_session.expire_all()
    file_row = db_session.scalar(select(PatrolPsdFile))
    assert file_row.filename == "Proof.PSD" and file_row.size == len(content)
    assert file_row.sha256 == hashlib.sha256(content).hexdigest()
    assert file_row.shop_id == store.id and file_row.user_shop_id == product.id
    assert file_row.product_id == "9001" and file_row.url == payload["psdDiskUrl"]
    stored_path = core_config.PATROL_UPLOAD_DIR / file_row.stored_name
    assert stored_path.read_bytes() == content
    assert file_row.stored_name.endswith(".psd") and len(file_row.stored_name) == 36

    item = db_session.get(PatrolKickItem, kick_row["id"])
    assert item.psd_disk_url == payload["psdDiskUrl"] and item.psd_status == 1
    assert item.psd_error_msg is None
    row = db_session.get(PatrolProduct, product.id)
    assert row.psd_disk_url == payload["psdDiskUrl"] and row.psd_status == 1

    download = client.get(payload["psdDiskUrl"])
    assert download.status_code == 200 and download.content == content
    assert "Proof.PSD" in download.headers["content-disposition"]
    assert download.headers["content-type"].startswith("image/vnd.adobe.photoshop")

    bad_suffix = client.post(
        "/api/patrol/kick/upload-psd",
        files={"file": ("proof.png", b"png", "image/png")},
        data={"shopId": str(store.id), "userShopId": str(product.id)},
    )
    assert bad_suffix.status_code == 400 and bad_suffix.json()["detail"] == "仅支持 .psd 文件"

    empty = client.post(
        "/api/patrol/kick/upload-psd",
        files={"file": ("empty.psd", b"", "application/octet-stream")},
        data={"shopId": str(store.id), "userShopId": str(product.id)},
    )
    assert empty.status_code == 400 and "内容为空" in empty.json()["detail"]

    mixed_case = client.post(
        "/api/patrol/kick/upload-psd",
        files={"file": ("Second.PsD", b"second", "application/octet-stream")},
        data={"shopId": str(store.id), "userShopId": str(product.id), "productId": "CUSTOM"},
    )
    assert mixed_case.status_code == 200
    db_session.expire_all()
    latest = db_session.scalar(select(PatrolPsdFile).where(PatrolPsdFile.filename == "Second.PsD"))
    assert latest is not None and latest.product_id == "CUSTOM"

    monkeypatch.setattr(kick, "PSD_MAX_BYTES", 10)
    too_big = client.post(
        "/api/patrol/kick/upload-psd",
        files={"file": ("big.psd", b"x" * 11, "application/octet-stream")},
        data={"shopId": str(store.id), "userShopId": str(product.id)},
    )
    assert too_big.status_code == 400 and "超过 100MB" in too_big.json()["detail"]
    boundary = client.post(
        "/api/patrol/kick/upload-psd",
        files={"file": ("ok.psd", b"x" * 10, "application/octet-stream")},
        data={"shopId": str(store.id), "userShopId": str(product.id)},
    )
    assert boundary.status_code == 200

    first_only = client.post(
        "/api/patrol/kick/upload-psd",
        files=[
            ("file", ("first.psd", b"first", "application/octet-stream")),
            ("file", ("second.psd", b"second", "application/octet-stream")),
        ],
        data={"shopId": str(store.id), "userShopId": str(product.id)},
    )
    assert first_only.status_code == 200
    db_session.expire_all()
    names = [row.filename for row in db_session.scalars(
        select(PatrolPsdFile).order_by(PatrolPsdFile.created_at.desc()))]
    assert "first.psd" in names and "second.psd" not in names

    mismatch = client.post(
        "/api/patrol/kick/upload-psd",
        files={"file": ("proof.psd", b"data", "application/octet-stream")},
        data={"shopId": str(other_store.id), "userShopId": str(product.id)},
    )
    assert mismatch.status_code == 400 and "店铺与商品不匹配" in mismatch.json()["detail"]
    missing = client.post(
        "/api/patrol/kick/upload-psd",
        files={"file": ("proof.psd", b"data", "application/octet-stream")},
        data={"shopId": str(store.id), "userShopId": "99999"},
    )
    assert missing.status_code == 404
    invalid_form = client.post(
        "/api/patrol/kick/upload-psd",
        files={"file": ("proof.psd", b"data", "application/octet-stream")},
        data={"shopId": "0", "userShopId": str(product.id)},
    )
    assert invalid_form.status_code == 422
    assert client.get("/api/patrol/files/not-a-file/download").status_code == 404

    stored_path.unlink()
    gone = client.get(payload["psdDiskUrl"])
    assert gone.status_code == 404 and gone.json()["detail"] == "文件已不存在"
    assert db_session.scalar(select(PatrolOperationLog).where(PatrolOperationLog.action == "upload-psd")) is not None


def test_kick_config_get_and_put(api_env, db_session):
    client = api_env["client"]
    default = client.get("/api/patrol/kick/config")
    assert default.status_code == 200
    assert default.json() == {"config": {
        "cond1": False, "cond2": True, "cond3": True,
        "appeal": "notMine", "text": "", "psd": True,
    }}

    config = {"cond1": True, "cond2": False, "cond3": True, "appeal": "price",
              "text": "自定义说明", "psd": False}
    assert client.put("/api/patrol/kick/config", json={"config": config}).status_code == 422
    assert client.put("/api/patrol/kick/config",
                      json={"config": config, "confirm": False}).status_code == 422
    assert client.put("/api/patrol/kick/config",
                      json={"config": {**config, "appeal": "other"}, "confirm": True}).status_code == 422
    assert client.put("/api/patrol/kick/config",
                      json={"config": {**config, "extra": 1}, "confirm": True}).status_code == 422

    saved = client.put("/api/patrol/kick/config", json={"config": config, "confirm": True})
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"ok": True, "config": config}
    assert client.get("/api/patrol/kick/config").json() == {"config": config}
    db_session.expire_all()
    rows = list(db_session.scalars(select(PatrolSetting)))
    assert len(rows) == 1 and rows[0].key == "kick_config" and rows[0].value == config

    updated = {**config, "text": "改后说明", "psd": True}
    assert client.put("/api/patrol/kick/config",
                      json={"config": updated, "confirm": True}).json()["config"] == updated
    db_session.expire_all()
    assert len(list(db_session.scalars(select(PatrolSetting)))) == 1
    assert db_session.scalar(select(PatrolSetting)).value == updated


def test_kick_execute_honest_failure_progress_records_and_idempotency(api_env, db_session):
    client = api_env["client"]
    db_session.add(PricingConfig(id=1, exchange_rate_cny_to_rub=12.5))
    bound_store = _store(db_session, "shop-1", "店铺一", client_id="client-1")
    _bind_cookie(db_session, bound_store)
    unbound_store = _store(db_session, "shop-2", "店铺二", client_id="client-2")
    p_none = _product(db_session, bound_store, product_id="9001", sku="30101", name="None",
                      price=100, patrol_number=None)
    p_zero = _product(db_session, bound_store, product_id="9002", sku="30102", name="Zero",
                      price=80, patrol_number=0)
    p_ck = _product(db_session, unbound_store, product_id="9003", sku="30104", name="NoCk",
                    price=500, currency_code="RUB", patrol_number=2)
    p_hit = _product(db_session, bound_store, product_id="9004", sku="30105", name="Hit",
                     price=120, patrol_number=3)
    db_session.commit()

    added = client.post("/api/patrol/kick/batch-add",
                        json={"productIds": [p_none.id, p_zero.id, p_ck.id, p_hit.id]})
    assert added.json() == {"added": 4, "duplicates": 0, "skipped": 0}
    rows = _kick_map(client)
    ids = {pk: rows[pk]["id"] for pk in (p_none.id, p_zero.id, p_ck.id, p_hit.id)}
    config = {"cond1": False, "cond2": True, "cond3": True, "appeal": "notMine",
              "text": "模板内容", "psd": True}

    assert client.post("/api/patrol/kick/execute", json={
        "ids": [ids[p_none.id]], "config": config,
    }).status_code == 422
    assert client.post("/api/patrol/kick/execute", json={
        "ids": [ids[p_none.id]], "config": config, "confirm": False,
    }).status_code == 422
    assert client.post("/api/patrol/kick/execute", json={
        "ids": [99999], "config": config, "confirm": True,
    }).status_code == 404

    headers = {"Idempotency-Key": "kick-exec-1"}
    first = client.post("/api/patrol/kick/execute", headers=headers, json={
        "ids": [ids[p_none.id], ids[p_zero.id]], "config": config, "confirm": True,
    })
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["accepted"] is False and payload["running"] is False and payload["stalled"] is False
    assert payload["total"] == 2 and payload["done"] == 2
    assert "跟卖数量为空" in payload["msg"] and "当前跟卖数量为 0" in payload["msg"]

    progress = client.get("/api/patrol/kick/execute/progress", params={"since": 0}).json()
    assert progress["status"] == "DONE" and progress["stalled"] is False
    assert progress["done"] == 2 and progress["total"] == 2
    assert progress["matchedCount"] == 0 and progress["okCount"] == 0
    assert progress["failCount"] == 0 and progress["otherCount"] == 2
    assert len(progress["items"]) == 2
    assert progress["items"][0]["shopId"] == bound_store.id
    assert progress["items"][0]["userShopId"] == p_none.id and progress["items"][0]["sku"] == "30101"
    assert progress["items"][0]["ok"] is False and progress["items"][0]["total"] is None
    assert progress["items"][0]["skipped"] is True and progress["items"][0]["matched"] == 0
    assert progress["items"][0]["complaints"] == []
    assert "跟卖数量为空" in progress["items"][0]["msg"]
    assert progress["items"][1]["total"] == 0 and progress["items"][1]["skipped"] is True
    incremental = client.get("/api/patrol/kick/execute/progress", params={"since": 1}).json()
    assert len(incremental["items"]) == 1 and incremental["items"][0]["userShopId"] == p_zero.id

    records = client.get("/api/patrol/kick/records").json()
    assert records["total"] == 2
    rec = next(row for row in records["items"] if row["mySku"] == "30101")
    assert rec["shopId"] == bound_store.id and rec["shopName"] == "店铺一"
    assert rec["myPriceRub"] == 1250.0 and rec["competitorSku"] is None and rec["priceRub"] is None
    assert rec["reasonCode"] == "not_my_product"
    assert rec["taskConfig"] == "条件:比我便宜/相同；申诉:非我方商品；PSD:开启"
    assert "跟卖数量为空" in rec["reasonMessage"]
    assert rec["result"] == "跳过" and rec["psdUrl"] is None
    assert rec["createTime"] and len(rec["createTime"]) == 19

    db_session.expire_all()
    runs_before = len(list(db_session.scalars(select(PatrolKickRun))))
    replay = client.post("/api/patrol/kick/execute", headers=headers, json={
        "ids": [ids[p_none.id], ids[p_zero.id]], "config": config, "confirm": True,
    })
    assert replay.status_code == 200 and replay.json() == payload
    db_session.expire_all()
    assert len(list(db_session.scalars(select(PatrolKickRun)))) == runs_before
    assert len(list(db_session.scalars(select(PatrolKickRecord)))) == 2
    audit_row = db_session.scalar(select(PatrolOperationLog).where(PatrolOperationLog.action == "kick-execute"))
    assert audit_row.status == "failed" and audit_row.result["accepted"] is False
    assert audit_row.message == payload["msg"]
    assert "模板内容" not in str(audit_row.payload)

    second_config = {**config, "appeal": "price", "psd": False}
    second = client.post("/api/patrol/kick/execute", headers={"Idempotency-Key": "kick-exec-2"}, json={
        "ids": [ids[p_ck.id], ids[p_hit.id]], "config": second_config, "confirm": True,
    })
    assert second.status_code == 200, second.text
    body2 = second.json()
    assert body2["accepted"] is False and body2["total"] == 2 and body2["done"] == 2
    progress2 = client.get("/api/patrol/kick/execute/progress").json()
    assert progress2["failCount"] == 2 and progress2["otherCount"] == 0 and progress2["okCount"] == 0
    assert len(progress2["items"]) == 2
    by_user = {item["userShopId"]: item for item in progress2["items"]}
    assert by_user[p_ck.id]["skipped"] is False
    assert "CK 不可用" in by_user[p_ck.id]["msg"]
    assert by_user[p_hit.id]["skipped"] is False
    assert "尚未接入" in by_user[p_hit.id]["msg"] and "未提交" in by_user[p_hit.id]["msg"]

    all_records = client.get("/api/patrol/kick/records").json()
    assert all_records["total"] == 4
    hit_record = next(row for row in all_records["items"] if row["mySku"] == "30105")
    assert hit_record["result"] == "失败"
    assert hit_record["taskConfig"] == "条件:比我便宜/相同；申诉:价格异常；PSD:关闭"
    assert hit_record["reasonCode"] == "price"
    ck_record = next(row for row in all_records["items"] if row["mySku"] == "30104")
    assert ck_record["shopName"] == "店铺二" and ck_record["myPriceRub"] == 500.0

    assert client.get("/api/patrol/kick/records", params={"shopId": unbound_store.id}).json()["total"] == 1
    assert client.get("/api/patrol/kick/records", params={"mySku": "30101"}).json()["total"] == 1
    assert client.get("/api/patrol/kick/records", params={"competitorSku": "x"}).json()["total"] == 0
    paged = client.get("/api/patrol/kick/records", params={"page": 1, "pageSize": 3}).json()
    assert paged["total"] == 4 and len(paged["items"]) == 3

    db_session.expire_all()
    logs = list(db_session.scalars(select(PatrolOperationLog).where(
        PatrolOperationLog.action == "kick-execute")))
    assert len(logs) == 2
    assert client.post("/api/patrol/kick/execute", json={
        "ids": [99999], "config": config, "confirm": True,
    }).status_code == 404
    db_session.expire_all()
    assert len(list(db_session.scalars(select(PatrolOperationLog).where(
        PatrolOperationLog.action == "kick-execute")))) == 2


def test_kick_progress_none_and_records_empty(api_env):
    client = api_env["client"]
    progress = client.get("/api/patrol/kick/execute/progress").json()
    assert progress == {
        "status": "NONE", "stalled": False, "done": 0, "total": 0,
        "matchedCount": 0, "okCount": 0, "failCount": 0, "otherCount": 0,
        "items": [], "msg": None,
    }
    assert client.get("/api/patrol/kick/execute/progress", params={"since": -1}).status_code == 422
    records = client.get("/api/patrol/kick/records").json()
    assert records["total"] == 0 and records["items"] == []
    assert client.get("/api/patrol/kick/list").json()["total"] == 0
