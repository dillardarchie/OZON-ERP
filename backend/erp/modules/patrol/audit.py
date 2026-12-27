"""审计只保存已投影的业务字段。幂等键和原始请求分别存摘要。"""
import hashlib
import json
import re
import time

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .models import PatrolOperationLog

_SENSITIVE = re.compile(r"cookie|token|authorization|bearer|api[-_ ]?key|secret|password|^ck$", re.I)


def scrub(value):
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if not _SENSITIVE.search(k)}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    if isinstance(value, str) and _SENSITIVE.search(value):
        return "[已脱敏]"
    return value


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def log(session, action, payload, result=None, *, status="success", message=None):
    entry = PatrolOperationLog(action=action, payload=scrub(payload), result=scrub(result),
                               status=status, message=scrub(message))
    session.add(entry)
    return entry


def reserve(session, action, body, header, **target):
    """同键同请求只执行一次。没有显式键的界面提交按分钟去重。"""
    payload = body.model_dump(mode="json", exclude={"idempotencyKey"}) | target
    request_hash = digest(payload)
    key = header or getattr(body, "idempotencyKey", None) or [request_hash, int(time.time()) // 60]
    key_hash = digest([action, key])
    if "config" in payload:
        payload["config"].pop("text", None)
    entry = log(session, action, payload, status="running")
    entry.idempotency_key = key_hash
    entry.request_hash = request_hash
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        entry = session.scalar(select(PatrolOperationLog).where(PatrolOperationLog.idempotency_key == key_hash))
        if not entry:
            raise
        if entry.request_hash != request_hash:
            raise HTTPException(409, "相同幂等键对应不同请求") from None
        if not entry.result:
            raise HTTPException(409, "请求已登记，请核对执行结果") from None
    return entry


def finish(entry, result, ok=False):
    entry.status = "success" if ok else "failed"
    entry.message = result.get("message") or result.get("msg")
    entry.result = scrub(result)
    return result
