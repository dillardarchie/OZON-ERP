#!/usr/bin/env python3
"""GeekOzon ERP 版本号工具（单一版本源：仓库根目录 VERSION）。

用法：
  python scripts/bump_version.py 1.1.0     # 更新 VERSION 与前端 package 版本并校验
  python scripts/bump_version.py --check   # 只校验各位置版本是否一致（不改文件）
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = ROOT / "VERSION"
PACKAGE_JSON = ROOT / "frontend-vue" / "package.json"
PACKAGE_LOCK = ROOT / "frontend-vue" / "package-lock.json"
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def read_version() -> str:
    if not VERSION_FILE.is_file():
        raise SystemExit(f"[version] 缺少根版本文件: {VERSION_FILE}")
    version = VERSION_FILE.read_text(encoding="utf-8").strip()
    if not SEMVER.match(version):
        raise SystemExit(f"[version] VERSION 不是合法语义化版本 (X.Y.Z): {version!r}")
    return version


def read_backend_version() -> str:
    code = (
        "import sys; sys.path.insert(0, 'backend'); "
        "from erp.core.config import APP_VERSION; print(APP_VERSION)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise SystemExit(f"[version] 读取后端 APP_VERSION 失败: {detail}")
    return result.stdout.strip()


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict) -> None:
    raw = path.read_bytes()
    newline = "\r\n" if b"\r\n" in raw else "\n"
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if newline == "\r\n":
        text = text.replace("\n", "\r\n")
    path.write_text(text, encoding="utf-8", newline="")


def verify(expected: str | None = None) -> None:
    root_version = read_version()
    target = expected or root_version
    if target != root_version:
        raise SystemExit(f"[version] 目标版本 {target} 与 VERSION {root_version} 不一致")

    found: dict[str, str | None] = {"VERSION": root_version}
    package = _read_json(PACKAGE_JSON)
    found["frontend-vue/package.json"] = package.get("version")
    if PACKAGE_LOCK.is_file():
        lock = _read_json(PACKAGE_LOCK)
        found["frontend-vue/package-lock.json"] = lock.get("version")
        found["frontend-vue/package-lock.json#packages['']"] = (
            lock.get("packages", {}).get("", {}).get("version")
        )
    found["backend APP_VERSION"] = read_backend_version()

    mismatches = {name: value for name, value in found.items() if value != target}
    if mismatches:
        detail = ", ".join(f"{name}={value!r}" for name, value in mismatches.items())
        raise SystemExit(f"[version] 版本不一致（期望 {target}）: {detail}")

    print(f"[version] OK {target}: " + ", ".join(found))


def update(target: str) -> None:
    version = target[1:] if target.startswith("v") else target
    if not SEMVER.match(version):
        raise SystemExit(f"[version] 版本号必须为 X.Y.Z（如 1.1.0），收到: {target!r}")

    VERSION_FILE.write_text(f"{version}\n", encoding="utf-8", newline="\n")

    package = _read_json(PACKAGE_JSON)
    package["version"] = version
    _write_json(PACKAGE_JSON, package)

    if PACKAGE_LOCK.is_file():
        lock = _read_json(PACKAGE_LOCK)
        lock["version"] = version
        lock.setdefault("packages", {}).setdefault("", {})["version"] = version
        _write_json(PACKAGE_LOCK, lock)

    verify(version)
    print(f"[version] 已升级到 {version}。下一步: 提交、打 tag、创建 GitHub Release（见 docs/versioning.md）。")


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] in {"-h", "--help"}:
        print(
            "用法:\n"
            "  python scripts/bump_version.py 1.1.0\n"
            "  python scripts/bump_version.py --check"
        )
        return 0 if len(argv) == 2 and argv[1] in {"-h", "--help"} else 2

    if argv[1] == "--check":
        verify()
        return 0

    update(argv[1])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
