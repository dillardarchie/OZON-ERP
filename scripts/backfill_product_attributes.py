#!/usr/bin/env python3
"""历史商品属性回填 CLI（仅本地 DB，不调用 Ozon 写接口）。

示例：
  python scripts/backfill_product_attributes.py id_58511c38b5 --dry-run
  python scripts/backfill_product_attributes.py id_58511c38b5
  python scripts/backfill_product_attributes.py --all --dry-run
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from erp.modules.publish.backfill_attributes import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
