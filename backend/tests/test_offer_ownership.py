from copy import deepcopy
from itertools import permutations

import pytest

from erp.modules.catalog import normalize, service as catalog
from erp.modules.online_products.models import OnlineProduct
from erp.modules.publish import listing_snapshot, service
from erp.modules.publish.models import OfferReservation, PublishTask
from erp.shared.platform_sku import OfferRule, prepare_store_offers, valid_offer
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


@pytest.mark.parametrize('config', [None, {'mode': 'system_default'}, {'mode': 'custom_prefix', 'prefix': 'B'},
                                    {'mode': 'custom_suffix', 'suffix': 'C'},
                                    {'mode': 'custom_prefix_source_sku', 'prefix': 'B'}])
def test_offer_permutation_invariance(config):
    rule = OfferRule(**config) if config else None
    for rows in [
        [{'sourceSku': 'ABC123'}, {'sourceSku': 'XYZ456'}],
        [{'sourceSku': 'ABC123', 'variantId': v} for v in 'cab'],
        [{'sourceSku': '124', 'combo': {'size': size}} for size in 'SML'],
        [{'combo': {'size': size}} for size in 'SML'],
        [{'sku': '红12', 'id': n} for n in (4, 2, 7)],
    ]:
        expected = None
        for order in permutations(range(len(rows))):
            product = {'id': 'product', 'skus': [deepcopy(rows[i]) for i in order]}
            actual = {i: row['offerId'] for i, row in zip(order, prepare_store_offers(product, rule))}
            assert all(valid_offer(code) for code in actual.values())
            assert len(set(actual.values())) == len(rows)
            if expected is None:
                expected = actual
            assert actual == expected


def test_preview_matches_saved_and_sample_publish(api_client, db_session, offline):
    url = '/api/templates/listing/sku/preview'
    config = {'mode': 'custom_prefix', 'prefix': 'B'}
    db_session.add(SkuRule(name='B', config=config, is_default=True))
    rows = [{'sourceSku': 'ABC123', 'variantId': 'a'}, {'sourceSku': 'ABC123', 'variantId': 'b'},
            {'offerId': 'manual'}]
    product = catalog.create_product(db_session, dict(draft('saved'), skus=deepcopy(rows)))
    db_session.commit()
    before = deepcopy(product['skus'])
    saved = api_client.post(url, json={'config': config, 'productId': product['id']}).json()
    expected = [row['offerId'] for row in listing_snapshot.freeze(db_session, product, 1)['variants']]
    assert [row['offerId'] for row in saved['skus']] == expected
    assert expected[0].startswith('B-OZ123X') and expected[2] == 'manual'
    assert [row['offer_id'] for row in service.build_items(product, session=db_session, store_id=1)] == expected
    assert catalog.find_by_id(db_session, product['id'])['skus'] == before
    body = {'config': config, 'skus': rows}
    sample = api_client.post(url, json=body).json()
    token = sample['previewToken']
    assert token and api_client.post(url, json=dict(body, previewToken=token)).json() == sample
    assert sample['skus'] == listing_snapshot.freeze(db_session, {'id': token, 'skus': rows}, 1)['variants']
    assert api_client.post(url, json={'config': config, 'productId': 'missing'}).status_code == 404


@pytest.mark.parametrize('with_snapshot', [True, False])
def test_mirror_lag_retry_before_resubmit(db_session, offline, monkeypatch, with_snapshot):
    queue, sent = offline
    product = catalog.create_product(db_session, dict(draft('owner'), skus=[{'offerId': 'NEW'}]))
    other = catalog.create_product(db_session, dict(draft('other'), skus=[{'offerId': 'OLD'}]))
    old = listing_snapshot.freeze(db_session, dict(product, skus=[{'offerId': 'OLD'}]), 1) if with_snapshot else None
    task = PublishTask(id='previous', store_id=1, product_id=product['id'], status='published_with_errors',
                       ozon_task_id='remote', ozon_product_ids=['123'], listing_snapshot=old,
                       progress={'diagnostics': {'summary': {'offerIds': ['OLD']}}})
    db_session.add(task)
    db_session.commit()
    service.retry_task(db_session, task.id)
    assert task.listing_snapshot['variants'][0]['offerId'] == 'OLD'
    assert db_session.get(OfferReservation, (1, 'OLD')).product_id == product['id']
    assert db_session.get(OfferReservation, (1, 'NEW')) is None
    monkeypatch.setattr(service, '_store_creds', lambda *_: ('', '', ''))
    queue.pop()()
    db_session.expire_all()
    assert task.status == 'failed' and not sent
    with pytest.raises(ValueError, match='同店货号冲突'):
        service.create_task(db_session, other['id'], 1)
    assert not queue


@pytest.mark.parametrize('history', [[], ['A', 'B'], ['旧码']])
def test_retry_refuses_unreliable_history(db_session, offline, history):
    product = catalog.create_product(db_session, draft('owner'))
    progress = {'diagnostics': {'summary': {'offerIds': history}}}
    task = PublishTask(id='legacy', store_id=1, product_id=product['id'], status='failed',
                       progress=progress, ozon_task_id='remote')
    db_session.add(task)
    db_session.commit()
    with pytest.raises(ValueError, match='历史货号'):
        service.retry_task(db_session, task.id)
    assert task.progress == progress and task.ozon_task_id == 'remote' and not offline[0]


def test_ambiguous_submit_retained_even_without_task(db_session, offline, monkeypatch):
    queue, sent = offline
    for pk in ('one', 'two'):
        catalog.create_product(db_session, dict(draft(pk), skus=[{'offerId': '123'}]))
    task, _ = service.create_task(db_session, 'one', 1)

    def timeout(*args, **kwargs):
        raise TimeoutError('ambiguous')

    monkeypatch.setattr(service.ozon_client, 'import_products', timeout)
    queue.pop()()
    db_session.refresh(task)
    assert task.status == 'failed' and task.error == 'ambiguous'
    assert db_session.get(OfferReservation, (1, '123')).task_id == task.id
    db_session.delete(task)
    db_session.commit()
    with pytest.raises(ValueError, match='同店货号冲突'):
        service.create_task(db_session, 'two', 1)
    other = catalog.find_by_id(db_session, 'two')
    blocked = PublishTask(id='stale', product_id='two', store_id=1,
                          listing_snapshot=listing_snapshot.freeze(db_session, other, 1))
    db_session.add(blocked)
    db_session.commit()
    service._execute_task(blocked.id)
    db_session.refresh(blocked)
    assert '同店货号冲突' in blocked.error and not sent


def test_legacy_execute_takes_payload_before_draft(db_session, offline):
    product = catalog.create_product(db_session, dict(draft('owner'), sku='NEW'))
    task = PublishTask(id='legacy', store_id=1, product_id=product['id'], status='pending',
                       progress={'step': 'retry_queued', 'payload': {'items': [{'offer_id': 'OLD'}]}})
    db_session.add(task)
    db_session.commit()
    service._execute_task(task.id)
    db_session.refresh(task)
    assert task.listing_snapshot['singleOfferId'] == 'OLD'
    assert [item['offer_id'] for item in offline[1]] == ['OLD']
    assert db_session.get(OfferReservation, (1, 'OLD')).product_id == product['id']
