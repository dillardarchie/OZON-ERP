from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from erp.modules.media import images
from erp.modules.publish import service as publish
from erp.modules.store.models import Store
from erp.modules.template.models import StoreBinding, VideoTemplate
from erp.shared.platform_sku import OfferRule, ensure_platform_sku_codes

ROOT = '/api/templates/listing'
IMAGE = '/api/media/watermark/templates'
RULE = {'mode': 'custom_prefix_source_sku', 'prefix': 'ABC'}
VIDEO = {'preset': '1:1', 'durationSec': 7, 'maxImages': 3}


@pytest.fixture
def client(api_client, db_session):
    db_session.add_all([Store(id=i, store_id=str(i + 10), alias=f'S{i}', api_key='test-key') for i in (1, 2)])
    db_session.commit()
    return api_client


@pytest.mark.parametrize(('config', 'expected'), [
    ({'mode': 'system_default'}, 'OZ13'),
    ({'mode': 'custom_prefix', 'prefix': 'X'}, 'X-OZ13'),
    ({'mode': 'custom_suffix', 'suffix': 'Y', 'separator': '.'}, 'OZ13.Y'),
    (RULE, 'ABC-R13'),
])
def test_modes(config, expected):
    product = {'variants': [{'sku': '红 R13'}, {'offer_id': 'manual', 'barcode': 'b'}]}
    rows = ensure_platform_sku_codes(product, rule=OfferRule(**config))
    assert [row['offerId'] for row in rows] == [expected, 'manual']
    assert rows[0]['sourceSku'] == rows[0]['sku'] == '红 R13'
    assert rows[1]['barcode'] == 'b'


def test_preview_boundary_reservations_and_duplicate_manual(client):
    url = ROOT + '/sku/preview'
    exact = 'ABC-' + 'a' * 46
    rows = [{'sku': 'a' * n} for n in (46, 47, 48)] + [{'sourceSku': '中文'}, {}, {'offerId': exact}]
    result = client.post(url, json={'config': RULE, 'skus': rows}).json()['skus']
    codes = [row['skuCode'] for row in result]
    assert codes[-1] == exact and len(codes[-1]) == 50
    assert codes[0] == exact[:-2] + '-2'
    assert len(set(codes)) == len(rows)
    assert all(c.isascii() and 0 < len(c) <= 50 for c in codes)
    assert codes[3].startswith('ABC-OZ') and codes[4].startswith('ABC-OZ')
    for bad in [[{'skuCode': 'x'}] * 2, [{'offerId': 'x' * 51}]]:
        assert client.post(url, json={'config': RULE, 'skus': bad}).status_code == 422


@pytest.mark.parametrize(('kind', 'config'), [('sku', RULE), ('video', VIDEO)])
def test_bind_inherit_replace_unbind_and_crud(client, kind, config):
    path = ROOT + '/library/' + kind
    url = ROOT + '/stores/1/' + kind
    assert client.get(url).json()['source'] == 'system'
    data = {'name': 'one', 'config': config, 'isDefault': True}
    assert client.post(path, json=data).status_code == 200
    assert client.post(path, json=data).status_code == 409
    assert client.post(path, json=dict(data, name='two')).status_code == 200
    assert [x['isDefault'] for x in client.get(path).json()['list']] == [False, True]
    assert client.get(url).json()['name'] == 'two'
    assert client.put(url, json={'templateId': 1}).status_code == 200
    assert client.put(url, json={'templateId': 1}).status_code == 200
    assert client.get(url).json()['source'] == 'store'
    assert client.get(url).json()['name'] == 'one'
    assert client.get(ROOT + '/stores/2/' + kind).json()['source'] == 'default'
    assert client.delete(path + '/1').status_code == 409
    assert client.put(path + '/1', json=dict(data, enabled=False, isDefault=False)).status_code == 409
    assert client.put(url, json={'templateId': 2}).status_code == 409
    assert client.put(url, json={'templateId': 2, 'replace': True, 'expectedId': 3}).status_code == 409
    assert client.put(url, json={'templateId': 2, 'replace': True, 'expectedId': 1}).status_code == 200
    assert client.delete(url + '?expectedId=1').status_code == 409
    assert client.delete(url).status_code == 200
    assert client.get(url).json()['source'] == 'default'
    assert client.delete(path + '/2').status_code == 200
    assert client.get(url).json()['source'] == 'system'
    assert client.put(url, json={'templateId': 99}).status_code == 404
    assert 'test-key' not in client.get(ROOT + '/stores').text


def test_collection_bound_rule_preserves_manual(client):
    client.post(ROOT + '/library/sku', json={'name': 'source', 'config': RULE})
    assert client.put(ROOT + '/stores/1/sku', json={'templateId': 1}).is_success
    product = {'platform': '1688', 'title': 'test', 'storeId': 1,
               'skus': [{'sku': 'A1'}, {'sku': 'A2', 'skuCode': 'manual'}]}
    data = client.post('/api/products/collect', json=product).json()
    assert [x['offerId'] for x in data['skus']] == ['ABC-A1', 'manual']
    assert client.delete(ROOT + '/stores/1/sku').is_success
    saved = client.put('/api/products/' + data['id'], json={'title': 'updated'}).json()
    assert [x['skuCode'] for x in saved['skus']] == ['ABC-A1', 'manual']


def test_image_slot_and_legacy_global(client, db_session, monkeypatch):
    url = ROOT + '/stores/1/image'
    wm = {'enableWatermark': True, 'textWatermark': 'test'}
    client.post(IMAGE, json={'name': 'global', 'config': wm, 'isDefault': True})
    client.post(IMAGE, json={'name': 'zoom', 'config': {'enableZoom': True}})
    assert client.get(url).json()['name'] == 'global'
    assert client.put(url, json={'templateId': 2}).is_success
    assert client.delete(IMAGE + '/2').status_code == 409
    assert client.put(IMAGE + '/2', json={'config': {'enabled': False}}).status_code == 409
    with pytest.raises(ValueError, match='公网'):
        publish._resolve_image_template(db_session, 1)
    monkeypatch.setattr(images, 'has_public_hosting', lambda: True)
    assert publish._resolve_image_template(db_session, 1)[1] == 'zoom'
    assert publish._resolve_image_template(db_session, 2)[1] == 'global'
    assert client.delete(url).is_success
    assert client.get(url).json()['name'] == 'global'
    for invalid in ({'enableWatermark': True}, {'enableZoom': True, 'zoomScale': -1},
                    {'enableWatermark': True, 'watermarkType': 'image', 'imageWatermarkUrl': 'file:///bad'}):
        assert client.put(IMAGE + '/2', json={'config': invalid}).is_success
        assert client.put(url, json={'templateId': 2}).status_code == 422


def test_config_rejection_and_corrupt_binding(client, db_session):
    for kind, config in [('sku', dict(RULE, prefix='中文')), ('sku', {'mode': 'custom_suffix'}),
                         ('sku', dict(RULE, maxLength=51)), ('video', dict(VIDEO, preset='4:3')),
                         ('video', dict(VIDEO, maxImages=9)), ('video', dict(VIDEO, durationSec=4))]:
        assert client.post(ROOT + '/library/' + kind, json={'name': 'bad', 'config': config}).status_code == 422
    db_session.add(VideoTemplate(id=1, config={}, name='broken'))
    db_session.add(StoreBinding(store_id=1, sku_id=99, video_id=1, image_id=99))
    db_session.commit()
    for kind in ('sku', 'image', 'video'):
        url = ROOT + '/stores/1/' + kind
        assert client.get(url).status_code == 409
        assert client.delete(url).is_success
        assert client.get(url).json()['source'] == 'system'


def test_two_target_stores_build_separate_offers(client, db_session):
    draft = {'title': 'example', 'skus': [{'sku': 'R12'}, {'skuCode': 'fixed'}]}
    for store_id, prefix in [(1, 'A'), (2, 'B')]:
        created = client.post(ROOT + '/library/sku', json={'name': prefix, 'config': dict(RULE, prefix=prefix)})
        assert client.put(f'{ROOT}/stores/{store_id}/sku', json={'templateId': created.json()['id']}).is_success
        items = publish.build_items(draft, store_id=store_id, publish_mode='split', session=db_session)
        assert [item['offer_id'] for item in items] == [prefix + '-R12', 'fixed']
        assert draft['skus'] == [{'sku': 'R12'}, {'skuCode': 'fixed'}]


def test_upgrade_downgrade():
    path = Path(__file__).parents[1] / 'alembic/versions/0047_store_templates.py'
    spec = spec_from_file_location('migration', path)
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    with create_engine('sqlite://').begin() as conn, Operations.context(MigrationContext.configure(conn)):
        sql = conn.exec_driver_sql
        sql('PRAGMA foreign_keys=ON')
        for table in ('stores', 'watermark_templates'):
            sql(f'CREATE TABLE {table}(id INTEGER PRIMARY KEY, name TEXT)')
            sql(f"INSERT INTO {table} VALUES (1,'old')")
        revision.upgrade()
        sql('INSERT INTO template_bindings(store_id, image_id) VALUES (1, 1)')
        with pytest.raises(IntegrityError):
            sql('DELETE FROM watermark_templates WHERE id=1')
        revision.downgrade()
        assert set(inspect(conn).get_table_names()) == {'stores', 'watermark_templates'}
        assert sql('SELECT name FROM watermark_templates').scalar() == 'old'
        revision.upgrade()
        assert not sql('SELECT * FROM template_bindings').all()
