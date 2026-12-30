from copy import deepcopy
from itertools import permutations

import pytest

from erp.modules.catalog import normalize, service as catalog
from erp.modules.online_products.models import OnlineProduct
from erp.modules.publish import listing_snapshot, service
from erp.modules.publish.models import OfferReservation, OfferReservationClaim, PublishTask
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
    assert db_session.get(OfferReservation, (1, 'manual')).task_id == task.id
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
        [{'sourceSku': 'ABC123', 'sourceId': 'parent', 'combo': {'size': v}} for v in 'SML'],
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


@pytest.mark.parametrize('ref, pk, external, currency', [('demo', 1, 'demo', 'CNY'), (1, 1, 'demo', 'CNY'), (2, 2, '1', 'RUB')])
def test_canonical_store_through_submission(db_session, monkeypatch, ref, pk, external, currency):
    queue, sent = [], []
    monkeypatch.setattr(service.jobs, 'submit', lambda *args: queue.append(args[-1]))
    monkeypatch.setattr(service.store_service, 'decrypt_secret', lambda value: value)

    def submit(items, client_id, api_key):
        sent.append((client_id, api_key, items[0]['currency_code'], items[0]['offer_id']))
        return {'task_id': 'mock'}

    monkeypatch.setattr(service.ozon_client, 'import_products', submit)
    for i, name, cur in [(1, 'demo', 'CNY'), (2, '1', 'RUB')]:
        rule = SkuRule(name=name, config={'mode': 'custom_prefix', 'prefix': f'S{i}'})
        db_session.add_all([Store(id=i, store_id=name, alias=name, currency=cur,
                                  client_id=f'client{i}', api_key=f'fake{i}'), rule])
        db_session.flush()
        db_session.add(StoreBinding(store_id=i, sku_id=rule.id))
    catalog.create_product(db_session, draft('id_1234'))
    db_session.commit()
    with pytest.raises(ValueError, match='歧义'):
        service.create_task(db_session, 'id_1234', '1')
    task, record = service.create_task(db_session, 'id_1234', ref)
    assert task.store_id == record.store_id == task.listing_snapshot['storeId'] == pk
    assert task.listing_snapshot['externalStoreId'] == record.store_name == external
    queue.pop()()
    assert sent == [(f'client{pk}', f'fake{pk}', currency, f'S{pk}-OZ1234')]
    assert db_session.get(OfferReservation, (pk, f'S{pk}-OZ1234')).task_id == task.id
    assert db_session.get(OfferReservation, (3 - pk, f'S{pk}-OZ1234')) is None


def test_store_reassigned_after_queue(db_session, offline):
    product = catalog.create_product(db_session, draft('owner'))
    task, _ = service.create_task(db_session, product['id'], 1)
    db_session.get(Store, 1).store_id = 'other'
    db_session.commit()
    offline[0].pop()()
    db_session.refresh(task)
    assert '店铺标识已变更' in task.error and not offline[1]


@pytest.mark.parametrize('failure', ['credentials', 'assembly', 'adapter'])
def test_never_submitted_release_after_retries(db_session, offline, monkeypatch, failure):
    for pk in ('owner', 'next'):
        catalog.create_product(db_session, dict(draft(pk), skus=[{'offerId': '123'}]))
    task, _ = service.create_task(db_session, 'owner', 1)
    assert db_session.get(OfferReservation, (1, '123')).task_id == task.id

    def fail(*args, **kwargs):
        raise ValueError('pre-submit failure')

    if failure == 'credentials':
        monkeypatch.setattr(service, '_store_creds', lambda *_: ('', '', ''))
    else:
        monkeypatch.setattr(service, 'get_adapter' if failure == 'adapter' else '_prepare_product_for_publish', fail)
    for attempt in range(3):
        if attempt:
            service.retry_task(db_session, task.id)
            assert db_session.get(OfferReservation, (1, '123')).task_id == task.id
        with pytest.raises(ValueError, match='同店货号冲突'):
            service.create_task(db_session, 'next', 1)
        offline[0].pop()()
        db_session.refresh(task)
        assert task.status == 'failed' and task.progress['neverSubmitted'] is True
        assert db_session.get(OfferReservation, (1, '123')) is None
    assert not offline[1]
    replacement, _ = service.create_task(db_session, 'next', 1)
    assert replacement.status == 'pending'
    db_session.delete(task)
    db_session.commit()
    reservation = db_session.get(OfferReservation, (1, '123'))
    assert reservation is not None and reservation.task_id == replacement.id


def test_ambiguous_submission_reservation_survives_task_replacement_and_retry(db_session, offline, monkeypatch):
    for pk in ('owner', 'next'):
        catalog.create_product(db_session, dict(draft(pk), skus=[{'offerId': '123'}]))

    def timed_out(*args, **kwargs):
        raise TimeoutError('submission outcome unknown')

    monkeypatch.setattr(service.ozon_client, 'import_products', timed_out)
    original, _ = service.create_task(db_session, 'owner', 1)
    original_id = original.id
    offline[0].pop()()
    db_session.refresh(original)
    assert original.status == 'failed' and original.progress['neverSubmitted'] is False
    assert db_session.get(OfferReservation, (1, '123')).task_id == original_id

    db_session.delete(original)
    db_session.commit()
    replacement, _ = service.create_task(db_session, 'owner', 1)
    assert db_session.get(OfferReservation, (1, '123')).task_id == original_id

    monkeypatch.setattr(service, '_store_creds', lambda *_: ('', '', ''))
    offline[0].pop()()
    db_session.refresh(replacement)
    assert replacement.status == 'failed' and replacement.progress['neverSubmitted'] is True
    assert db_session.get(OfferReservation, (1, '123')).task_id == original_id

    service.retry_task(db_session, replacement.id)
    assert db_session.get(OfferReservation, (1, '123')).task_id == original_id
    offline[0].pop()()
    db_session.refresh(replacement)
    assert replacement.progress['neverSubmitted'] is True
    assert db_session.get(OfferReservation, (1, '123')).task_id == original_id
    with pytest.raises(ValueError, match='同店货号冲突'):
        service.create_task(db_session, 'next', 1)


def test_never_submitted_cleanup_preserves_another_queued_tasks_claim(db_session, offline, monkeypatch):
    for pk in ('shared', 'other'):
        catalog.create_product(db_session, dict(draft(pk), skus=[{'offerId': 'X'}]))

    def timeout(*args, **kwargs):
        raise TimeoutError('submission outcome unknown')

    monkeypatch.setattr(service.ozon_client, 'import_products', timeout)
    first, _ = service.create_task(db_session, 'shared', 1)
    second, _ = service.create_task(db_session, 'shared', 1)
    assert db_session.query(OfferReservationClaim).filter_by(store_id=1, offer_id='X').count() == 2

    offline[0][1]()
    db_session.refresh(second)
    assert second.progress['neverSubmitted'] is False
    db_session.delete(second)
    db_session.commit()

    monkeypatch.setattr(service, '_store_creds', lambda *_: ('', '', ''))
    offline[0][0]()
    db_session.refresh(first)
    assert first.progress['neverSubmitted'] is True
    reservation = db_session.get(OfferReservation, (1, 'X'))
    assert reservation is not None and reservation.task_id == first.id
    claim = db_session.get(OfferReservationClaim, (1, 'X', second.id))
    assert claim is not None
    with pytest.raises(ValueError, match='同店货号冲突'):
        service.create_task(db_session, 'other', 1)


@pytest.mark.parametrize('current', [[], ['s'], ['m', 's']])
@pytest.mark.parametrize('payload', [False, True])
def test_incomplete_legacy_merge_is_blocked(db_session, offline, current, payload):
    rows = [{'variantId': variant, 'offerId': 'new-' + variant} for variant in current]
    catalog.create_product(db_session, dict(draft('owner'), skus=rows))
    progress = {'diagnostics': {'summary': {'offerIds': ['OLD'], 'erpSkuCount': 2, 'itemCount': 1}}}
    if payload:
        progress['payload'] = {'items': [{'offer_id': 'OLD', 'sources': [{'offer_id': 'OLD'}, {'offer_id': 'SECOND'}]}]}
    task = PublishTask(id='old', product_id='owner', store_id=1, publish_mode='merge',
                       status='published_with_errors', progress=progress)
    db_session.add(task)
    db_session.commit()
    with pytest.raises(ValueError, match='人工核对'):
        service.retry_task(db_session, task.id)
    assert task.progress == progress and task.listing_snapshot is None and not offline[0]
    for code in (['OLD', 'SECOND'] if payload else ['OLD']):
        assert db_session.get(OfferReservation, (1, code)) is None
        catalog.create_product(db_session, dict(draft(code), skus=[{'offerId': code}]))
        with pytest.raises(ValueError, match='同店货号冲突'):
            service.create_task(db_session, code, 1)


def test_complete_historical_variant_mapping_reordered(db_session, offline):
    rows = [{'variantId': v, 'offerId': 'new-' + v} for v in 'ms']
    catalog.create_product(db_session, dict(draft('owner'), skus=rows))
    mapping = [{'variantId': v, 'offerId': 'old-' + v} for v in 'sm']
    task = PublishTask(id='old', product_id='owner', store_id=1, publish_mode='merge', status='failed',
                       progress={'diagnostics': {'summary': {'variantOffers': mapping, 'erpSkuCount': 2}}})
    db_session.add(task)
    db_session.commit()
    service.retry_task(db_session, task.id)
    assert [(row['variantId'], row['offerId']) for row in task.listing_snapshot['variants']] == [('s', 'old-s'), ('m', 'old-m')]
    assert all(db_session.get(OfferReservation, (1, row['offerId'])) for row in mapping)
    offline[0].pop()()
    assert {row['offer_id'] for row in offline[1][0]['sources']} == {'old-s', 'old-m'}


def test_shared_parent_snapshot_and_payload_permutation(db_session, offline):
    db_session.add(SkuRule(name='rule', is_default=True, config={'mode': 'custom_prefix', 'prefix': 'B'}))
    db_session.flush()
    expected = None
    for order in permutations('SM'):
        rows = [{'sourceSku': 'ABC123', 'sourceId': 'parent', 'combo': {'size': v}} for v in order]
        product = dict(draft('owner'), skus=rows)
        snapshot = listing_snapshot.freeze(db_session, product, 1)
        offers = [row['offerId'] for row in snapshot['variants']]
        assert [item['offer_id'] for item in service.build_items(product, session=db_session, store_id=1)] == offers
        actual = dict(zip(order, offers))
        assert len(set(offers)) == 2
        if expected is None:
            expected = actual
        assert actual == expected
    with pytest.raises(ValueError, match='变体标识重复'):
        listing_snapshot.freeze(db_session, dict(product, skus=[rows[0], deepcopy(rows[0])]), 1)
