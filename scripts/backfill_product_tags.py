#!/usr/bin/env python3
"""历史商品标签回填 CLI（只读 Ozon 属性 23171，只写本地 DB，默认 dry-run）。

示例：
  python scripts/backfill_product_tags.py id_58511c38b5            # 预览
  python scripts/backfill_product_tags.py id_58511c38b5 --apply    # 写入
  python scripts/backfill_product_tags.py --all                    # 预览全部已发布商品
  python scripts/backfill_product_tags.py --all --apply            # 写入全部已发布商品
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from erp.modules.publish.backfill_tags import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
