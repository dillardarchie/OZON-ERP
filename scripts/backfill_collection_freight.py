#!/usr/bin/env python3
"""历史采集箱商品运费回填 CLI（只读智选资产，只写本地 DB，默认 dry-run）。

示例：
  python scripts/backfill_collection_freight.py id_abaed60168          # 预览
  python scripts/backfill_collection_freight.py id_abaed60168 --apply  # 写入
  python scripts/backfill_collection_freight.py --all                  # 预览全部采集箱商品
  python scripts/backfill_collection_freight.py --all --apply          # 写入全部采集箱商品
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from erp.modules.catalog.backfill_freight import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
