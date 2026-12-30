"""发布域服务：任务状态机、记录仓储、Ozon adapter 和后台编排。

payload 组装在 ``payload.py``（自旧 services/publish_service.py 平移），
图片预处理在 ``image_prep.py``；本模块只负责编排与状态流转。
"""
from __future__ import annotations
import copy
import json
import uuid
from datetime import datetime, timedelta
from typing import Any
from sqlalchemy import and_, func, or_, select
from ...core.database import session_scope
from ...core.jobs import jobs
from ...shared import ozon_client
from ...shared.ozon_error_translator import translate_error_items, translate_ozon_error
from ..catalog import service as catalog_service
from ..catalog import tags as catalog_tags
from ..store import service as store_service
from . import listing_snapshot, offer_guard
from . import payload as payload_assembly
from .adapter import get_adapter
from .image_prep import preprocess_images_for_publish
from .models import PublishRecord, PublishTask

TERMINAL={'published','failed','cancelled','published_with_errors'}

STOCK_WAIT_STATUS = 'pending_moderation'
STOCK_SYNC_INTERVAL_SECONDS = 300
STOCK_SYNC_MAX_ATTEMPTS = 144
STOCK_WAIT_MESSAGE = '商品尚未通过 Ozon 审核，审核通过后将自动设置库存'
STOCK_PRICE_WAIT_MESSAGE = '商品价格尚未同步到 Ozon，待价格生效后将自动设置库存'
STOCK_UNKNOWN_MESSAGE = '暂时无法确认商品审核状态，稍后将重试库存设置'
STOCK_REJECTED_MESSAGE = 'Ozon 审核未通过，无法设置库存'
STOCK_MAX_ATTEMPTS_MESSAGE = (
    f'库存同步已达到最大尝试次数（{STOCK_SYNC_MAX_ATTEMPTS} 次），'
    '已停止自动重试，请处理问题后手动同步库存'
)
STOCK_WAIT_CAP_MESSAGE = (
    f'商品在达到最大尝试次数（{STOCK_SYNC_MAX_ATTEMPTS} 次）后仍未通过 Ozon 审核，'
    '已停止自动重试，请审核通过后手动同步库存'
)
STOCK_PRICE_CAP_MESSAGE = (
    f'商品价格在达到最大尝试次数（{STOCK_SYNC_MAX_ATTEMPTS} 次）后仍未同步到 Ozon，'
    '已停止自动重试，请价格生效后手动同步库存'
)
STOCK_UNKNOWN_CAP_MESSAGE = (
    f'在达到最大尝试次数（{STOCK_SYNC_MAX_ATTEMPTS} 次）后仍无法确认商品审核状态，'
    '已停止自动重试，请稍后手动同步库存'
)
_PUBLISHED_STATUSES = ('published', 'published_with_errors')
_STOCK_ONSALE_STATUSES = {
    'price_sent', 'active', 'completed', 'onsale', 'on_sale', 'in_sale',
    'selling', 'available',
}
_STOCK_ERROR_PREFIXES = ('库存设置失败', '库存设置异常', '库存同步失败')
_STOCK_STATUS_MESSAGES = (
    STOCK_WAIT_MESSAGE, STOCK_PRICE_WAIT_MESSAGE, STOCK_UNKNOWN_MESSAGE,
    STOCK_REJECTED_MESSAGE, STOCK_MAX_ATTEMPTS_MESSAGE, STOCK_WAIT_CAP_MESSAGE,
    STOCK_PRICE_CAP_MESSAGE, STOCK_UNKNOWN_CAP_MESSAGE,
)
_STOCK_PRICE_TOKENS = ('price_is_not_sent', 'price is not sent')
_STOCK_MODERATION_TOKENS = (
    'product_is_not_moderated', 'product is not moderated',
    'product_is_not_created', 'product is not created',
)
_STOCK_PENDING_ERROR_TOKENS = _STOCK_PRICE_TOKENS + _STOCK_MODERATION_TOKENS

def now(): return datetime.now()


def _db_now_naive(value):
    """数据库时钟统一转为与 DateTime 列一致的无时区墙钟时间。"""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.replace(tzinfo=None)
    return value


def _clock(session=None):
    """优先取数据库时钟，避免应用与数据库时区不一致导致轮询间隔误判。"""
    if session is not None:
        try:
            bind = session.get_bind()
            if bind is not None and bind.dialect.name == 'postgresql':
                value = session.scalar(select(func.now()))
                if isinstance(value, datetime):
                    return _db_now_naive(value)
        except Exception:  # noqa: BLE001 - 时钟探测失败时退回进程时钟
            pass
    return now()
def task_dict(row):
    ids = row.ozon_product_ids or []
    err = translate_ozon_error(row.error)
    errors = translate_error_items(row.errors)
    # 老采集页靠 message 里的 "Ozon ID: xxx" 回填商品 ID（collect.js:5028），保留该格式
    if row.status == 'published':
        message = f'发布成功 (Ozon ID: {ids[0]})' if ids else '发布成功'
    elif row.status == 'published_with_errors':
        message = f'已创建但需修正 (Ozon ID: {ids[0]})' if ids else '已创建但需修正'
    elif row.status == 'skipped':
        message = err or 'Ozon 已跳过该商品'
    elif row.status == 'failed':
        message = err or '发布失败'
    elif row.status == 'processing':
        message = 'Ozon 处理中'
    else:
        message = '等待提交'
    return {
        'id': row.id,
        'productId': row.product_id,
        'platform': row.platform,
        'storeId': row.store_id,
        'status': row.status,
        'publishMode': row.publish_mode,
        'priceOffset': row.price_offset,
        'ozonTaskId': row.ozon_task_id,
        'ozonProductIds': ids,
        'progress': row.progress or {},
        'listingSnapshot': listing_snapshot.summary(row.listing_snapshot),
        'error': err,
        'errors': errors,
        'message': message,
        'createdAt': row.created_at,
        'updatedAt': row.updated_at,
        'stock': getattr(row, 'stock', None),
        'stockStatus': getattr(row, 'stock_status', None),
        'warehouseId': getattr(row, 'warehouse_id', None),
    }

def record_dict(row, task=None):
    err = translate_ozon_error(row.error)
    errors = translate_error_items(row.errors)
    data = {
        'id': row.id,
        'productId': row.product_id,
        'title': row.title,
        'price': row.price,
        'images': row.images or [],
        'status': row.status,
        'platform': row.platform,
        'storeId': row.store_id,
        'storeName': row.store_name,
        'sourceUrl': row.source_url,
        'sourceName': row.source_name,
        'sourceId': row.source_id,
        'publisher': row.publisher,
        'publishTaskId': row.publish_task_id,
        'ozonProductId': row.ozon_product_id,
        'ozonTaskId': row.ozon_task_id,
        'error': err,
        'errors': errors,
        'note': row.note,
        'createdAt': row.created_at,
        'updatedAt': row.updated_at,
        'stock': getattr(task, 'stock', None) if task else None,
        'stockStatus': getattr(task, 'stock_status', None) if task else None,
        'warehouseId': getattr(task, 'warehouse_id', None) if task else None,
    }
    return data

def build_items(product: dict[str,Any], price_offset: float=0, store_id=None, publish_mode=None, session=None):
    """组装 Ozon /v3/product/import items（完整字段，见 payload.build_ozon_product_item）。

    - publish_mode 支持 split（每个 SKU 一张卡）/ merge（一张卡多 sources）；
    - 价格偏移在这里统一应用一次；
    - 传入 session 时优先使用本地类目库的属性/字典值（发布 payload 与商品池一致）。
    """
    return payload_assembly.build_items(
        product,
        price_offset=price_offset,
        store_id=store_id,
        publish_mode=publish_mode,
        session=session,
    )

def _resolve_image_template(session, store_id=None):
    from ..media import images
    from ..template.listing import resolve

    if session is None:
        return None, ''
    selection = resolve(session, store_id, "image")
    if not images.has_public_hosting():
        if selection.source == "store":
            raise ValueError("店铺已绑定图片模板，请先配置公网素材托管或解绑")
        return None, ''
    return selection.config, selection.name


def _store_creds(session, store_id):
    store = store_id if isinstance(store_id, store_service.Store) else store_service.resolve_store(session, store_id)
    if not store:
        return None, None, ''
    cid, key = store_service.credentials_for_store(store)
    return cid, key, store.alias or store.store_id or ''

def create_record(session, product_id=None, store_id=None, publisher='', platform='ozon', overrides=None):
    """创建发布记录；允许无 product_id 的人工草稿（与旧接口一致）。"""
    overrides = overrides or {}
    product = catalog_service.find_by_id(session, product_id) if product_id else None
    if product_id and not product:
        raise ValueError('商品不存在')
    store_name = ''
    if store_id:
        st = store_id if isinstance(store_id, store_service.Store) else store_service.resolve_store(session, store_id)
        if not st:
            raise ValueError('目标店铺不存在')
        store_id, store_name = st.id, st.alias
    def pick(key, default):
        # 路由 DTO 的空默认值不应覆盖关联商品的已有数据；手工草稿无 product 时仍允许为空。
        value = overrides.get(key)
        return default if product and value in (None, '', []) else (value if value is not None else default)

    row = PublishRecord(
        product_id=product_id,
        title=pick('title', product.get('title', '') if product else ''),
        price=float(pick('price', product.get('price', 0) if product else 0) or 0),
        images=pick('images', product.get('images', []) if product else []) or [],
        platform=pick('platform', platform),
        store_id=store_id,
        store_name=pick('storeName', store_name) or store_name,
        source_url=pick('sourceUrl', product.get('originalUrl', '') if product else ''),
        source_name=pick('sourceName', product.get('sourceName', '') if product else ''),
        source_id=pick('sourceId', product.get('sourceId', '') if product else ''),
        publisher=pick('publisher', publisher),
        note=pick('note', ''),
        status=pick('status', 'pending'),
    )
    session.add(row); session.flush(); return row

def create_task(session, product_id, store_id, publish_mode='split', price_offset=0, publisher='', record=None,
                warehouse_id=None, stock=None):
    if not store_id: raise ValueError('请先选择目标店铺')
    # Resolve the external/local reference once, then lock store before catalog rows.
    store = store_id if isinstance(store_id, store_service.Store) else store_service.resolve_store(session, store_id)
    if not store: raise ValueError('目标店铺不存在')
    offer_guard.lock_store(session, store.id, external_id=store.store_id)
    product=catalog_service.find_by_id(session,product_id,for_update=True)
    if not product: raise ValueError('商品不存在')
    if record and (record.store_id != store.id or record.product_id != product_id):
        raise ValueError('发布记录与目标商品或店铺冲突')
    snapshot = listing_snapshot.freeze(session, product, store.id, external_id=store.store_id)
    offer_guard.check_store_offers(session, store.id, product_id, offer_guard.snapshot_offers(snapshot),
                                   queue=True, external_id=store.store_id)
    task=PublishTask(id=uuid.uuid4().hex,listing_snapshot=snapshot,product_id=product_id,store_id=store.id,publish_mode=publish_mode,price_offset=float(price_offset or 0),status='pending',progress={'step':'queued'},
                     warehouse_id=int(warehouse_id) if warehouse_id not in (None,'',0,'0') else None,
                     stock=int(stock) if stock not in (None,'') else None)
    session.add(task)
    offer_guard.reserve(session, task, offer_guard.snapshot_offers(snapshot), external_id=store.store_id)
    # 商品池状态与任务状态同步，采集箱/上架记录使用同一业务真相。
    catalog_service.update_product(session, product_id, {'status': 'scheduled', 'publishStatus': 'pending', 'publishTaskId': task.id})
    record = record or create_record(session,product_id,store,publisher)
    record.publish_task_id = task.id
    # 先提交任务/记录，再交给后台 worker，避免 worker 读到未提交事务
    session.flush()
    session.commit()
    jobs.submit('publish',f'发布商品 {product.get("title","")[:40]}',lambda: _execute_task(task.id))
    return task,record

def _submit_with_retry(adapter, items, client_id, api_key, attempts=3):
    """带退避重试的提交：429 限流与 5xx 服务端错误可重试，其余直接抛出。"""
    import time as _time

    from ...shared.ozon_client import OzonAPIError

    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            return adapter.submit(items, client_id=client_id, api_key=api_key)
        except OzonAPIError as exc:
            status = exc.status_code or 0
            retryable = status == 429 or 500 <= status < 600
            last_error = exc
            if not retryable or attempt >= attempts:
                raise
            # 429/5xx 退避后重试，避免限流直接判失败
            _time.sleep(min(2 ** attempt, 8))
    if last_error:
        raise last_error
    raise ValueError('提交失败')


def _prepare_product_for_publish(session, product, publish_mode, price_offset, store_id=None, *, snapshot=None):
    """发布前的数据准备（对应旧 _publish_product_async 的步骤 2-3）。

    顺序与原版一致：买家多模态详情按需自动补全 → 类目 id 归一化 → 价格偏移 → 图片转存 → 属性名匹配 →
    必填预填 →（预填后再匹配一次字典值）→ 组装 → 校验。
    """
    from ..template.listing import offer_rule
    from ...shared.platform_sku import prepare_store_offers, single_offer_id
    from ..media import images as media_images

    if session and isinstance(store_id, str):
        store = store_service.resolve_store(session, store_id)
        if not store:
            raise ValueError('目标店铺不存在')
        store_id = store.id
    rule = None
    if snapshot is not None:
        listing_snapshot.verify(snapshot, product["id"], store_id)
        single_offer = snapshot.get("singleOfferId")
        image = snapshot["image"]
        tpl_config = copy.deepcopy(image["config"]) if image["apply"] else None
        tpl_name = image["name"] if tpl_config else ""
        if tpl_config and not media_images.has_public_hosting():
            raise ValueError("发布快照要求图片模板，请先配置公网素材托管")
        product = copy.deepcopy(product)
        product["skus"] = copy.deepcopy(snapshot["variants"])
        product["skuList"] = product["variants"] = product["skus"]
    else:
        tpl_config, tpl_name = _resolve_image_template(session, store_id)
        rule = offer_rule(session, store_id)
        if tpl_config or rule:
            product = copy.deepcopy(product)
        variants = prepare_store_offers(product, rule)
        single_offer = None if variants else single_offer_id(product, rule)

    # 自动信息补全：如果商品仅有单张主图、缺少描述或标签，自动拉取买家前台全量多模态数据
    cur_images = product.get('images') or []
    cur_desc = product.get('description') or product.get('ai_description') or ''
    cur_tags = catalog_tags.read_product_tags(product)
    sku = str(product.get('sku') or '').strip()
    if sku and (len(cur_images) <= 1 or not cur_desc or not cur_tags):
        try:
            from ...shared.ozon_enricher import fetch_product_full_detail
            enr = fetch_product_full_detail(sku)
            if enr.get('images'):
                product['images'] = [img for img in enr['images'] if img][:30]
            if enr.get('description') and not product.get('description'):
                product['description'] = enr['description']
            if enr.get('richContent') and not product.get('richContent'):
                product['richContent'] = enr['richContent']
            enr_tags = catalog_tags.normalize_tags(
                enr.get('tags') or enr.get('hashtags') or enr.get('tagList') or enr.get('labels') or []
            )
            if enr_tags and not catalog_tags.canonical_tags(product):
                product['hashtags'] = list(enr_tags)
                product['tags'] = list(enr_tags)
            if enr.get('videos') and not (product.get('videos') or product.get('videoList') or product.get('coverVideoUrl')):
                enr_videos = list(dict.fromkeys(v for v in enr['videos'] if v))
                if enr_videos:
                    product['videos'] = enr_videos
                    if not product.get('coverVideoUrl'):
                        product['coverVideoUrl'] = enr_videos[0]
                    if not product.get('videoList'):
                        product['videoList'] = enr_videos[1:]
            if enr.get('title') and not product.get('title'):
                product['title'] = enr['title']
            if enr.get('characteristics') and not product.get('characteristics'):
                product['characteristics'] = enr['characteristics']
            if enr.get('categoryPath') and not product.get('categoryPath'):
                product['categoryPath'] = enr['categoryPath']
        except Exception as enr_err:  # noqa: BLE001 - 补全异常降级不阻断
            print(f'[发布] 买家前台补全异常（安全降级使用已有底稿）: {enr_err}')

    # 视频三字段保持一致，避免 update_product 归一化时丢弃补全得到的视频
    videos = list(dict.fromkeys(v for v in (product.get('videos') or []) if v))
    cover_video = str(product.get('coverVideoUrl') or '').strip()
    video_list = [v for v in (product.get('videoList') or []) if v]
    if videos:
        if not cover_video:
            cover_video = videos[0]
        if not video_list:
            video_list = [v for v in videos if v != cover_video]
    product['videos'] = list(dict.fromkeys(([cover_video] if cover_video else []) + video_list))
    product['coverVideoUrl'] = cover_video
    product['videoList'] = video_list

    # 标签统一同步：业务字段 hashtags/tags 为准并替换 attributes[23171]；
    # 无业务标签时保留历史 23171 供旧商品发布回退（仅去重）。
    canonical_tags = catalog_tags.canonical_tags(product)
    if canonical_tags:
        catalog_tags.sync_product_tags(product, canonical_tags)
    else:
        catalog_tags.dedupe_tag_attributes(product)

    # 补全结果完整写回 DB（在提交 Ozon 之前）：即使后续 Ozon 提交失败，采集箱里也是
    # 完整可编辑草稿；写回后把内存 product 刷新为同一份 DB 字段，payload 与 DB 一致。
    if product.get('id'):
        try:
            # 发布前校准：有效 ID 对 + categoryMatch.matched=false 直接标记 existing_valid
            catalog_service.calibrate_existing_valid_category(session, product, persist=True)
        except Exception as calib_err:  # noqa: BLE001 - 校准失败不阻断发布
            print(f'[发布] 类目校准跳过（非致命）: {calib_err}')
        try:
            images = [img for img in (product.get('images') or []) if img][:30]
            updates = {
                'title': product.get('title', '') or '',
                'images': images,
                'detailImages': images[1:] if len(images) > 1 else [],
                'description': product.get('description', '') or '',
                'videos': product.get('videos') or [],
                'coverVideoUrl': product.get('coverVideoUrl', '') or '',
                'videoList': product.get('videoList') or [],
                'categoryPath': product.get('categoryPath', '') or '',
                'entrySource': 'direct_publish',
            }
            if canonical_tags:
                updates['hashtags'] = list(canonical_tags)
                updates['tags'] = list(canonical_tags)
            if product.get('richContent'):
                updates['richContent'] = product.get('richContent')
            if product.get('characteristics'):
                updates['characteristics'] = product.get('characteristics')
            updated = catalog_service.update_product(session, product['id'], updates)
            if updated:
                if snapshot is not None or rule:
                    updated['skus'] = product.get('skus', [])
                    updated['skuList'] = updated['variants'] = updated['skus']
                product.clear()
                product.update(updated)
        except Exception as writeback_err:  # noqa: BLE001 - 草稿写回失败不阻断 Ozon 提交
            print(f'[发布] 补全草稿写回失败（非致命）: {writeback_err}')

    schema = payload_assembly.CategorySchema(session)
    payload_assembly._normalize_product_category_ids(product)
    payload_assembly._apply_price_offset(product, price_offset)

    # 采集组合提升：旧版在采集入库时执行（routes/product_routes.py），
    # 新版采集链路未调用，这里补上，保证扫描器的 combo/attributes 能进入 skuAttrs。
    try:
        payload_assembly.promote_collected_sku_combos(product)
    except Exception as promote_err:  # noqa: BLE001 - 提升失败不阻断发布
        print(f'[发布] SKU 组合提升失败（非致命）: {promote_err}')

    if tpl_config:
        product = copy.deepcopy(product)
        print(f'[发布] 套用改图模板「{tpl_name or "默认"}」')
    img_ok, img_errors = preprocess_images_for_publish(product, template_config=tpl_config, template_name=tpl_name)
    if not img_ok:
        raise ValueError('图片预处理失败: ' + '; '.join(img_errors[:5]))

    # 结构化的 characteristics（enricher 持久化或简介中可解析的特征）必须在匹配前
    # 转成无 id/已知 id 的属性候选，修复原先在匹配之后才追加导致被丢弃的顺序缺陷。
    attribute_diagnostics = []
    characteristic_added = []
    try:
        prepared = payload_assembly.prepare_characteristics_attributes(product, schema, attribute_diagnostics)
        characteristic_added = prepared.get('added') or []
        if prepared.get('characteristics'):
            print(f'[发布] 提取特征 {len(prepared["characteristics"])} 条参与属性映射')
    except Exception as char_err:  # noqa: BLE001 - 特征映射失败不阻断发布
        print(f'[发布] 特征提取/映射失败（非致命）: {char_err}')

    try:
        match_result = payload_assembly.match_attributes_by_name(
            product, schema, diagnostics=attribute_diagnostics
        )
        if match_result.get('total_no_id', 0) > 0:
            print(f'[发布] 属性名称匹配: {match_result["matched"]}/{match_result["total_no_id"]} 成功, {match_result["skipped"]} 未匹配')
    except Exception as match_err:  # noqa: BLE001 - 匹配失败不阻断发布
        print(f'[发布] 属性名称匹配失败（非致命）: {match_err}')

    try:
        prefill_result = payload_assembly.prefill_required_attributes(product, schema)
        if prefill_result.get('prefilled', 0) > 0:
            print(f'[发布] 预填 {prefill_result["prefilled"]} 个必填属性')
            # 预填的品牌/型号等也可能是字典属性，需再次转换 dictionary_value_id
            payload_assembly.match_attributes_by_name(
                product, schema, diagnostics=attribute_diagnostics
            )
    except Exception as prefill_err:  # noqa: BLE001
        print(f'[发布] 属性预填失败（非致命）: {prefill_err}')

    try:
        payload_assembly.finalize_characteristic_attributes(product, characteristic_added, attribute_diagnostics)
    except Exception as finalize_err:  # noqa: BLE001
        print(f'[发布] 特征属性收尾失败（非致命）: {finalize_err}')
    product['_characteristicsPrepared'] = True

    items = payload_assembly.build_ozon_product_items(
        product, store_id=store_id, publish_mode=publish_mode, schema=schema, single_offer=single_offer
    )
    # 回写最终归一化属性与 characteristics，修复“上架后编辑页为空”
    try:
        payload_assembly.persist_product_attributes(session, product, items=items, schema=schema)
    except Exception as persist_err:  # noqa: BLE001 - 回写失败不阻断 Ozon 提交
        print(f'[发布] 属性回写失败（非致命）: {persist_err}')
    normalized_mode = payload_assembly._normalize_publish_mode(publish_mode)
    valid_sku_count = len(payload_assembly._valid_skus(product))
    if normalized_mode == 'split' and valid_sku_count and len(items) != valid_sku_count:
        raise ValueError(f'SKU组装数量不一致: ERP={valid_sku_count}, Ozon items={len(items)}')

    diagnostics = payload_assembly.validate_ozon_product_items(product, items, schema)
    if attribute_diagnostics:
        diagnostics['attributeDiagnostics'] = attribute_diagnostics
        diagnostics['warnings'] = list(diagnostics.get('warnings') or []) + [
            item.get('message') for item in attribute_diagnostics if item.get('message')
        ]
    diagnostics['summary'] = {
        'itemCount': len(items),
        'erpSkuCount': valid_sku_count,
        'offerIds': sorted(offer_guard.item_offers(items)),
        'attributeIds': sorted({
            attr.get('id')
            for item in items
            for attr in (item.get('attributes') or [])
            if isinstance(attr, dict) and attr.get('id')
        }),
        'hasProductColor10096': any(
            attr.get('id') == 10096
            for item in items
            for attr in (item.get('attributes') or [])
            if isinstance(attr, dict)
        ),
        'hasColorName10097': any(
            attr.get('id') == 10097
            for item in items
            for attr in (item.get('attributes') or [])
            if isinstance(attr, dict)
        ),
    }
    if diagnostics.get('warnings'):
        print(f'[发布] payload 警告: {diagnostics["warnings"][:10]}')
    if not diagnostics['valid']:
        raise ValueError('Payload校验失败: ' + '; '.join(diagnostics['errors'][:12]))
    return items, diagnostics


def _never_submitted(task):
    progress = task.progress or {}
    first = task.status == 'pending' and progress.get('step') in (None, 'queued')
    return bool((first or progress.get('neverSubmitted') is True) and not task.ozon_task_id
                and not task.ozon_product_ids and not offer_guard.historical_offers(progress))


def _task_store(session, task):
    store = store_service.find_by_id(session, task.store_id) if task.store_id else None
    if not store or (task.listing_snapshot or {}).get('externalStoreId', store.store_id) != store.store_id:
        raise ValueError('目标店铺不存在或店铺标识已变更，请人工核对')
    return store


def _guard_replay(session, task, product, store, *, retry=False):
    history = offer_guard.historical_offers(task.progress)
    never_sent = _never_submitted(task)
    snapshot = task.listing_snapshot
    if snapshot is None:
        fresh = not retry and never_sent and task.status == 'pending'
        if not fresh:
            product = offer_guard.recover_variants(task, product, history)
        snapshot = listing_snapshot.freeze(session, product, store.id, external_id=store.store_id,
                                           historical=None if fresh or len(history) > 1 else history)
    listing_snapshot.verify(snapshot, task.product_id, task.store_id)
    offers = offer_guard.snapshot_offers(snapshot)
    if history - offers:
        raise ValueError('历史货号与快照不一致，请人工核对原发布记录')
    # Keep the same identity reserved through queueing and every replay.
    offer_guard.reserve(session, task, offers, external_id=store.store_id)
    task.listing_snapshot = snapshot
    return never_sent


def _execute_task(task_id):
    with session_scope() as session:
        task=session.get(PublishTask,task_id)
        if not task:return
        record=session.scalar(select(PublishRecord).where(PublishRecord.publish_task_id==task.id).order_by(PublishRecord.id.desc()))
        if record is None:
            record=session.scalar(select(PublishRecord).where(PublishRecord.product_id==task.product_id,PublishRecord.status=='pending').order_by(PublishRecord.id.desc()))
        never_sent = False
        try:
            never_sent = _never_submitted(task)
            store = _task_store(session, task)
            offer_guard.lock_store(session, store.id, external_id=store.store_id)
            product = catalog_service.find_by_id(session, task.product_id, for_update=True)
            if record and (record.store_id not in (None, store.id) or record.product_id != task.product_id):
                raise ValueError('发布记录与目标商品或店铺冲突')
            if not product:
                raise ValueError(f'关联的采集箱商品不存在（可能已被删除）：{task.product_id}')
            if task.listing_snapshot is None or not never_sent:
                _guard_replay(session, task, product, store)
                session.flush()
            task.status = 'processing'
            task.progress = {'step': 'building_payload'}
            task.updated_at = now()
            cid,key,_=_store_creds(session,store)
            if not cid or not key: raise ValueError('目标店铺未配置有效 Ozon API 凭证')
            items, diagnostics = _prepare_product_for_publish(
                session, product, task.publish_mode, task.price_offset, store_id=task.store_id,
                snapshot=task.listing_snapshot,
            )
            adapter = get_adapter(task.platform)
            offer_guard.reserve(session, task, offer_guard.item_offers(items), external_id=store.store_id)
            task.progress = {'step': 'submitting', 'item_count': len(items), 'diagnostics': diagnostics}
            session.commit()
            never_sent = False
            result = _submit_with_retry(adapter, items, cid, key)
            payload=result.get('result') or result
            task.ozon_task_id=str(payload.get('task_id') or '') or None
            task.error = None
            task.errors = []
            task.progress={'step':'submitted','item_count':len(items),'diagnostics':diagnostics}
            if record:
                record.status='processing'
                record.ozon_task_id=task.ozon_task_id
                record.error = None
                record.errors = []
            catalog_service.update_product(session, task.product_id, {'status': 'scheduled', 'publishStatus': 'processing', 'publishTaskId': task.id})
            if not task.ozon_task_id:
                # Ozon 未返回 task_id 说明提交未成功（旧版同样视为失败并允许重试），
                # 不能当成功，否则"没提交上"会被显示为已发布。
                raise ValueError('Ozon API 未返回 task_id，提交未成功，请重试')
        except Exception as exc:
            import traceback
            traceback.print_exc()
            if not session.is_active:
                session.rollback()
            task.status = 'failed'
            task.error = str(exc)
            task.errors = [str(exc)]
            task.progress = {**(task.progress or {}), 'step': 'failed', 'neverSubmitted': never_sent}
            if never_sent:
                offer_guard.release_never_submitted(session, task)
            catalog_service.update_product(session, task.product_id, {'status': 'unpublished', 'publishStatus': 'failed', 'publishTaskId': task.id})
            if record: record.status='failed';record.error=str(exc);record.errors=[str(exc)]
        session.flush()

def get_task(session,task_id):
    row=session.get(PublishTask,task_id);return task_dict(row) if row else None

def list_tasks(session,limit=100): return [task_dict(x) for x in session.scalars(select(PublishTask).order_by(PublishTask.created_at.desc()).limit(limit)).all()]
def list_records(session,status='',keyword='',store_id=None,page=1,page_size=20):
    stmt=select(PublishRecord)
    if status:stmt=stmt.where(PublishRecord.status==status)
    if store_id:
        # 记录里 store_id 存的是本地主键；若传 Ozon 店铺 ID 先解析
        store = store_service.resolve_store(session, store_id)
        stmt=stmt.where(PublishRecord.store_id==(store.id if store else int(store_id)))
    if keyword:
        like=f'%{keyword}%';stmt=stmt.where((PublishRecord.title.ilike(like))|(PublishRecord.source_name.ilike(like))|(PublishRecord.source_id.ilike(like))|(PublishRecord.publisher.ilike(like))|(PublishRecord.ozon_product_id.ilike(like)))
    total=int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows=session.scalars(stmt.order_by(PublishRecord.created_at.desc()).limit(page_size).offset((page-1)*page_size)).all()

    # 预加载对应的 PublishTask，回填库存及库存状态（供前端「售价 / 库存」对齐显示）
    task_ids = [r.publish_task_id for r in rows if r.publish_task_id]
    tasks_by_id = {}
    if task_ids:
        tasks = session.scalars(select(PublishTask).where(PublishTask.id.in_(task_ids))).all()
        tasks_by_id = {t.id: t for t in tasks}

    return [record_dict(x, tasks_by_id.get(x.publish_task_id)) for x in rows], total

def record_stats(session):
    values={x:0 for x in ['pending','processing','published','failed','cancelled','published_with_errors']}
    for status,cnt in session.execute(select(PublishRecord.status,func.count()).group_by(PublishRecord.status)).all():values[status]=cnt
    return {'stats':values,'total':sum(values.values())}

def list_warehouses(session, store_id):
    """按店铺拉取 Ozon 仓库列表（供批量上架选仓库）。"""
    cid, key, _ = _store_creds(session, store_id)
    if not cid or not key:
        raise ValueError('目标店铺未配置有效的 Ozon API 凭证')
    result = ozon_client.list_warehouses(client_id=cid, api_key=key)
    rows = result.get('warehouses') or []
    return [{'warehouseId': w.get('warehouse_id'), 'name': w.get('name'),
             'status': w.get('status'), 'isRfbs': w.get('is_rfbs')} for w in rows if w.get('warehouse_id')]


def get_limits(session, store_id):
    """按店铺拉取上品额度（/v4/product/info/limit）。"""
    cid, key, _ = _store_creds(session, store_id)
    if not cid or not key:
        raise ValueError('目标店铺未配置有效的 Ozon API 凭证')
    data = ozon_client.get_product_limit(client_id=cid, api_key=key)
    daily = data.get('daily_create') or {}
    total = data.get('total') or {}
    return {'dailyRemain': max(0, int(daily.get('limit') or 0) - int(daily.get('usage') or 0)),
            'dailyLimit': daily.get('limit'), 'dailyUsage': daily.get('usage'),
            'totalRemain': max(0, int(total.get('limit') or 0) - int(total.get('usage') or 0)),
            'totalLimit': total.get('limit'), 'totalUsage': total.get('usage')}


def list_stores_publish_options(session):
    """汇总所有有效店铺的上架配置选项（仓库列表与今日剩余上品额度）。"""
    stores = store_service.find_all(session)
    result = []
    for s in stores:
        if s.auth_status not in ("active", "已授权"):
            continue
        store_id = s.id
        warehouses = []
        wh_err = None
        try:
            warehouses = list_warehouses(session, store_id)
        except Exception as e:
            wh_err = str(e)

        limits = None
        lim_err = None
        try:
            limits = get_limits(session, store_id)
        except Exception as e:
            lim_err = str(e)

        result.append({
            "id": s.id,
            "name": s.alias or s.store_id or f"店铺 {s.id}",
            "storeId": str(s.store_id or ""),
            "currency": s.currency or "RUB",
            "warehouses": warehouses,
            "warehouseError": wh_err,
            "limits": limits,
            "limitError": lim_err,
        })
    return {"stores": result}


def _is_stock_error_part(part):
    text = str(part or '').strip()
    if not text:
        return True
    if any(text.startswith(prefix) for prefix in _STOCK_ERROR_PREFIXES):
        return True
    return any(text == msg or text.startswith(msg) for msg in _STOCK_STATUS_MESSAGES)


def _remove_error_block(error, message):
    text = str(error or '')
    block = str(message or '').strip()
    if not text or not block:
        return text
    index = text.rfind(block)
    if index < 0:
        return text
    before = text[:index]
    after = text[index + len(block):]
    if before.endswith('；'):
        before = before[:-1]
    if after.startswith('；'):
        after = after[1:]
    return before + after


def _strip_stock_error_parts(task):
    """整段移除上次写入的库存错误，兼容历史无标记的组合错误文本。"""
    progress = dict(task.progress or {})
    previous = progress.pop('stock_error_message', None)
    task.progress = progress
    if not task.error:
        return
    error = str(task.error)
    if previous:
        error = _remove_error_block(error, previous)
    parts = []
    skipping_legacy = False
    for part in error.split('；'):
        if not skipping_legacy and _is_stock_error_part(part):
            # 历史版本无 stock_error_message：库存错误位于尾部，从首个库存片段起整段丢弃。
            skipping_legacy = True
            continue
        if not skipping_legacy:
            parts.append(part)
    text = '；'.join(p for p in parts if p.strip())
    task.error = text or None


def _set_stock_error(task, message):
    """先整段移除旧库存错误，再记录并写入当前库存错误，避免重复叠加。"""
    _strip_stock_error_parts(task)
    progress = dict(task.progress or {})
    if not message:
        task.progress = progress
        return
    msg = str(message)
    task.error = (task.error + '；' if task.error else '') + msg
    progress['stock_error_message'] = msg
    task.progress = progress


def _mark_stock_waiting(task, message):
    task.stock_status = STOCK_WAIT_STATUS
    _set_stock_error(task, message)


def _stock_pending_message(text):
    low = str(text or '').lower()
    if any(tok in low for tok in _STOCK_PRICE_TOKENS):
        return STOCK_PRICE_WAIT_MESSAGE
    if any(tok in low for tok in _STOCK_MODERATION_TOKENS):
        return STOCK_WAIT_MESSAGE
    return None


def _product_info_error_texts(info):
    texts = []
    for item in (info or {}).get('errors') or []:
        if isinstance(item, dict):
            texts_block = item.get('texts') or {}
            desc = (
                texts_block.get('description')
                or texts_block.get('message')
                or item.get('description')
                or item.get('message')
                or item.get('code')
                or ''
            )
        else:
            desc = str(item)
        if desc:
            texts.append(str(desc))
    return texts


def _rejected_stock_message(info):
    translated = translate_error_items(_product_info_error_texts(info))
    if translated:
        return '；'.join(translated[:3])
    return STOCK_REJECTED_MESSAGE


def _stock_readiness(product_info):
    """审核/可售状态就绪后才允许调用 /v2/products/stocks。

    返回 ``(state, message)``，state 取值 ready/waiting/failed/unknown。
    """
    if not product_info:
        return 'unknown', STOCK_UNKNOWN_MESSAGE
    statuses = product_info.get('statuses') or {}
    moderate = str(statuses.get('moderate_status') or '').strip().lower()
    status = str(statuses.get('status') or '').strip().lower()
    failed = str(statuses.get('status_failed') or '').strip().lower()
    if failed and failed not in ('none', 'null', 'ok', 'approved', 'success'):
        return 'failed', _rejected_stock_message(product_info)
    if moderate in ('declined', 'rejected', 'failed', 'canceled', 'cancelled'):
        return 'failed', _rejected_stock_message(product_info)
    if moderate and moderate != 'approved':
        return 'waiting', STOCK_WAIT_MESSAGE
    if status in _STOCK_ONSALE_STATUSES:
        return 'ready', None
    if not moderate and not status:
        return 'unknown', STOCK_UNKNOWN_MESSAGE
    if moderate == 'approved':
        return 'waiting', STOCK_WAIT_MESSAGE
    return 'waiting', STOCK_WAIT_MESSAGE


def _is_card_or_duplicate_rejection(product_info):
    statuses = (product_info or {}).get('statuses') or {}
    state = ' '.join(str(statuses.get(key) or '') for key in ('moderate_status', 'status_failed')).lower()
    errors = (product_info or {}).get('errors') or []
    error_text = ' '.join(
        ' '.join(str(error.get(key) or '') for key in ('code', 'message', 'description'))
        + ' ' + ' '.join(str(value or '') for value in (error.get('texts') or {}).values())
        for error in errors if isinstance(error, dict)
    ).lower()
    rejected = any(token in state for token in ('declined', 'rejected'))
    card_reason = any(token in error_text or token in state for token in (
        'crossborder_duplicate_limit', 'product is not created',
        'товар отклон', 'недоступен к созданию', 'одинаковых товаров',
    ))
    return rejected and card_reason


def _bump_stock_attempts(task):
    progress = dict(task.progress or {})
    progress['stock_sync_attempts'] = int(progress.get('stock_sync_attempts') or 0) + 1
    task.progress = progress
    return progress


def _row_stock_key(row):
    if row.get('product_id'):
        return f"pid:{row['product_id']}"
    return f"offer:{row.get('offer_id') or ''}"


def _get_row_product_info(row, cid, key, cache):
    pid = row.get('product_id')
    if pid:
        pid_key = int(pid)
        if pid_key in cache:
            return cache[pid_key]
        try:
            info = ozon_client.get_product_info(product_id=pid_key, client_id=cid, api_key=key)
        except Exception:  # noqa: BLE001 - 探测失败按未知状态等待
            info = None
        cache[pid_key] = info
        return info
    offer = row.get('offer_id')
    if offer:
        offer_key = ('offer', str(offer))
        if offer_key in cache:
            return cache[offer_key]
        try:
            info = ozon_client.get_product_info(offer_id=str(offer), client_id=cid, api_key=key)
        except Exception:  # noqa: BLE001
            info = None
        cache[offer_key] = info
        return info
    return None


def _prefetch_product_infos(rows, cid, key, cache):
    """多 SKU 时按任务批量预取 product_info，避免逐条请求形成 N+1。"""
    pid_keys = []
    offer_keys = []
    for row in rows:
        pid = row.get('product_id')
        if pid:
            try:
                pid_int = int(pid)
            except (TypeError, ValueError):
                continue
            if pid_int not in cache and pid_int not in pid_keys:
                pid_keys.append(pid_int)
        else:
            offer = row.get('offer_id')
            if offer:
                offer_key = ('offer', str(offer))
                if offer_key not in cache and str(offer) not in offer_keys:
                    offer_keys.append(str(offer))

    if len(pid_keys) + len(offer_keys) < 2:
        return

    if pid_keys:
        try:
            items = ozon_client.get_product_info_list(
                pid_keys, client_id=cid, api_key=key, max_ids=max(100, len(pid_keys)),
            )
        except Exception:  # noqa: BLE001 - 批量失败时回退逐条探测
            items = None
        for item in items or []:
            if not isinstance(item, dict):
                continue
            pid = item.get('id') or item.get('product_id') or item.get('productId')
            try:
                pid_int = int(pid)
            except (TypeError, ValueError):
                continue
            if pid_int in pid_keys:
                cache[pid_int] = item
    if offer_keys:
        try:
            items = ozon_client.get_product_info_list(
                [], client_id=cid, api_key=key, offer_ids=offer_keys,
                max_ids=max(100, len(offer_keys)),
            )
        except Exception:  # noqa: BLE001
            items = None
        for item in items or []:
            if not isinstance(item, dict):
                continue
            offer = item.get('offer_id') or item.get('offerId')
            if offer and str(offer) in offer_keys:
                cache[('offer', str(offer))] = item


def _error_text_entries(errors):
    texts = []
    for error in errors or []:
        if isinstance(error, dict):
            text = ' '.join(
                str(error.get(k) or '') for k in ('code', 'message', 'description') if error.get(k)
            )
        else:
            text = str(error or '')
        if text.strip():
            texts.append(text.strip())
    return texts


def _row_stock_pending_message(errors):
    texts = _error_text_entries(errors)
    if not texts:
        return None
    pending = [_stock_pending_message(text) for text in texts]
    if all(pending):
        if any(msg == STOCK_PRICE_WAIT_MESSAGE for msg in pending):
            return STOCK_PRICE_WAIT_MESSAGE
        return STOCK_WAIT_MESSAGE
    return None


def _row_stock_permanent_errors(errors):
    texts = _error_text_entries(errors)
    return [text for text in texts if _stock_pending_message(text) is None]


def _match_stock_result(sent_row, result_rows, used, index, total):
    pid = sent_row.get('product_id')
    offer = sent_row.get('offer_id')
    for i, row in enumerate(result_rows):
        if i in used:
            continue
        rpid = row.get('product_id') or row.get('productId')
        roffer = row.get('offer_id') or row.get('offerId')
        if pid and rpid and str(pid) == str(rpid):
            used.add(i)
            return row
        if offer and roffer and str(offer) == str(roffer):
            used.add(i)
            return row
    if index < len(result_rows) and index not in used:
        row = result_rows[index]
        rpid = row.get('product_id') or row.get('productId')
        roffer = row.get('offer_id') or row.get('offerId')
        if not rpid and not roffer and len(result_rows) == total:
            used.add(index)
            return row
    return None


def _apply_stock_if_configured(session, task, items, cid, key, product_infos=None):
    """发布成功且任务填了库存/仓库时，自动调 /v2/products/stocks 设库存。

    顺序硬约束：先 import → 审核通过 → 才能设库存。每次尝试（含等待/未知）
    都计入 stock_sync_attempts，达到上限后显式置 failed 并停止自动轮询。
    """
    if task.stock is None:
        return
    if not task.warehouse_id:
        task.stock_status = 'no_warehouse'
        return
    rows = []
    for entry in (items or []):
        pid = entry.get('product_id') or entry.get('productId')
        offer = entry.get('offer_id') or entry.get('offerId')
        if not pid and not offer:
            continue
        rows.append({'offer_id': str(offer or ''), 'product_id': int(pid) if pid else None,
                     'stock': int(task.stock), 'warehouse_id': int(task.warehouse_id)})
    if not rows and task.ozon_product_ids:
        for pid in task.ozon_product_ids:
            rows.append({
                'offer_id': '',
                'product_id': int(pid) if str(pid).isdigit() else None,
                'stock': int(task.stock),
                'warehouse_id': int(task.warehouse_id)
            })
    if not rows:
        task.stock_status = 'no_product'
        return

    progress = dict(task.progress or {})
    attempts = int(progress.get('stock_sync_attempts') or 0) + 1
    progress['stock_sync_attempts'] = attempts
    done_keys = {str(k) for k in (progress.get('stock_done_keys') or [])}
    rejected_keys = {str(k) for k in (progress.get('stock_rejected_keys') or [])}
    rejected_messages = {
        str(k): str(v) for k, v in (progress.get('stock_rejected_messages') or {}).items() if v
    }
    rejected_keys.update(rejected_messages)
    all_keys = {_row_stock_key(row) for row in rows}
    pending_rows = [
        row for row in rows
        if _row_stock_key(row) not in done_keys and _row_stock_key(row) not in rejected_keys
    ]

    cache = product_infos if product_infos is not None else {}
    if pending_rows:
        _prefetch_product_infos(pending_rows, cid, key, cache)
    ready_rows = []
    waiting_msgs = []
    permanent_msgs = []
    moderation_rejected_msgs = []
    has_unknown = False
    for row in pending_rows:
        info = _get_row_product_info(row, cid, key, cache)
        state, msg = _stock_readiness(info)
        if state == 'ready':
            ready_rows.append(row)
        elif state == 'waiting':
            waiting_msgs.append(msg or STOCK_WAIT_MESSAGE)
        elif state == 'failed':
            row_key = _row_stock_key(row)
            rejected_keys.add(row_key)
            rejected_messages[row_key] = msg or STOCK_REJECTED_MESSAGE
            if _is_card_or_duplicate_rejection(info):
                moderation_rejected_msgs.append(msg or STOCK_REJECTED_MESSAGE)
        else:
            has_unknown = True

    if ready_rows:
        try:
            result = ozon_client.update_stocks(ready_rows, client_id=cid, api_key=key)
        except Exception as exc:  # noqa: BLE001 - 库存失败不影响已发布状态
            raw = str(getattr(exc, 'message', '') or exc)
            pending_msg = _stock_pending_message(raw)
            if pending_msg:
                waiting_msgs.append(pending_msg)
            else:
                translated = translate_ozon_error(raw)
                permanent_msgs.append(translated or raw or '库存设置异常')
        else:
            result_rows = (result or {}).get('result') or [] if isinstance(result, dict) else []
            used = set()
            for index, sent in enumerate(ready_rows):
                matched = _match_stock_result(sent, result_rows, used, index, len(ready_rows))
                if matched is None:
                    permanent_msgs.append('库存设置未全部成功')
                    continue
                errors = matched.get('errors') or []
                if matched.get('updated') and not errors:
                    done_keys.add(_row_stock_key(sent))
                    continue
                pending_msg = _row_stock_pending_message(errors)
                if pending_msg:
                    waiting_msgs.append(pending_msg)
                    continue
                raw_errs = _row_stock_permanent_errors(errors)
                if not raw_errs:
                    raw_errs = ['库存设置未全部成功']
                permanent_msgs.extend(translate_error_items(raw_errs) or raw_errs)

    if done_keys:
        progress['stock_done_keys'] = sorted(done_keys)
    else:
        progress.pop('stock_done_keys', None)
    active_rejected = rejected_keys & all_keys if all_keys else rejected_keys
    if active_rejected:
        progress['stock_rejected_keys'] = sorted(active_rejected)
        progress['stock_rejected_messages'] = {
            key: rejected_messages.get(key) or STOCK_REJECTED_MESSAGE
            for key in sorted(active_rejected)
        }
    else:
        progress.pop('stock_rejected_keys', None)
        progress.pop('stock_rejected_messages', None)
    rejected_msgs = [
        rejected_messages.get(key) or STOCK_REJECTED_MESSAGE
        for key in sorted(active_rejected)
    ]

    if moderation_rejected_msgs:
        message = '；'.join(dict.fromkeys(moderation_rejected_msgs))
        task.status = 'failed'
        task.stock_status = 'failed'
        task.error = message
        progress['stock_terminal'] = True
        progress['moderation_rejected'] = True
        progress.pop('stock_last_error', None)
        task.progress = progress
        catalog_service.update_product(session, task.product_id, {
            'status': 'unpublished', 'publishStatus': 'failed', 'publishTaskId': task.id,
        })
        record = session.scalar(select(PublishRecord).where(PublishRecord.publish_task_id == task.id))
        if record:
            record.status = 'failed'
            record.error = message
            record.errors = task.errors
        return

    if rejected_msgs or permanent_msgs:
        parts = list(dict.fromkeys([*rejected_msgs, *permanent_msgs]))
        message = f"库存设置失败: {'；'.join(parts)}"
        all_terminal = bool(all_keys) and all(
            key in done_keys or key in rejected_keys for key in all_keys
        )
        terminal = all_terminal or attempts >= STOCK_SYNC_MAX_ATTEMPTS
        if attempts >= STOCK_SYNC_MAX_ATTEMPTS:
            message = f'{message}；{STOCK_MAX_ATTEMPTS_MESSAGE}'
        task.stock_status = 'failed'
        if terminal:
            progress['stock_terminal'] = True
        else:
            progress.pop('stock_terminal', None)
        progress.pop('stock_last_error', None)
        task.progress = progress
        _set_stock_error(task, message)
        return

    if waiting_msgs or has_unknown:
        if any(msg == STOCK_PRICE_WAIT_MESSAGE for msg in waiting_msgs):
            wait_msg = STOCK_PRICE_WAIT_MESSAGE
            cap_msg = STOCK_PRICE_CAP_MESSAGE
        elif any(msg == STOCK_WAIT_MESSAGE for msg in waiting_msgs):
            wait_msg = STOCK_WAIT_MESSAGE
            cap_msg = STOCK_WAIT_CAP_MESSAGE
        else:
            wait_msg = STOCK_UNKNOWN_MESSAGE
            cap_msg = STOCK_UNKNOWN_CAP_MESSAGE
        if attempts >= STOCK_SYNC_MAX_ATTEMPTS:
            task.stock_status = 'failed'
            progress['stock_terminal'] = True
            progress.pop('stock_last_error', None)
            task.progress = progress
            _set_stock_error(task, cap_msg)
            return
        task.stock_status = STOCK_WAIT_STATUS
        progress.pop('stock_terminal', None)
        progress.pop('stock_last_error', None)
        task.progress = progress
        _set_stock_error(task, wait_msg)
        return

    progress['stock_sync_attempts'] = 0
    progress.pop('stock_done_keys', None)
    progress.pop('stock_rejected_keys', None)
    progress.pop('stock_rejected_messages', None)
    progress.pop('stock_terminal', None)
    progress.pop('stock_last_error', None)
    task.progress = progress
    task.stock_status = 'done'
    _strip_stock_error_parts(task)


def _record_published_refresh_failure(session, task, message):
    task.updated_at = _clock(session)
    progress = dict(task.progress or {})
    if message:
        progress['stock_last_error'] = str(message)
    task.progress = progress


def _refresh_published_task_stock(session, task, cid, key):
    """已发布任务只做库存探测/同步，不驱动发布状态机与 catalog 状态。"""
    items = []
    ozon_ids = []
    if task.ozon_task_id:
        result = get_adapter(task.platform).status(task.ozon_task_id, client_id=cid, api_key=key)
        items = (result.get('result') or {}).get('items') or []
        ozon_ids = [
            str(x.get('product_id') or x.get('productId') or '')
            for x in items if x.get('product_id') or x.get('productId')
        ]
        if ozon_ids:
            task.ozon_product_ids = ozon_ids
    if task.stock is not None and task.stock_status != 'done':
        _apply_stock_if_configured(session, task, items, cid, key)
    progress = dict(task.progress or {})
    progress['step'] = 'polled'
    if items:
        progress['statuses'] = [str(x.get('status', '')).lower() for x in items]
    if ozon_ids:
        progress['ozonProductIds'] = ozon_ids
    task.progress = progress
    task.updated_at = _clock(session)
    rec = session.scalar(select(PublishRecord).where(PublishRecord.publish_task_id == task.id))
    if rec:
        rec.error = task.error


def _normalize_ozon_raw_error(err, *, source=None, product_id=None, offer_id=None):
    """把 Ozon 异步/审核错误规范为可 JSON 持久化的原始对象（不翻译、不丢字段）。"""
    if isinstance(err, dict):
        raw = copy.deepcopy(err)
        texts = raw.get('texts') if isinstance(raw.get('texts'), dict) else {}
        if not raw.get('description') and texts.get('description'):
            raw['description'] = str(texts.get('description'))
        if not raw.get('message') and texts.get('message'):
            raw['message'] = str(texts.get('message'))
        if raw.get('attributeId') not in (None, '') and raw.get('attribute_id') in (None, ''):
            raw['attribute_id'] = raw['attributeId']
        if raw.get('attributeName') not in (None, '') and raw.get('attribute_name') in (None, ''):
            raw['attribute_name'] = raw['attributeName']
        if source:
            raw.setdefault('source', source)
        if product_id not in (None, ''):
            raw.setdefault('productId', product_id)
        if offer_id not in (None, ''):
            raw.setdefault('offerId', offer_id)
        return raw
    raw = {'message': str(err)}
    if source:
        raw['source'] = source
    if product_id not in (None, ''):
        raw['productId'] = product_id
    if offer_id not in (None, ''):
        raw['offerId'] = offer_id
    return raw


def _dedupe_raw_ozon_errors(raw_errors):
    seen = set()
    result = []
    for raw in raw_errors or []:
        try:
            key = json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:  # noqa: BLE001
            key = str(raw)
        if key in seen:
            continue
        seen.add(key)
        result.append(raw)
    return result


def refresh_task(session, task_id):
    task = session.get(PublishTask, task_id)
    if not task:
        raise ValueError('发布任务不存在')
    if not task.ozon_task_id:
        return task_dict(task)
    cid, key, _ = _store_creds(session, task.store_id)
    published_at_entry = task.status in _PUBLISHED_STATUSES
    if not cid or not key:
        if published_at_entry:
            _record_published_refresh_failure(session, task, '目标店铺未配置有效 Ozon API 凭证')
            session.flush()
        raise ValueError('目标店铺未配置有效 Ozon API 凭证')
    if published_at_entry:
        try:
            _refresh_published_task_stock(session, task, cid, key)
        except ozon_client.OzonAPIError as exc:
            _record_published_refresh_failure(session, task, exc.message)
            session.flush()
            raise ValueError(translate_ozon_error(exc.message)) from exc
        except Exception as exc:
            _record_published_refresh_failure(session, task, str(exc))
            session.flush()
            raise
        session.flush()
        return task_dict(task)
    try:
        result = get_adapter(task.platform).status(task.ozon_task_id, client_id=cid, api_key=key)
        items = (result.get('result') or {}).get('items') or []
        statuses = [str(x.get('status', '')).lower() for x in items]
        ozon_ids = [str(x.get('product_id') or x.get('productId') or '') for x in items if x.get('product_id') or x.get('productId')]
        if ozon_ids:
            task.ozon_product_ids = ozon_ids

        # 逐项错误明细：保留 Ozon 原始错误对象（含 code/attribute_id/attribute_name/
        # description/level 等），翻译只用于展示字段；检测是否有 fatal/error 级别错误。
        raw_errors = []
        has_fatal_error = False
        for entry in items:
            entry_product_id = entry.get('product_id') or entry.get('productId')
            entry_offer_id = entry.get('offer_id') or entry.get('offerId')
            for err in (entry.get('errors') or []):
                raw = _normalize_ozon_raw_error(
                    err,
                    source='import_info',
                    product_id=entry_product_id,
                    offer_id=entry_offer_id,
                )
                raw_errors.append(raw)
                lvl = str(raw.get('level') or '').lower()
                if lvl in ('error', 'critical', 'fatal', 'error_level_error'):
                    has_fatal_error = True

        # 若已分配 Ozon Product ID，进一步探测 Ozon 官方审核状态（机审/人工审核结果）
        # 多 SKU 时先按任务批量预取，避免每个 SKU 逐条请求形成 N+1。
        p_info = None
        product_infos = {}
        if ozon_ids:
            probe_rows = []
            for entry in items:
                p_pid = entry.get('product_id') or entry.get('productId')
                p_offer = entry.get('offer_id') or entry.get('offerId')
                if not p_pid and not p_offer:
                    continue
                try:
                    pid_int = int(p_pid) if p_pid else None
                except (TypeError, ValueError):
                    pid_int = None
                probe_rows.append({'product_id': pid_int, 'offer_id': str(p_offer or '')})
            if not probe_rows:
                for pid in ozon_ids:
                    if str(pid).isdigit():
                        probe_rows.append({'product_id': int(pid), 'offer_id': ''})
            _prefetch_product_infos(probe_rows, cid, key, product_infos)
            first_pid = next((int(x) for x in ozon_ids if str(x).isdigit()), None)
            if first_pid:
                if first_pid in product_infos:
                    p_info = product_infos[first_pid]
                else:
                    try:
                        p_info = ozon_client.get_product_info(product_id=first_pid, client_id=cid, api_key=key)
                    except Exception:
                        p_info = None
                    product_infos[first_pid] = p_info
                if isinstance(p_info, dict):
                    p_statuses = p_info.get('statuses') or {}
                    mod_status = str(p_statuses.get('moderate_status') or p_statuses.get('status_failed') or '').lower()
                    if mod_status in ('declined', 'failed', 'rejected'):
                        has_fatal_error = True
                    for p_err in (p_info.get('errors') or []):
                        raw = _normalize_ozon_raw_error(
                            p_err,
                            source='product_info',
                            product_id=first_pid,
                        )
                        raw_errors.append(raw)
                        lvl = str(raw.get('level') or '').lower()
                        if lvl in ('error', 'critical', 'fatal', 'error_level_error') or mod_status in ('declined', 'failed'):
                            has_fatal_error = True

        raw_errors = _dedupe_raw_ozon_errors(raw_errors)
        translated_errors = translate_error_items(raw_errors)
        if raw_errors:
            # 现有 JSON 字段 task.errors/record.errors 保存原始错误对象；task_dict/record_dict
            # 返回时用 translate_error_items 翻译为展示文本，前端仍拿 string[]。
            task.errors = raw_errors
        elif translated_errors:
            task.errors = translated_errors

        ok_statuses = {'imported', 'active', 'completed'}
        bad_statuses = {'error', 'failed', 'rejected'}

        # 核心判断：如果包含 fatal 错误，或者状态属于 error/failed/rejected，说明 Ozon 未建卡成功
        if has_fatal_error or any(x in bad_statuses for x in statuses):
            task.status = 'failed'
            task.error = '；'.join(translated_errors[:3]) or 'Ozon 建卡校验失败'
            catalog_service.update_product(session, task.product_id, {'status': 'unpublished', 'publishStatus': 'failed', 'publishTaskId': task.id})
        elif (statuses and all(x in ok_statuses for x in statuses)) or ozon_ids:
            if not translated_errors:
                task.status = 'published'
                task.error = None
                catalog_service.update_product(session, task.product_id, {'status': 'published', 'publishStatus': 'published', 'publishTaskId': task.id, 'ozonProductId': ozon_ids[0] if ozon_ids else None})
            else:
                task.status = 'published_with_errors'
                task.error = '；'.join(translated_errors[:3])
                catalog_service.update_product(session, task.product_id, {'status': 'published', 'publishStatus': 'published', 'publishTaskId': task.id, 'ozonProductId': ozon_ids[0] if ozon_ids else None})

            # 只要商品分配了 Ozon Product ID 且任务配置了库存，就尝试同步库存
            if task.stock is not None and task.stock_status != 'done':
                _apply_stock_if_configured(session, task, items, cid, key, product_infos=product_infos)
        elif statuses and all(x in {'skipped'} for x in statuses):
            task.status = 'skipped'
            task.error = '；'.join(translated_errors) or 'Ozon 已跳过该商品（未分配商品ID）'
            catalog_service.update_product(session, task.product_id, {'status': 'unpublished', 'publishStatus': 'failed', 'publishTaskId': task.id})
        else:
            task.status = 'processing'
            catalog_service.update_product(session, task.product_id, {'status': 'scheduled', 'publishStatus': 'processing', 'publishTaskId': task.id})

        progress = {
            **dict(task.progress or {}),
            'step': 'polled',
            'statuses': statuses,
            'ozonProductIds': ozon_ids,
        }
        if raw_errors:
            progress['ozonErrors'] = raw_errors
        task.progress = progress
        task.updated_at = _clock(session)
        rec = session.scalar(select(PublishRecord).where(PublishRecord.publish_task_id == task.id))
        if rec:
            rec.status = task.status
            rec.error = task.error
            rec.errors = task.errors
            if ozon_ids:
                rec.ozon_product_id = ozon_ids[0]
    except ozon_client.OzonAPIError as exc:
        raise ValueError(translate_ozon_error(exc.message)) from exc
    session.flush()
    return task_dict(task)


def retry_task(session, task_id):
    observed = session.get(PublishTask, task_id)
    if not observed:
        raise ValueError('发布任务不存在')
    store = _task_store(session, observed)
    offer_guard.lock_store(session, store.id, external_id=store.store_id)
    product = catalog_service.find_by_id(session, observed.product_id, for_update=True)
    if not product:
        raise ValueError('商品不存在')
    task = session.scalar(
        select(PublishTask).where(PublishTask.id == task_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    if not task:
        raise ValueError('发布任务不存在')
    if task.store_id != store.id or task.product_id != observed.product_id:
        raise ValueError('发布任务目标已变更，请重新载入后重试')
    if task.status not in ('failed', 'published_with_errors', 'skipped'):
        raise ValueError('只有失败或未完全成功的任务可以重试')
    never_sent = _guard_replay(session, task, product, store, retry=True)
    task.status = 'pending'
    task.error = None
    task.errors = []
    task.ozon_task_id = None
    task.progress = {'step': 'retry_queued', 'neverSubmitted': never_sent}
    session.flush()
    catalog_service.update_product(session, task.product_id, {'status': 'scheduled', 'publishStatus': 'pending', 'publishTaskId': task.id})
    session.commit()
    jobs.submit('publish', f'重试发布 {task.product_id}', lambda: _execute_task(task.id))
    return task_dict(task)


def sync_task_stock(session, task_id):
    """为指定发布任务独立触发库存同步。"""
    task = session.get(PublishTask, task_id)
    if not task:
        raise ValueError('发布任务不存在')
    if task.stock is None:
        raise ValueError('该任务未配置库存数量')
    if not task.warehouse_id:
        raise ValueError('该任务未配置仓库 ID')
    cid, key, _ = _store_creds(session, task.store_id)
    if not cid or not key:
        raise ValueError('目标店铺未配置有效 Ozon API 凭证')

    items = []
    if task.ozon_task_id:
        try:
            res = get_adapter(task.platform).status(task.ozon_task_id, client_id=cid, api_key=key)
            items = (res.get('result') or {}).get('items') or []
            ozon_ids = [str(x.get('product_id') or x.get('productId') or '') for x in items if x.get('product_id') or x.get('productId')]
            if ozon_ids:
                task.ozon_product_ids = ozon_ids
        except Exception:
            pass

    _apply_stock_if_configured(session, task, items, cid, key)
    task.updated_at = _clock(session)
    rec = session.scalar(select(PublishRecord).where(PublishRecord.publish_task_id == task.id))
    if rec:
        rec.error = task.error
        rec.errors = task.errors
    session.flush()
    return task_dict(task)


def refresh_processing_tasks(session, limit=100):
    """批量轮询处理中任务，以及已发布但仍待同步库存的历史任务。

    已发布任务的库存轮询按 STOCK_SYNC_INTERVAL_SECONDS 间隔进行，
    并受 STOCK_SYNC_MAX_ATTEMPTS 尝试上限与终态标记约束，避免高频或永久轮询。
    """
    limit = max(1, int(limit or 0))
    cutoff = _clock(session) - timedelta(seconds=STOCK_SYNC_INTERVAL_SECONDS)
    terminal_expr = func.coalesce(PublishTask.progress['stock_terminal'].as_boolean(), False)
    attempts_expr = func.coalesce(PublishTask.progress['stock_sync_attempts'].as_integer(), 0)
    published_stock_cond = and_(
        PublishTask.status.in_(('published', 'published_with_errors')),
        PublishTask.stock.is_not(None),
        or_(
            PublishTask.stock_status.in_(('', 'pending', STOCK_WAIT_STATUS, 'failed')),
            PublishTask.stock_status.is_(None),
        ),
        PublishTask.updated_at <= cutoff,
        or_(PublishTask.progress.is_(None), terminal_expr.is_not(True)),
        attempts_expr < STOCK_SYNC_MAX_ATTEMPTS,
    )
    rows = session.scalars(
        select(PublishTask)
        .where(
            PublishTask.ozon_task_id.is_not(None),
            or_(PublishTask.status == 'processing', published_stock_cond),
        )
        .order_by(PublishTask.updated_at.asc())
        .limit(limit)
    ).all()
    tasks = []
    for row in rows:
        if row.status in _PUBLISHED_STATUSES:
            progress = row.progress or {}
            attempts = int(progress.get('stock_sync_attempts') or 0)
            if progress.get('stock_terminal') or attempts >= STOCK_SYNC_MAX_ATTEMPTS:
                continue
        tasks.append(row)
        if len(tasks) >= limit:
            break
    updated = failed = 0
    details = []
    for task in tasks:
        try:
            result = refresh_task(session, task.id)
            details.append({'id': task.id, 'status': result['status']})
            updated += 1
        except ValueError as exc:
            details.append({'id': task.id, 'status': 'error', 'error': str(exc)})
            failed += 1
        except Exception as exc:  # noqa: BLE001 - 单任务异常不阻断其他任务
            if task.status in _PUBLISHED_STATUSES:
                try:
                    _record_published_refresh_failure(session, task, str(exc))
                    session.flush()
                except Exception:  # noqa: BLE001
                    session.rollback()
            details.append({'id': task.id, 'status': 'error', 'error': str(exc)})
            failed += 1
    return {'total': len(tasks), 'updated': updated, 'failed': failed, 'tasks': details}
