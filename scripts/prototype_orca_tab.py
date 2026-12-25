"""Orca 浏览器标签页采集桥接的最小只读原型 / 手工验证脚本。

用法（在仓库根目录或任意目录均可）：

    python scripts/prototype_orca_tab.py --probe
    python scripts/prototype_orca_tab.py --sku 6672026907
    python scripts/prototype_orca_tab.py --url https://www.ozon.ru/product/6672026907/
    python scripts/prototype_orca_tab.py --sku 6672026907 --json --keep-tab

行为：探测 Orca runtime → 新建独立标签页（默认 profile，不触碰用户已有标签页）→
轮询页面状态（挑战页时提示人工在标签页内完成验证）→ `orca eval` 提取商品数据 →
打印脱敏摘要（不输出 cookie/token/完整请求头）→ 关闭自己创建的标签页。

退出码：0 成功；2 需要人工验证超时；3 商品不存在/重定向；4 Orca CLI/runtime 不可用；1 其他失败。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from erp.shared import browser_tab_bridge as btb  # noqa: E402

_STATE_HINTS = {
    "opening": "页面加载中…",
    "waiting_human": "检测到 Ozon 验证页，请在 Orca 浏览器标签页中人工完成验证（完成后自动继续）…",
    "ready": "页面已就绪",
    "failed": "采集失败",
    "timeout": "等待超时",
    "cancelled": "已取消",
}


def _print_state(sku: str, state: btb.TabState, snapshot: btb.TabSnapshot | None) -> None:
    detail = ""
    if snapshot is not None:
        detail = f" url={btb._safe_url(snapshot.url)} title={snapshot.title[:60]!r}"
    print(f"[state] sku={sku} state={state.value} ({_STATE_HINTS.get(state.value, '')}){detail}", file=sys.stderr, flush=True)


def _summary(item: dict) -> dict:
    """只输出脱敏后的统计摘要，不包含 cookie/token/完整请求头。"""
    return {
        "sku": item.get("sku"),
        "status": item.get("status"),
        "source": item.get("source"),
        "errorCode": item.get("errorCode", ""),
        "error": item.get("error", ""),
        "title": str(item.get("title") or "")[:120],
        "categoryPath": str(item.get("categoryPath") or "")[:160],
        "counts": {
            "images": len(item.get("images") or []),
            "videos": len(item.get("videos") or []),
            "tags": len(item.get("tags") or []),
            "characteristics": len(item.get("characteristics") or []),
        },
        "descriptionLength": len(str(item.get("description") or "")),
        "price": item.get("price"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Orca 浏览器标签页采集桥接只读原型")
    parser.add_argument("--sku", default="", help="Ozon 商品 SKU（纯数字）")
    parser.add_argument("--url", default="", help="Ozon 商品页 URL（https://www.ozon.ru/product/<sku>/）")
    parser.add_argument("--probe", action="store_true", help="只探测 Orca CLI / runtime 可用性")
    parser.add_argument("--list-tabs", action="store_true", help="只列出当前所有 worktree 的浏览器标签页")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    parser.add_argument("--keep-tab", action="store_true", help="采集后保留标签页（默认关闭）")
    parser.add_argument("--timeout", type=float, default=None, help="页面就绪超时秒数")
    parser.add_argument("--human-timeout", type=float, default=None, help="等待人工验证超时秒数")
    parser.add_argument("--worktree", default="", help="Orca worktree 选择器（默认当前仓库 path:...）")
    parser.add_argument("--profile", default="", help="Orca 浏览器 profile（默认 default）")
    args = parser.parse_args(argv)

    bridge = btb.OrcaTabBridge(
        worktree=args.worktree or None,
        profile=args.profile or None,
    )

    if args.probe:
        info = bridge.probe()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if info.get("available") and info.get("runtimeReachable") else 4

    if args.list_tabs:
        tabs = bridge.list_tabs()
        safe = [
            {
                "browserPageId": t.get("browserPageId"),
                "profileId": t.get("profileId"),
                "worktreeId": str(t.get("worktreeId") or ""),
                "url": btb._safe_url(str(t.get("url") or "")),
                "title": str(t.get("title") or "")[:80],
            }
            for t in tabs
        ]
        print(json.dumps(safe, ensure_ascii=False, indent=2))
        return 0

    if not args.sku and not args.url:
        parser.error("需要 --sku 或 --url（或 --probe / --list-tabs）")

    try:
        if args.url:
            target = btb.validate_product_url(args.url, allowed_hosts=bridge.allowed_hosts)
            sku = btb.extract_sku_from_product_url(target)
        else:
            sku = btb.validate_sku(args.sku)
            target = btb.build_product_url(sku)
    except btb.TabBridgeError as exc:
        print(json.dumps({"status": "failed", "errorCode": exc.code, "error": exc.message}, ensure_ascii=False))
        return 1

    started = time.monotonic()
    bridge.on_state = lambda state, snap: _print_state(sku, state, snap)
    handle: btb.TabHandle | None = None
    exit_code = 1
    try:
        handle = bridge.open_tab(target)
        print(f"[tab] created page={handle.page_id} profile={handle.profile_id} worktree={handle.worktree}", file=sys.stderr)
        snapshot = bridge.wait_until_ready(
            handle.page_id,
            expected_sku=sku,
            ready_timeout=args.timeout,
            human_timeout=args.human_timeout,
        )
        item = bridge.extract_product(handle.page_id, sku)
        item["elapsedMs"] = int((time.monotonic() - started) * 1000)
        item["pageId"] = handle.page_id
        item["finalUrl"] = btb._safe_url(snapshot.url)
        if args.json:
            print(json.dumps(_summary(item), ensure_ascii=False, indent=2))
        else:
            print(f"SKU {sku}: status={item['status']} source={item['source']} elapsed={item['elapsedMs']}ms")
            print(f"  title: {str(item.get('title') or '')[:100]}")
            print(f"  category: {str(item.get('categoryPath') or '')[:120]}")
            print(
                "  counts: images={} videos={} tags={} characteristics={} descriptionLength={}".format(
                    len(item.get("images") or []),
                    len(item.get("videos") or []),
                    len(item.get("tags") or []),
                    len(item.get("characteristics") or []),
                    len(str(item.get("description") or "")),
                )
            )
            if item.get("error"):
                print(f"  error: {item['error']}")
        exit_code = 0 if item.get("status") == "success" else 1
    except btb.TabBridgeError as exc:
        payload = {"sku": sku, "status": "failed", "errorCode": exc.code, "error": exc.message}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"SKU {sku}: 采集失败 code={exc.code} error={exc.message}")
        if exc.code == btb.ERR_CAPTCHA:
            exit_code = 2
        elif exc.code == btb.ERR_NOT_FOUND:
            exit_code = 3
        elif exc.code == btb.ERR_CLI_UNAVAILABLE:
            exit_code = 4
        else:
            exit_code = 1
    finally:
        if handle is not None:
            if args.keep_tab:
                print(f"[tab] kept page={handle.page_id}（按 --keep-tab 保留，请手动关闭）", file=sys.stderr)
            else:
                closed = bridge.close_tab(handle.page_id)
                print(f"[tab] close page={handle.page_id} ok={closed}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
