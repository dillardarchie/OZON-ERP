"""历史商品标签回填工具（只读 Ozon API + 只写本地 DB，不调用 Ozon 写接口）。

用途：把已发布商品在 Ozon 侧属性 23171 的标签读回来，解析为原始词条后回填本地
``products.extra.tags/hashtags`` 与 ``products.attributes[23171]``（通过统一 helper）。
不改发布状态、不动 ``publish_tasks``/线上商品、不自动重发。

解析策略（与发布格式化互逆）：
- Ozon 23171 字符串按空白/逗号拆成 token，去掉前导 ``#`` 后作为原始词条保存；
- 下划线保留，例如 ``#Шар_трансформер`` 回填为 ``Шар_трансформер``，再次发布仍输出
  ``#Шар_трансформер``；
- ``#Йо #йо`` 回填为两个词条 ``["Йо", "йо"]``，大小写与顺序保持，再次发布会得到同一字符串。

用法（默认 dry-run，仅预览；加 ``--apply`` 才写本地库）：
    python -m erp.modules.publish.backfill_tags id_58511c38b5
    python -m erp.modules.publish.backfill_tags id_58511c38b5 --apply
    python -m erp.modules.publish.backfill_tags --all
    python -m erp.modules.publish.backfill_tags --all --apply
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from sqlalchemy import select  # noqa: E402

from ...shared import ozon_client  # noqa: E402
from ..catalog import service as catalog_service  # noqa: E402
from ..catalog import tags as catalog_tags  # noqa: E402
from ..catalog.models import Product  # noqa: E402
from ..store import service as store_service  # noqa: E402
from .models import PublishRecord, PublishTask  # noqa: E402


def _store_ref_for_product(session, product: dict[str, Any]):
    """定位商品对应店铺：商品字段 → 最近发布任务 → 最近发布记录（只读）。"""
    ref = product.get("storeId") or product.get("store_id")
    if ref not in (None, ""):
        return ref
    task = session.scalar(
        select(PublishTask)
        .where(PublishTask.product_id == product["id"])
        .order_by(PublishTask.created_at.desc())
        .limit(1)
    )
    if task and task.store_id:
        return task.store_id
    record = session.scalar(
        select(PublishRecord)
        .where(PublishRecord.product_id == product["id"])
        .order_by(PublishRecord.id.desc())
        .limit(1)
    )
    if record and record.store_id:
        return record.store_id
    return None


def _find_attributes_row(rows: Any, ozon_product_id: str) -> dict[str, Any] | None:
    target = str(ozon_product_id)
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        row_id = str(row.get("id") or row.get("product_id") or "")
        if row_id == target:
            return row
    return None


def _extract_hashtags(row: dict[str, Any]) -> list[str]:
    attributes = row.get("attributes") if isinstance(row, dict) else None
    if not isinstance(attributes, list):
        return []
    for attr in attributes:
        if catalog_tags.is_tag_attribute(attr):
            return catalog_tags.parse_ozon_hashtags(attr)
    return []


def _fetch_ozon_hashtags(session, product: dict[str, Any]) -> tuple[str, list[str]]:
    """只读 Ozon `/v4/product/info/attributes`，返回 (状态, 标签列表)；绝不返回凭据。"""
    ozon_product_id = str(product.get("ozonProductId") or "").strip()
    if not ozon_product_id:
        return "skipped_no_ozon_id", []
    store_ref = _store_ref_for_product(session, product)
    client_id, api_key = store_service.get_store_credentials(session, store_ref)
    if not client_id or not api_key:
        return "skipped_no_credentials", []
    rows = ozon_client.get_products_attributes(
        [ozon_product_id], client_id=client_id, api_key=api_key
    )
    row = _find_attributes_row(rows, ozon_product_id)
    if row is None:
        return "skipped_no_ozon_attributes", []
    tags = _extract_hashtags(row)
    if not tags:
        return "skipped_no_ozon_tags", []
    return "ok", tags


def backfill_product_tags(session, product_id, *, dry_run=True):
    """回填单个商品标签；返回结果字典（幂等，可重复运行）。"""
    product = catalog_service.find_by_id(session, product_id)
    if not product:
        raise ValueError(f"商品不存在: {product_id}")
    ozon_product_id = str(product.get("ozonProductId") or "").strip()
    result: dict[str, Any] = {
        "productId": product_id,
        "ozonProductId": ozon_product_id or None,
        "dryRun": bool(dry_run),
        "updated": False,
        "status": "",
        "previousTags": catalog_tags.canonical_tags(product),
        "tags": [],
        "tagCount": 0,
        "wouldUpdate": False,
    }

    status, ozon_tags = _fetch_ozon_hashtags(session, product)
    if status != "ok":
        result["status"] = status
        return result

    preview = copy.deepcopy(product)
    catalog_tags.sync_product_tags(preview, ozon_tags)
    changed = (
        preview.get("hashtags") != product.get("hashtags")
        or preview.get("tags") != product.get("tags")
        or preview.get("attributes") != product.get("attributes")
    )
    result.update({
        "tags": ozon_tags,
        "tagCount": len(ozon_tags),
        "wouldUpdate": changed,
    })

    if not changed:
        result["status"] = "unchanged"
        return result
    if dry_run:
        result["status"] = "would_update"
        return result

    updated_product = catalog_service.update_product(
        session, product_id, {"hashtags": list(ozon_tags), "tags": list(ozon_tags)}
    )
    session.flush()
    result["updated"] = True
    result["status"] = "updated" if updated_product else "not_found"
    return result


def backfill_all(session, *, dry_run=True, limit=None):
    """回填所有已发布且有 Ozon 商品 ID 的商品（未发布商品不在范围内）。"""
    stmt = (
        select(Product.id)
        .where(
            Product.ozon_product_id.is_not(None),
            Product.ozon_product_id != "",
            Product.status == "published",
        )
        .order_by(Product.created_at.asc())
    )
    if limit:
        stmt = stmt.limit(int(limit))
    results = []
    for product_id in session.scalars(stmt).all():
        try:
            results.append(backfill_product_tags(session, product_id, dry_run=dry_run))
        except Exception as exc:  # noqa: BLE001 - 单商品异常不影响其余
            results.append({"productId": product_id, "error": str(exc)})
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="回填历史商品标签（只读 Ozon 属性 23171，只写本地 DB，默认 dry-run）"
    )
    parser.add_argument("product_id", nargs="?", help="要回填的商品 ID")
    parser.add_argument("--product", dest="product_option", help="要回填的商品 ID（等同位置参数）")
    parser.add_argument("--all", action="store_true", help="回填全部已发布且有 Ozon 商品 ID 的商品")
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

    with session_scope() as session:
        if args.all:
            output = backfill_all(session, dry_run=dry_run, limit=args.limit)
        else:
            output = backfill_product_tags(session, product_id, dry_run=dry_run)
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
