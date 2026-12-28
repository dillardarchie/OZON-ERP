"""历史采集箱商品运费回填工具（只读智选资产、只写本地 DB，不调用任何平台接口）。

用途：早期智选资产导入采集箱时只落了货源价 ``sourcePrice``，没有把资产上的
``domestic_freight_cny`` / ``freight_cny`` 带入商品 ``extra``。本工具按竞品 SKU
从智选资产读取运费快照，仅补齐 ``products.extra`` 中缺失的
``domesticFreight``（国内运费）/ ``internationalFreight``（国际运费），不覆盖已有值，
不改价格、状态、发布任务，重复执行幂等。

读取链路缺失运费时也会经 catalog service 的只读补全实时展示；本工具用于把快照
固化到本地商品数据，便于脱离智选资产独立读取与审计。

用法（默认 dry-run，仅预览；加 ``--apply`` 才写本地库）：
    python -m erp.modules.catalog.backfill_freight id_abaed60168
    python -m erp.modules.catalog.backfill_freight id_abaed60168 --apply
    python -m erp.modules.catalog.backfill_freight --all
    python -m erp.modules.catalog.backfill_freight --all --apply
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from sqlalchemy import select  # noqa: E402

from ..selection import service as selection_service  # noqa: E402
from . import service as catalog_service  # noqa: E402
from .models import Product  # noqa: E402

_FREIGHT_FIELDS = ("domesticFreight", "internationalFreight")


def _has_value(value: Any) -> bool:
    return value not in (None, "")


def _current_freight(product: dict[str, Any]) -> dict[str, Any]:
    return {field: product.get(field) for field in _FREIGHT_FIELDS}


def backfill_product_freight(session, product_id: str, *, dry_run: bool = True) -> dict[str, Any]:
    """回填单个采集箱商品的运费快照；只补缺失字段，返回结果字典（幂等）。"""
    product = catalog_service.find_by_id(session, product_id)
    if not product:
        raise ValueError(f"商品不存在: {product_id}")
    sku = str(product.get("sku") or "").strip()
    snapshot = selection_service.catalog_freight_by_skus(session, [sku]).get(sku) if sku else None
    result: dict[str, Any] = {
        "productId": product_id,
        "sku": sku or None,
        "dryRun": bool(dry_run),
        "matched": snapshot is not None,
        "updated": False,
        "status": "",
        "current": _current_freight(product),
        "source": {field: (snapshot or {}).get(field) for field in _FREIGHT_FIELDS},
        "changes": {},
    }
    if snapshot is None:
        result["status"] = "skipped_no_asset"
        return result
    changes = {
        field: snapshot[field]
        for field in _FREIGHT_FIELDS
        if not _has_value(product.get(field)) and snapshot.get(field) is not None
    }
    if not changes:
        result["status"] = (
            "unchanged"
            if all(_has_value(product.get(field)) for field in _FREIGHT_FIELDS)
            else "skipped_no_value"
        )
        return result
    result["changes"] = changes
    result["wouldUpdate"] = True
    if dry_run:
        result["status"] = "would_update"
        return result
    updated = catalog_service.update_product(session, product_id, changes)
    result["updated"] = bool(updated)
    result["status"] = "updated" if updated else "not_found"
    return result


def backfill_all(session, *, dry_run: bool = True, limit: int | None = None) -> list[dict[str, Any]]:
    """回填全部采集箱商品（仅补缺失运费；无匹配智选资产的商品跳过）。"""
    stmt = select(Product.id).order_by(Product.created_at.asc())
    if limit:
        stmt = stmt.limit(int(limit))
    results = []
    for product_id in session.scalars(stmt).all():
        try:
            results.append(backfill_product_freight(session, product_id, dry_run=dry_run))
        except Exception as exc:  # noqa: BLE001 - 单商品异常不影响其余
            results.append({"productId": product_id, "error": str(exc)})
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="回填历史采集箱商品运费（只读智选资产、只写本地 DB，默认 dry-run）"
    )
    parser.add_argument("product_id", nargs="?", help="要回填的商品 ID")
    parser.add_argument("--product", dest="product_option", help="要回填的商品 ID（等同位置参数）")
    parser.add_argument("--all", action="store_true", help="回填全部采集箱商品（仅补缺失运费）")
    parser.add_argument("--apply", action="store_true", help="实际写入本地数据库（默认只预览）")
    parser.add_argument("--limit", type=int, default=None, help="--all 时的最大商品数")
    args = parser.parse_args(argv)
    product_id = args.product_option or args.product_id
    if not args.all and not product_id:
        parser.error("请指定 product_id / --product 或 --all")

    dry_run = not args.apply
    from erp.core.database import session_scope
    # 确保 ORM 实体已注册
    import erp.modules.category.models  # noqa: F401
    import erp.modules.selection.models  # noqa: F401

    with session_scope() as session:
        if args.all:
            output = backfill_all(session, dry_run=dry_run, limit=args.limit)
        else:
            output = backfill_product_freight(session, product_id, dry_run=dry_run)
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
