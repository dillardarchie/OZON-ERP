from copy import deepcopy

import pytest

from erp.modules.catalog import normalize, service as catalog
from erp.modules.online_products.models import OnlineProduct
from erp.modules.publish import listing_snapshot, service
from erp.modules.publish.models import PublishTask
from erp.modules.store.models import Store
from erp.modules.template.models import SkuRule, StoreBinding


@pytest.fixture
def offline(db_session, monkeypatch):
    queue, sent = [], []
    db_session.add_all([Store(id=1, store_id='a'), Store(id=2, store_id='b')])
    db_session.commit()
    monkeypatch.setattr(service.jobs, 'submit', lambda *args: queue.append(args[-1]))
    monkeypatch.setattr(service, '_store_creds', lambda *_: ('test', 'test', 'test'))

    def submit(items, **kwargs):
        sent.extend(items)
        return {'task_id': 'mock'}

    monkeypatch.setattr(service.ozon_client, 'import_products', submit)
    return queue, sent


def draft(pk):
    return {'id': pk, 'title': 'Example', 'platform': '1688', 'price': 1200,
            'images': ['https://img.example/a.jpg'], 'descriptionCategoryId': 17028741, 'typeId': 92851}


def test_cross_product_offers_stable_through_submit(db_session, offline):
    queue, sent = offline
    expected = []
    for i, source in enumerate(['红12', '蓝12', 'A' * 50 + '12', 'B' * 50 + '12',
                                'A' * 50, 'B' * 50, '红12']):
        original = dict(draft(f'item{i}'), skus=[{'sku': source, 'price': 1200}])
        product = normalize.clean_marketplace_product(deepcopy(original))
        code = product['skus'][0]['offerId']
        assert code.isascii() and code.isprintable() and 0 < len(code) <= 50
        assert normalize.clean_marketplace_product(deepcopy(original))['skus'][0]['offerId'] == code
        normalize.normalize_publish_fields(product)
        product = catalog.create_product(db_session, product)
        for _ in range(2):
            assert listing_snapshot.freeze(db_session, product, 1)['variants'][0]['offerId'] == code
            assert service.build_items(product, store_id=1, session=db_session)[0]['offer_id'] == code
            task, _ = service.create_task(db_session, product['id'], 1)
            queue.pop()()
            db_session.expire_all()
            assert task.ozon_task_id == 'mock', task.error
        expected.append(code)
    assert len(set(expected)) == len(expected)
    assert [item['offer_id'] for item in sent] == [code for code in expected for _ in range(2)]


@pytest.mark.parametrize(('config', 'expected'), [
    (None, 'OZ1234'),
    ({'mode': 'system_default'}, 'OZ1234'),
    ({'mode': 'custom_prefix', 'prefix': 'B'}, 'B-OZ1234'),
    ({'mode': 'custom_prefix_source_sku', 'prefix': 'B'}, 'B-OZ1234'),
    ({'mode': 'custom_suffix', 'suffix': 'C'}, 'OZ1234-C'),
])
def test_single_without_source_uses_store_rule(db_session, offline, config, expected):
    queue, sent = offline
    if config:
        rule = SkuRule(name='test', config=config)
        db_session.add(rule)
        db_session.flush()
        db_session.add(StoreBinding(store_id=1, sku_id=rule.id))
    product = catalog.create_product(db_session, draft('id_1234'))
    assert service.build_items(product, session=db_session, store_id=1)[0]['offer_id'] == expected
    task, _ = service.create_task(db_session, product['id'], 1)
    assert task.listing_snapshot['singleOfferId'] == expected
    queue.pop()()
    assert [row['offer_id'] for row in sent] == [expected]
    for source in ('', '红12', 'a' * 60 + '12'):
        code = listing_snapshot.freeze(db_session, {'id': '8' * 48, 'sku': source}, 1)['singleOfferId']
        assert code.isascii() and code.isprintable() and 0 < len(code) <= 50


def test_same_store_conflict_before_queue_and_submit(db_session, offline):
    queue, sent = offline
    one, two = [catalog.create_product(db_session, dict(draft(pk), skus=[{'offerId': 'manual'}]))
                for pk in ('first', 'second')]
    task, _ = service.create_task(db_session, one['id'], 1)
    with pytest.raises(ValueError, match='同店货号冲突'):
        service.create_task(db_session, two['id'], 1)
    with pytest.raises(ValueError, match='同店货号冲突'):
        service.build_items(two, session=db_session, store_id=1)
    assert service.build_items(two, session=db_session, store_id=2)[0]['offer_id'] == 'manual'
    db_session.add(OnlineProduct(store_id=1, ozon_offer_id='manual', ozon_product_id='918'))
    db_session.commit()
    queue.pop()()
    db_session.expire_all()
    assert task.status == 'failed' and '同店货号冲突' in task.error and not sent
    with pytest.raises(ValueError, match='同店货号冲突'):
        service.retry_task(db_session, task.id)
    assert not queue


def test_legacy_task_ownership_and_same_product_replay(db_session, offline):
    db_session.add(PublishTask(id='old', product_id='owner', store_id=1, status='published',
                               ozon_product_ids=[123], progress={'diagnostics': {'summary': {'offerIds': ['OZ12']}}}))
    db_session.add(OnlineProduct(store_id=1, ozon_offer_id='OZ12', ozon_product_id='123'))
    db_session.commit()
    owner = {'id': 'owner', 'skus': [{'skuCode': 'OZ12'}]}
    assert service.build_items(owner, session=db_session, store_id=1)[0]['offer_id'] == 'OZ12'
    with pytest.raises(ValueError, match='同店货号冲突'):
        service.build_items(dict(owner, id='different'), session=db_session, store_id=1)
