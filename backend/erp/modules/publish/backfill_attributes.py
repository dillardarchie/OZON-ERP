"""历史商品属性回填工具（仅本地 DB，不调用 Ozon 写接口、不改发布状态）。

复用发布链路同一套特征解析/映射函数：
- 从 products.extra.characteristics 与 description 的 `Характеристики товара:` 段提取特征；
- 在 match_attributes_by_name 之前合并为属性候选，按类目 schema/字典匹配；
- 补齐必填预填（85/8229）与固定基线属性（4191/4389），保留已有有效值；
- 归一化写入 products.attributes 与 products.extra.characteristics，重复执行幂等。

用法：
    python -m erp.modules.publish.backfill_attributes id_58511c38b5 --dry-run
    python -m erp.modules.publish.backfill_attributes id_58511c38b5
    python -m erp.modules.publish.backfill_attributes --all --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from sqlalchemy import select  # noqa: E402

from . import payload as payload_assembly  # noqa: E402
from ..catalog import service as catalog_service  # noqa: E402
from ..catalog.models import Product  # noqa: E402


def backfill_product_attributes(session, product_id, *, dry_run=False):
    """回填单个商品的本地属性与 characteristics（幂等，不覆盖已有有效值）。

    返回预览/执行结果：
    {
      "productId": str,
      "dryRun": bool,
      "updated": bool,
      "attributes": [...],          # 归一化后的最终属性（含 id/value/values/dictionary_value_id）
      "characteristics": [...],     # 归一化后的 {title, value} 列表
      "diagnostics": [...],         # 类型冲突/107?...
    }
    """
    product = catalog_service.find_by_id(session, product_id)
    if not product:
        raise ValueError(f'商品不存在: {product_id}')

    # 原始快照不补齐 values，确保旧数据缺 values / 颜色名带数量后缀时能检测到变更并落库修复
    original_attributes = payload_assembly.normalize_attributes_for_storage(
        product.get('attributes'), ensure_values=False
    )
    original_characteristics = payload_assembly.normalize_characteristics(product.get('characteristics'))
    diagnostics = []
    schema = payload_assembly.CategorySchema(session)

    prepared = payload_assembly.prepare_characteristics_attributes(product, schema, diagnostics)
    characteristic_added = prepared.get('added') or []

    if product.get('descriptionCategoryId') and product.get('typeId'):
        try:
            payload_assembly.match_attributes_by_name(product, schema)
        except Exception as exc:  # noqa: BLE001 - 单商品匹配失败不阻断预览输出
            diagnostics.append({
                'code': 'match_failed', 'severity': 'warning',
                'message': f'属性名称匹配失败: {exc}',
            })
        try:
            payload_assembly.prefill_required_attributes(product, schema)
            payload_assembly.match_attributes_by_name(product, schema)
        except Exception as exc:  # noqa: BLE001
            diagnostics.append({
                'code': 'prefill_failed', 'severity': 'warning',
                'message': f'必填属性预填失败: {exc}',
            })
    else:
        diagnostics.append({
            'code': 'missing_category_ids', 'severity': 'warning',
            'message': '商品缺少 descriptionCategoryId/typeId，跳过类目属性匹配',
        })

    payload_assembly.finalize_characteristic_attributes(product, characteristic_added, diagnostics)
    payload_assembly._append_missing_publish_baseline_attributes(product)

    final_attributes = payload_assembly.normalize_attributes_for_storage(product.get('attributes'))
    final_characteristics = payload_assembly.normalize_characteristics(product.get('characteristics'))

    changed = (
        final_attributes != original_attributes
        or final_characteristics != original_characteristics
    )
    updated = False
    if not dry_run and changed:
        catalog_service.update_product(session, product_id, {
            'attributes': final_attributes,
            'characteristics': final_characteristics,
        })
        updated = True
        session.flush()

    return {
        'productId': product_id,
        'dryRun': bool(dry_run),
        'updated': updated,
        'attributes': final_attributes,
        'characteristics': final_characteristics,
        'diagnostics': diagnostics,
    }


def backfill_all(session, *, dry_run=False, limit=None):
    stmt = select(Product.id).order_by(Product.created_at.asc())
    if limit:
        stmt = stmt.limit(int(limit))
    results = []
    for product_id in session.scalars(stmt).all():
        try:
            results.append(backfill_product_attributes(session, product_id, dry_run=dry_run))
        except Exception as exc:  # noqa: BLE001 - 单商品异常不影响其余
            results.append({'productId': product_id, 'error': str(exc)})
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description='回填历史商品本地属性（不调用 Ozon 写接口）')
    parser.add_argument('product_id', nargs='?', help='要回填的商品 ID')
    parser.add_argument('--all', action='store_true', help='回填全部商品')
    parser.add_argument('--dry-run', action='store_true', help='只打印预览，不写数据库')
    parser.add_argument('--limit', type=int, default=None, help='--all 时的最大商品数')
    args = parser.parse_args(argv)
    if not args.all and not args.product_id:
        parser.error('请指定 product_id 或 --all')

    from erp.core.database import session_scope
    # 确保 ORM 实体已注册
    import erp.modules.category.models  # noqa: F401

    with session_scope() as session:
        if args.all:
            output = backfill_all(session, dry_run=args.dry_run, limit=args.limit)
        else:
            output = backfill_product_attributes(session, args.product_id, dry_run=args.dry_run)
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
