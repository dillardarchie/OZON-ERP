"""版本号单一来源与系统信息接口测试。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from erp.core.config import APP_VERSION
from erp.main import app

ROOT = Path(__file__).resolve().parents[2]


def _root_version() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def test_version_sources_are_consistent():
    version = _root_version()
    assert version
    assert APP_VERSION == version

    package = json.loads(
        (ROOT / "frontend-vue" / "package.json").read_text(encoding="utf-8")
    )
    assert package["version"] == version

    lock = json.loads(
        (ROOT / "frontend-vue" / "package-lock.json").read_text(encoding="utf-8")
    )
    assert lock["version"] == version
    assert lock["packages"][""]["version"] == version

    result = subprocess.run(
        [sys.executable, "scripts/bump_version.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_system_info_returns_unified_version():
    client = TestClient(app)
    response = client.get("/api/system/info")
    assert response.status_code == 200
    body = response.json()
    assert body["app"] == "GeekOzon ERP"
    assert body["version"] == _root_version()
    assert body["version"].endswith("-api") is False
