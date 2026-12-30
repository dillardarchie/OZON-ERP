from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from erp.modules.catalog import service as catalog
from erp.modules.media import images
from erp.modules.media.models import WatermarkTemplate
from erp.modules.publish import listing_snapshot, service, payload
from erp.modules.publish.adapter import OzonAdapter
from erp.modules.store.models import Store
from erp.modules.template.listing import resolve
from erp.modules.template.models import SkuRule, StoreBinding, VideoTemplate
from erp.shared.platform_sku import ensure_platform_sku_codes


def test_frozen_settings_replay_and_cross_store(api_client, db_session, monkeypatch):
    session = db_session
    sku = SkuRule(name='source', config={'mode': 'custom_prefix_source_sku', 'prefix': 'B'})
    image = WatermarkTemplate(name='mark', config={'enableWatermark': True, 'textWatermark': 'frozen'})
    video = VideoTemplate(name='clip', config={'preset': '1:1', 'durationSec': 5, 'maxImages': 8})
    session.add_all([Store(id=1, store_id='A'), Store(id=2, store_id='B'), sku, image, video])
    session.flush()
    binding = StoreBinding(store_id=2, sku_id=sku.id, image_id=image.id, video_id=video.id)
    session.add(binding)
    session.commit()
    product = api_client.post('/api/products/collect', json={
        'storeId': 1, 'title': 'Queued', 'platform': '1688', 'price': 1200,
        'images': ['https://img.example/a.jpg'], 'descriptionCategoryId': 17028741, 'typeId': 92851,
        'skus': [{'sku': 'R12', 'price': 1200, 'stock': 2}],
    }).json()
    assert product['skus'][0]['offerProvenance'] == {'origin': 'generated', 'value': 'R12'}
    # The legacy Collect editor submits a fresh row without the internal provenance.
    edited = dict(product['skus'][0], stock=3)
    del edited['offerProvenance']
    product = api_client.put('/api/products/' + product['id'], json={'skus': [edited]}).json()
    assert product['skus'][0]['offerProvenance']['value'] == 'R12'
    for store_id, expected in [(1, 'R12'), (2, 'B-R12')]:
        items = service.build_items(product, session=session, store_id=store_id)
        assert items[0]['offer_id'] == expected
    queue, submitted, applied = [], [], []
    monkeypatch.setattr(service.jobs, 'submit', lambda *args: queue.append(args[-1]))
    monkeypatch.setattr(images, 'has_public_hosting', lambda: True)
    monkeypatch.setattr(service, '_store_creds', lambda *_: ('test', 'test', 'B'))

    def process(draft, template_config, template_name):
        applied.append((template_config['textWatermark'], template_name))
        return True, []

    def submit(items, **kwargs):
        submitted.append(items[0]['offer_id'])
        if len(submitted) == 1:
            raise ValueError('fixture failure')
        return {'task_id': 'mock'}

    monkeypatch.setattr(service, 'preprocess_images_for_publish', process)
    monkeypatch.setattr(service.ozon_client, 'import_products', submit)
    task, _ = service.create_task(session, product['id'], 2)
    frozen = deepcopy(task.listing_snapshot)
    assert frozen['sku']['version'] == 1 and frozen['video']['config']['maxImages'] == 8
    assert frozen['image']['hash'] == listing_snapshot.digest(image.config)
    assert frozen['variants'][0]['offerId'] == 'B-R12'
    image.config = {'enableZoom': True}
    sku.config = {'mode': 'system_default'}
    binding.sku_id = binding.image_id = binding.video_id = None
    session.commit()
    queue.pop()()
    session.refresh(task)
    assert task.status == 'failed' and task.error == 'fixture failure'
    replacement = WatermarkTemplate(name='other', config={'enableZoom': True})
    session.add(replacement)
    session.flush()
    binding.image_id = replacement.id
    session.delete(image)
    session.delete(sku)
    session.delete(video)
    session.commit()
    service.retry_task(session, task.id)
    queue.pop()()
    session.expire_all()
    assert task.ozon_task_id == 'mock'
    assert submitted == ['B-R12', 'B-R12'] and applied == [('frozen', 'mark')] * 2
    assert task.listing_snapshot == frozen
    assert catalog.find_by_id(session, product['id'])['skus'][0]['offerId'] == 'R12'
    frozen['image']['config'] = None
    with pytest.raises(ValueError, match='快照'):
        listing_snapshot.verify(frozen, product['id'], 2)


def test_manual_editor_and_invalid_legacy_status(db_session):
    product = catalog.create_product(db_session, {'title': 'Original', 'skus': [
        {'sourceSku': 'R12', 'skuCode': 'OZ12', 'offerProvenance': {'origin': 'generated', 'value': 'OZ12'}}]})
    updated = catalog.update_product(db_session, product['id'], {'skus': [
        {'sourceSku': 'R12', 'skuCode': 'manual', 'offerId': 'manual'}]})
    assert 'offerProvenance' not in updated['skus'][0]
    legacy = catalog.create_product(db_session, {'title': 'Legacy', 'skus': [{'skuCode': '旧码'}]})
    updated = catalog.update_product(db_session, legacy['id'], {'publishStatus': 'failed'})
    assert updated['publishStatus'] == 'failed'
    assert updated['skus'][0]['skuCode'] == '旧码'
    assert 'offerProvenance' not in updated['skus'][0]
    with pytest.raises(ValueError, match='ASCII'):
        listing_snapshot.freeze(db_session, updated, 1)


def test_unmarked_legacy_and_manual_edit(db_session):
    db_session.add(SkuRule(name='prefix', is_default=True, config={'mode': 'custom_prefix', 'prefix': 'X'}))
    db_session.flush()
    product = {'id': 'p', 'skus': [{'sku': 'R12', 'skuCode': 'OZ12'}, {'sku': 'R13'}]}
    rows = ensure_platform_sku_codes(product)
    rows[1]['skuCode'] = 'manual'
    snapshot = listing_snapshot.freeze(db_session, product, 1)
    assert [s['skuCode'] for s in snapshot['variants']] == ['OZ12', 'manual']
    assert len(snapshot['warnings']) == 2
    assert product['skus'][0]['skuCode'] == 'OZ12'


@pytest.mark.parametrize('code', ['中文', 'x' * 51, 'AB\x00CD'])
def test_invalid_offer_rejected_before_submit(db_session, code):
    with pytest.raises(ValueError, match='ASCII'):
        listing_snapshot.freeze(db_session, {'id': 'p', 'skus': [{'skuCode': code}]}, 1)
    for item in [{'offer_id': code}, {'offer_id': 'ok', 'sources': [{'offer_id': code}]}]:
        with pytest.raises(ValueError, match='ASCII'):
            OzonAdapter().submit([item], 'test', 'test')
        checked = payload.validate_ozon_product_items({'descriptionCategoryId': 1, 'typeId': 2}, [item])
        assert not checked['valid'] and 'ASCII' in checked['errors'][0]


def test_disabled_and_legacy_image_priority(db_session):
    image = WatermarkTemplate(name='plain', is_default=True, config={'enableWatermark': True})
    zoom = WatermarkTemplate(name='zoom', is_default=True, config={'enableZoom': True, 'enabled': False})
    db_session.add_all([image, zoom])
    db_session.flush()
    assert resolve(db_session, 1, 'image').name == 'plain'
    image.config = {'enabled': False}
    assert resolve(db_session, 1, 'image').source == 'system'
    zoom.config = {'enableZoom': True}
    assert resolve(db_session, 1, 'image').name == 'zoom'


def test_legacy_retry_and_hosting_policy(db_session, monkeypatch):
    monkeypatch.setattr(images, 'has_public_hosting', lambda: False)
    image = WatermarkTemplate(name='mark', is_default=True, config={'enableWatermark': True, 'textWatermark': 'X'})
    db_session.add_all([Store(id=1, store_id='A'), image])
    product = catalog.create_product(db_session, {'title': 'Legacy', 'skus': [{'skuCode': 'manual'}]})
    task = service.PublishTask(id='old', product_id=product['id'], store_id=1, status='failed',
                               progress={'diagnostics': {'summary': {'offerIds': ['manual']}}})
    db_session.add(task)
    db_session.flush()
    assert not listing_snapshot.freeze(db_session, product, 1)['image']['apply']
    db_session.add(StoreBinding(store_id=1, image_id=image.id))
    db_session.commit()
    monkeypatch.setattr(service.jobs, 'submit', lambda *args: None)
    info = service.retry_task(db_session, task.id)
    db_session.refresh(task)
    assert info['listingSnapshot']['warnings'] == ['变体 1 保留手工或来源未知的历史货号']
    assert task.listing_snapshot['image']['apply']
    with pytest.raises(ValueError, match='公网'):
        service._prepare_product_for_publish(db_session, product, 'split', 0, 1, snapshot=task.listing_snapshot)


def test_snapshot_migration_round_trip():
    path = Path(__file__).parents[1] / 'alembic/versions/0048_publish_listing_snapshot.py'
    spec = spec_from_file_location('snapshot_revision', path)
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    with create_engine('sqlite://').begin() as conn, Operations.context(MigrationContext.configure(conn)):
        sql = conn.exec_driver_sql
        sql('CREATE TABLE publish_tasks (id TEXT PRIMARY KEY, progress JSON)')
        sql("INSERT INTO publish_tasks VALUES ('old','{}')")
        revision.upgrade()
        assert sql('SELECT listing_snapshot FROM publish_tasks').scalar() is None
        sql("UPDATE publish_tasks SET listing_snapshot='{}'")
        revision.downgrade()
        assert [col['name'] for col in inspect(conn).get_columns('publish_tasks')] == ['id', 'progress']
        assert sql('SELECT id, progress FROM publish_tasks').one() == ('old', '{}')
        revision.upgrade()


@pytest.mark.parametrize('direct', [True, False], ids=['selection-direct', 'ordinary'])
def test_top_level_sku_frozen_through_submit(db_session, monkeypatch, direct):
    from datetime import datetime, timezone
    from erp.modules.selection import service as selection
    from erp.modules.selection.models import SelectionAsset

    session = db_session
    rule = SkuRule(name='shop B', config={'mode': 'custom_prefix_source_sku', 'prefix': 'B'})
    session.add_all([Store(id=1, store_id='A'), Store(id=2, store_id='B'), rule])
    session.flush()
    binding = StoreBinding(store_id=2, sku_id=rule.id)
    session.add(binding)
    queue, submitted = [], []
    monkeypatch.setattr(service.jobs, 'submit', lambda *args: queue.append(args[-1]))
    monkeypatch.setattr(service, '_store_creds', lambda *_: ('test', 'test', 'B'))
    monkeypatch.setattr('erp.shared.ozon_enricher.fetch_product_full_detail', lambda *_: {})

    def submit(items, **kwargs):
        submitted.extend(items)
        return {'task_id': 'mock'}

    monkeypatch.setattr(service.ozon_client, 'import_products', submit)
    url = 'https://img.example/r12.jpg'
    if direct:
        session.add(SelectionAsset(id='a', task_name='direct', competitor_sku='R12', title='Single',
                                   image_url=url, current_price_rub=1200, observed_at=datetime.now(timezone.utc)))
        session.flush()
        result = selection.assets_publish(session, ['a'], store_id=2, enrich=False)
        assert result['errors'] == []
        task = session.get(service.PublishTask, result['taskIds'][0])
    else:
        product = catalog.create_product(session, {'title': 'Single', 'sku': 'R12', 'price': 1200, 'images': [url]})
        task, _ = service.create_task(session, product['id'], 2)
    shared = catalog.find_by_id(session, task.product_id)
    assert not shared['skus'] and task.listing_snapshot['singleOfferId'] == 'B-R12'
    assert service.build_items(shared, session=session, store_id=1)[0]['offer_id'] == 'OZ12'
    assert service.build_items(shared, session=session, store_id=2)[0]['offer_id'] == 'B-R12'
    binding.sku_id = None
    catalog.update_product(session, task.product_id, {'descriptionCategoryId': 17028741, 'typeId': 92851})
    session.commit()
    queue.pop()()
    session.expire_all()
    assert task.ozon_task_id == 'mock', task.error
    assert [item['offer_id'] for item in submitted] == ['B-R12']
    assert 'sources' not in submitted[0]
    saved = catalog.find_by_id(session, task.product_id)
    assert saved['sku'] == 'R12' and saved['offerId'] == shared['offerId'] and not saved['skus']


@pytest.mark.parametrize('key', ['sku', 'sourceSku'])
def test_marketplace_legacy_unbound_independent_products(db_session, key):
    # v1.6.20 (1c7053b2) used the 1688 sku itself before falling back to OZ + digits.
    from erp.modules.catalog import normalize

    offers = []
    for source in ('R12', 'B12'):
        draft = {'platform': '1688', 'title': source, 'skus': [{key: source}]}
        for _ in range(2):
            normalize.clean_marketplace_product(draft)
            assert draft['skus'][0]['offerId'] == source
        product = catalog.create_product(db_session, draft)
        for _ in range(2):
            frozen = listing_snapshot.freeze(db_session, product, 1)
            assert frozen['variants'][0]['offerId'] == source
            offers.append(service.build_items(product, session=db_session, store_id=1)[0]['offer_id'])
    assert offers == ['R12', 'R12', 'B12', 'B12']


def test_unbound_no_source_preserves_code_generated_before_id(db_session):
    from erp.modules.catalog import normalize

    product = {'title': 'example', 'skus': [{}]}
    normalize.normalize_publish_fields(product)
    expected = 'OZ8432559198018176091'
    assert product['skus'][0]['offerId'] == expected
    product['id'] = 'id_1234'
    for _ in range(2):
        normalize.normalize_publish_fields(product)
        assert listing_snapshot.freeze(db_session, product, 1)['variants'][0]['offerId'] == expected
        assert service.build_items(product, session=db_session, store_id=1)[0]['offer_id'] == expected
        assert product['skus'][0]['skuCode'] == expected


def test_offer_reservation_migration_round_trip():
    path = Path(__file__).parents[1] / 'alembic/versions/0049_offer_reservations.py'
    spec = spec_from_file_location('reservation_revision', path)
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    with create_engine('sqlite://').begin() as conn, Operations.context(MigrationContext.configure(conn)):
        sql = conn.exec_driver_sql
        sql('CREATE TABLE publish_tasks (id TEXT PRIMARY KEY, progress JSON)')
        sql("INSERT INTO publish_tasks VALUES ('old','{}')")
        revision.upgrade()
        assert inspect(conn).get_pk_constraint('offer_reservations')['constrained_columns'] == ['store_id', 'offer_id']
        sql("INSERT INTO offer_reservations(store_id,offer_id,product_id,task_id) VALUES (1,'123','p','old')")
        with pytest.raises(RuntimeError, match='non-empty'):
            revision.downgrade()
        assert sql('SELECT offer_id FROM offer_reservations').scalar() == '123'
        sql('DELETE FROM offer_reservations')
        revision.downgrade()
        assert not inspect(conn).has_table('offer_reservations')
        assert sql('SELECT id, progress FROM publish_tasks').one() == ('old', '{}')
        revision.upgrade()
        assert inspect(conn).has_table('offer_reservations')


def test_offer_reservation_claim_migration_preserves_multiple_owners():
    path = Path(__file__).parents[1] / 'alembic/versions/0050_offer_reservation_claims.py'
    spec = spec_from_file_location('reservation_claim_revision', path)
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    with create_engine('sqlite://').begin() as conn, Operations.context(MigrationContext.configure(conn)):
        sql = conn.exec_driver_sql
        sql('CREATE TABLE offer_reservations (store_id INTEGER, offer_id TEXT, product_id TEXT, task_id TEXT, PRIMARY KEY (store_id, offer_id))')
        sql("INSERT INTO offer_reservations VALUES (1,'X','p','first')")
        revision.upgrade()
        assert sql('SELECT task_id FROM offer_reservation_claims').scalar() == 'first'
        sql("INSERT INTO offer_reservation_claims(store_id,offer_id,task_id) VALUES (1,'X','second')")
        with pytest.raises(RuntimeError, match='additional owners'):
            revision.downgrade()
        assert sql('SELECT count(*) FROM offer_reservation_claims').scalar() == 2
        sql("DELETE FROM offer_reservation_claims WHERE task_id='second'")
        revision.downgrade()
        assert not inspect(conn).has_table('offer_reservation_claims')
        assert sql('SELECT task_id FROM offer_reservations').scalar() == 'first'
        revision.upgrade()
        assert sql('SELECT task_id FROM offer_reservation_claims').scalar() == 'first'
