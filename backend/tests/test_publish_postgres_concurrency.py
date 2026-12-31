"""PostgreSQL-only publish lock-order regressions using a disposable test schema."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from io import StringIO
from threading import Barrier, Event
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from erp.core.database import Base
from erp.modules.catalog.models import Product
from erp.modules.catalog import service as catalog_service
from erp.modules.publish import router as publish_router
from erp.modules.publish import service as publish_service
from erp.modules.publish import offer_guard
from erp.modules.publish.models import OfferReservation, OfferReservationClaim, PublishTask
from erp.modules.store.models import Store


def _reservation_claim_revision():
    path = Path(__file__).parents[1] / 'alembic/versions/0050_offer_reservation_claims.py'
    spec = spec_from_file_location('reservation_claim_revision_pg', path)
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    return revision


@pytest.fixture
def disposable_postgres_url():
    url = os.environ.get('ITEM198_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('ITEM198_TEST_POSTGRES_URL must point to a disposable PostgreSQL test database')
    if make_url(url).get_backend_name() != 'postgresql' or 'test' not in (make_url(url).database or '').lower():
        pytest.fail('ITEM198_TEST_POSTGRES_URL must name a PostgreSQL database containing test')

    return make_url(url)


@pytest.fixture
def isolated_postgres_sessions(disposable_postgres_url):
    engine = create_engine(disposable_postgres_url, pool_size=5, max_overflow=0)
    schema = f'item198_{uuid4().hex}'
    scoped_engine = engine.execution_options(schema_translate_map={None: schema})
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA {schema}'))
    try:
        Base.metadata.create_all(scoped_engine)
        yield sessionmaker(bind=scoped_engine, expire_on_commit=False)
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        engine.dispose()


def test_batch_a_b_and_single_b_use_store_then_product_lock_order(isolated_postgres_sessions, monkeypatch):
    session_factory = isolated_postgres_sessions
    with session_factory() as session:
        session.add(Store(id=1, store_id='store-a'))
        session.add_all([
            Product(id='product-a', title='A'),
            Product(id='product-b', title='B'),
        ])
        session.commit()

    monkeypatch.setattr(publish_service.jobs, 'submit', lambda *args: None)
    request = publish_router.PublishRequest(productIds=['product-a', 'product-b'], storeId=1)

    def create_batch():
        with session_factory() as session:
            result = publish_router.submit_publish(request, session)
            return result['count']

    def create_single_b():
        with session_factory() as session:
            task, _ = publish_service.create_task(session, 'product-b', 1)
            return task.id

    with ThreadPoolExecutor(max_workers=2) as pool:
        batch = pool.submit(create_batch)
        single = pool.submit(create_single_b)
        assert batch.result(timeout=15) == 2
        assert single.result(timeout=15)

    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(PublishTask)) == 3


def test_reverse_task_execution_keeps_ambiguous_offer_claim(isolated_postgres_sessions, monkeypatch):
    session_factory = isolated_postgres_sessions
    with session_factory() as session:
        session.add(Store(id=1, store_id='store-a'))
        catalog_service.create_product(session, {
            'id': 'shared', 'title': 'Shared', 'price': 1200, 'images': ['https://img.example/a.jpg'],
            'descriptionCategoryId': 17028741, 'typeId': 92851, 'skus': [{'offerId': 'X'}],
        })
        catalog_service.create_product(session, {
            'id': 'other', 'title': 'Other', 'price': 1200, 'images': ['https://img.example/a.jpg'],
            'descriptionCategoryId': 17028741, 'typeId': 92851, 'skus': [{'offerId': 'X'}],
        })
        session.commit()

    callbacks = []
    monkeypatch.setattr(publish_service.jobs, 'submit', lambda *args: callbacks.append(args[-1]))
    monkeypatch.setattr(publish_service, '_store_creds', lambda *_: ('test', 'test', 'test'))
    monkeypatch.setattr(publish_service, 'preprocess_images_for_publish', lambda *args, **kwargs: (True, []))

    @contextmanager
    def isolated_scope():
        session = session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(publish_service, 'session_scope', isolated_scope)
    first_id = second_id = None
    with session_factory() as session:
        first, _ = publish_service.create_task(session, 'shared', 1)
        second, _ = publish_service.create_task(session, 'shared', 1)
        first_id, second_id = first.id, second.id
        assert session.scalar(select(func.count()).select_from(OfferReservationClaim)) == 2

    def timeout(*args, **kwargs):
        raise TimeoutError('submission outcome unknown')

    monkeypatch.setattr(publish_service.ozon_client, 'import_products', timeout)
    callbacks[1]()
    with session_factory() as session:
        second = session.get(PublishTask, second_id)
        assert second.progress['neverSubmitted'] is False
        session.delete(second)
        session.commit()

    monkeypatch.setattr(publish_service, '_store_creds', lambda *_: ('', '', ''))
    callbacks[0]()
    with session_factory() as session:
        first = session.get(PublishTask, first_id)
        assert first.progress['neverSubmitted'] is True
        reservation = session.get(OfferReservation, (1, 'X'))
        assert reservation is not None and reservation.task_id == first_id
        assert session.get(OfferReservationClaim, (1, 'X', second_id)) is not None
        with pytest.raises(ValueError, match='同店货号冲突'):
            publish_service.create_task(session, 'other', 1)


def test_concurrent_retries_schedule_one_worker_and_keep_ambiguous_claim(isolated_postgres_sessions, monkeypatch):
    session_factory = isolated_postgres_sessions
    with session_factory() as session:
        session.add(Store(id=1, store_id='store-a'))
        for product_id in ('shared', 'other'):
            catalog_service.create_product(session, {
                'id': product_id, 'title': product_id, 'price': 1200,
                'images': ['https://img.example/a.jpg'],
                'descriptionCategoryId': 17028741, 'typeId': 92851,
                'skus': [{'offerId': 'X'}],
            })
        session.commit()

    callbacks = []
    credential_checks = []
    remote_calls = []
    monkeypatch.setattr(publish_service.jobs, 'submit', lambda *args: callbacks.append(args[-1]))
    monkeypatch.setattr(publish_service, 'preprocess_images_for_publish', lambda *args, **kwargs: (True, []))

    @contextmanager
    def isolated_scope():
        session = session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(publish_service, 'session_scope', isolated_scope)
    monkeypatch.setattr(publish_service, '_store_creds',
                        lambda *_: (credential_checks.append('worker') or ('', '', '')))
    with session_factory() as session:
        task, _ = publish_service.create_task(session, 'shared', 1)
        task_id = task.id
    callbacks[0]()

    barrier = Barrier(2)
    original_task_store = publish_service._task_store

    def synchronize_after_retry_read(session, task):
        barrier.wait(timeout=5)
        return original_task_store(session, task)

    monkeypatch.setattr(publish_service, '_task_store', synchronize_after_retry_read)

    def retry_once():
        with session_factory() as session:
            try:
                publish_service.retry_task(session, task_id)
                return 'queued'
            except ValueError:
                return 'rejected'

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(retry_once) for _ in range(2)]
        outcomes = [future.result(timeout=15) for future in futures]
    assert sorted(outcomes) == ['queued', 'rejected']
    assert len(callbacks) == 2

    monkeypatch.setattr(publish_service, '_task_store', original_task_store)
    monkeypatch.setattr(publish_service, '_store_creds', lambda *_: ('test', 'test', 'test'))

    def timeout(*args, **kwargs):
        remote_calls.append('attempt')
        raise TimeoutError('submission outcome unknown')

    monkeypatch.setattr(publish_service.ozon_client, 'import_products', timeout)
    callbacks[1]()
    assert remote_calls == ['attempt']
    with session_factory() as session:
        task = session.get(PublishTask, task_id)
        assert task.status == 'failed' and task.progress['neverSubmitted'] is False
        assert session.get(OfferReservationClaim, (1, 'X', task_id)) is not None
        with pytest.raises(ValueError, match='同店货号冲突'):
            publish_service.create_task(session, 'other', 1)


def test_offer_reservation_claim_migration_on_postgres(isolated_postgres_sessions):
    engine = isolated_postgres_sessions.kw['bind']
    schema = engine.get_execution_options()['schema_translate_map'][None]
    revision = _reservation_claim_revision()
    with isolated_postgres_sessions() as session:
        session.add(Store(id=1, store_id='store-a'))
        catalog_service.create_product(session, {'id': 'sibling', 'title': 'Sibling'})
        catalog_service.create_product(session, {
            'id': 'other', 'title': 'Other', 'skus': [{'offerId': 'X'}],
        })
        session.commit()
    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        connection.execute(text('DROP TABLE offer_reservation_claims'))
        connection.execute(OfferReservation.__table__.insert().values(
            store_id=1, offer_id='X', product_id='sibling', task_id='second'))
        connection.execute(PublishTask.__table__.insert(), [
            {'id': 'first', 'product_id': 'sibling', 'store_id': 1, 'status': 'pending',
             'progress': {'step': 'queued'},
             'listing_snapshot': {'variants': [{'offerId': 'X'}]}},
            {'id': 'second', 'product_id': 'sibling', 'store_id': 1, 'status': 'failed',
             'progress': {'neverSubmitted': False},
             'listing_snapshot': {'variants': [{'offerId': 'X'}]}},
        ])
        with Operations.context(MigrationContext.configure(connection)):
            revision.upgrade()
        assert set(connection.scalars(text('SELECT task_id FROM offer_reservation_claims'))) == {
            'first', 'second',
        }

    with pytest.raises(DBAPIError, match='additional owners'):
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            with Operations.context(MigrationContext.configure(connection)):
                revision.downgrade()

    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        assert connection.scalar(text('SELECT count(*) FROM offer_reservation_claims')) == 2
        connection.execute(text("DELETE FROM publish_tasks WHERE id = 'second'"))

    with isolated_postgres_sessions() as session:
        first = session.get(PublishTask, 'first')
        first.status = 'failed'
        first.progress = {'neverSubmitted': True}
        offer_guard.release_never_submitted(session, first)
        session.commit()
        assert session.get(OfferReservationClaim, (1, 'X', 'first')) is None
        assert session.get(OfferReservationClaim, (1, 'X', 'second')) is not None
        assert session.get(OfferReservation, (1, 'X')) is not None
        with pytest.raises(ValueError, match='同店货号冲突'):
            publish_service.create_task(session, 'other', 1)

    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        with Operations.context(MigrationContext.configure(connection)):
            revision.downgrade()
        assert connection.scalar(text('SELECT task_id FROM offer_reservations')) == 'second'

    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        with Operations.context(MigrationContext.configure(connection)):
            revision.upgrade()
        assert connection.scalar(text('SELECT task_id FROM offer_reservation_claims')) == 'second'


def test_migration_backfills_only_each_tasks_exact_offer(isolated_postgres_sessions, monkeypatch):
    engine = isolated_postgres_sessions.kw['bind']
    schema = engine.get_execution_options()['schema_translate_map'][None]
    revision = _reservation_claim_revision()
    monkeypatch.setattr(publish_service.jobs, 'submit', lambda *args: None)
    with isolated_postgres_sessions() as session:
        session.add(Store(id=1, store_id='store-a'))
        for product_id, offer in (('other-y', 'Y'), ('other-z', 'Z')):
            catalog_service.create_product(session, {
                'id': product_id, 'title': product_id, 'skus': [{'offerId': offer}],
            })
        session.commit()
    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        connection.execute(text('DROP TABLE offer_reservation_claims'))
        connection.execute(OfferReservation.__table__.insert(), [
            {'store_id': 1, 'offer_id': 'Y', 'product_id': 'sibling', 'task_id': 'first'},
            {'store_id': 1, 'offer_id': 'Z', 'product_id': 'sibling', 'task_id': 'second'},
        ])
        connection.execute(PublishTask.__table__.insert(), [
            {'id': 'first', 'product_id': 'sibling', 'store_id': 1, 'status': 'pending',
             'progress': {'step': 'queued'}, 'listing_snapshot': {'variants': [{'offerId': 'Y'}]}},
            {'id': 'second', 'product_id': 'sibling', 'store_id': 1, 'status': 'failed',
             'progress': {'neverSubmitted': False}, 'listing_snapshot': {'variants': [{'offerId': 'Z'}]}},
        ])
        with Operations.context(MigrationContext.configure(connection)):
            revision.upgrade()
        claims = set(connection.execute(text(
            'SELECT offer_id, task_id FROM offer_reservation_claims'
        )))
        assert claims == {('Y', 'first'), ('Z', 'second')}
        connection.execute(text("DELETE FROM publish_tasks WHERE id = 'second'"))

    with isolated_postgres_sessions() as session:
        first = session.get(PublishTask, 'first')
        first.status = 'failed'
        first.progress = {'neverSubmitted': True}
        offer_guard.release_never_submitted(session, first)
        session.commit()
        assert session.get(OfferReservation, (1, 'Y')) is None
        assert session.get(OfferReservation, (1, 'Z')) is not None
        assert session.get(OfferReservationClaim, (1, 'Z', 'second')) is not None
        queued_y, _ = publish_service.create_task(session, 'other-y', 1)
        assert queued_y.status == 'pending'
        with pytest.raises(ValueError, match='同店货号冲突'):
            publish_service.create_task(session, 'other-z', 1)


def test_migration_refuses_ambiguous_legacy_sibling_claim(isolated_postgres_sessions):
    engine = isolated_postgres_sessions.kw['bind']
    schema = engine.get_execution_options()['schema_translate_map'][None]
    revision = _reservation_claim_revision()
    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        connection.execute(text('DROP TABLE offer_reservation_claims'))
        connection.execute(OfferReservation.__table__.insert().values(
            store_id=1, offer_id='X', product_id='sibling', task_id='second'))
        connection.execute(PublishTask.__table__.insert(), [
            {'id': 'first', 'product_id': 'sibling', 'store_id': 1, 'status': 'pending',
             'progress': {'step': 'queued'}},
            {'id': 'second', 'product_id': 'sibling', 'store_id': 1, 'status': 'failed',
             'progress': {'neverSubmitted': False}},
        ])

    with pytest.raises(RuntimeError, match='ambiguous legacy offer owner'):
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()

    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        assert connection.scalar(text("SELECT to_regclass('offer_reservation_claims')")) is None
        assert connection.scalar(text('SELECT count(*) FROM offer_reservations')) == 1


def test_migration_refuses_incomplete_historical_offer_mapping(isolated_postgres_sessions):
    engine = isolated_postgres_sessions.kw['bind']
    schema = engine.get_execution_options()['schema_translate_map'][None]
    revision = _reservation_claim_revision()
    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        connection.execute(text('DROP TABLE offer_reservation_claims'))
        connection.execute(OfferReservation.__table__.insert().values(
            store_id=1, offer_id='X', product_id='shared', task_id='legacy'))
        connection.execute(PublishTask.__table__.insert(), [
            {'id': 'legacy', 'product_id': 'shared', 'store_id': 1, 'status': 'pending',
             'progress': {'diagnostics': {'summary': {'erpSkuCount': 2, 'offerIds': ['A']}}}},
            {'id': 'newer', 'product_id': 'shared', 'store_id': 1, 'status': 'failed',
             'progress': {'neverSubmitted': True}},
        ])

    with pytest.raises(RuntimeError, match='ambiguous legacy offer owner'):
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()

    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        assert connection.scalar(text("SELECT to_regclass('offer_reservation_claims')")) is None
        assert connection.scalar(text('SELECT count(*) FROM offer_reservations')) == 1


def test_migration_serializes_legacy_reservation_writer(isolated_postgres_sessions, monkeypatch):
    engine = isolated_postgres_sessions.kw['bind']
    schema = engine.get_execution_options()['schema_translate_map'][None]
    revision = _reservation_claim_revision()
    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        connection.execute(text('DROP TABLE offer_reservation_claims'))

    lock_acquired = Event()
    writer_blocked = Event()
    migration_committed = Event()
    original_lock = revision._lock_legacy_reservations

    def hold_migration_lock(bind):
        original_lock(bind)
        lock_acquired.set()
        assert writer_blocked.wait(timeout=5)

    monkeypatch.setattr(revision, '_lock_legacy_reservations', hold_migration_lock)

    def migrate():
        with engine.connect() as connection:
            transaction = connection.begin()
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
            transaction.commit()
        migration_committed.set()

    def write_legacy_reservation():
        assert lock_acquired.wait(timeout=5)
        with engine.connect() as connection:
            transaction = connection.begin()
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(text("SET LOCAL lock_timeout = '250ms'"))
            with pytest.raises(DBAPIError):
                connection.execute(OfferReservation.__table__.insert().values(
                    store_id=1, offer_id='X', product_id='shared', task_id='legacy-writer'))
            transaction.rollback()
        writer_blocked.set()
        assert migration_committed.wait(timeout=5)
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(OfferReservation.__table__.insert().values(
                store_id=1, offer_id='X', product_id='shared', task_id='legacy-writer'))

    with ThreadPoolExecutor(max_workers=2) as pool:
        migration = pool.submit(migrate)
        writer = pool.submit(write_legacy_reservation)
        migration.result(timeout=15)
        writer.result(timeout=15)

    with engine.connect() as connection:
        connection.execute(text(f'SET search_path TO "{schema}"'))
        assert connection.scalar(text(
            "SELECT count(*) FROM offer_reservation_claims"
            " WHERE store_id = 1 AND offer_id = 'X' AND task_id = 'legacy-writer'"
        )) == 1


def test_migration_upgrade_emits_offline_sql():
    revision = _reservation_claim_revision()
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name='postgresql', opts={'as_sql': True, 'output_buffer': output}
    )
    with Operations.context(context):
        revision.upgrade()

    sql = output.getvalue()
    assert 'CREATE TABLE offer_reservation_claims' in sql
    assert 'LOCK TABLE offer_reservations IN ACCESS EXCLUSIVE MODE' in sql
    assert 'ambiguous legacy offer mapping' in sql
    assert 'CREATE TRIGGER offer_reservation_owner_claim' in sql
    assert 'SELECT store_id, offer_id, task_id FROM offer_reservations' in sql


@pytest.fixture
def offline_upgrade(disposable_postgres_url):
    # Earlier migrations explicitly address geekozon, so isolate the entire database.
    name = f'item198_test_{uuid4().hex}'
    admin = create_engine(disposable_postgres_url, isolation_level='AUTOCOMMIT')
    url = disposable_postgres_url.set(database=name)
    engine = create_engine(url, isolation_level='AUTOCOMMIT')
    backend = Path(__file__).resolve().parents[1]
    env = dict(os.environ, GEEKOZON_DATABASE_URL=url.render_as_string(hide_password=False))
    cli = [sys.executable, '-m', 'alembic', '-c', 'alembic.ini', 'upgrade']
    previous = '0049_offer_reservations'
    with admin.connect() as control:
        control.exec_driver_sql(f'CREATE DATABASE {name}')
        try:
            with engine.connect() as conn:
                conn.exec_driver_sql('CREATE SCHEMA geekozon')
                conn.exec_driver_sql('SET search_path TO geekozon')
                subprocess.run([*cli, previous], cwd=backend, env=env, check=True)
                version = text('SELECT version_num FROM geekozon.alembic_version_geekozon')
                assert conn.scalar(version) == previous
                sql = subprocess.check_output(
                    [*cli, f'{previous}:0050_offer_reservation_claims', '--sql'],
                    cwd=backend, env=env, text=True,
                )
                # Preserve PostgreSQL format('%I', ...) and Alembic's own transaction.
                yield conn, sql, version
        finally:
            engine.dispose()
            control.exec_driver_sql(f'DROP DATABASE {name}')
    admin.dispose()


def test_offline_upgrade_seeds_existing_owners_and_exact_claims(offline_upgrade):
    conn, sql, version = offline_upgrade
    conn.exec_driver_sql("""
        INSERT INTO offer_reservations (store_id, offer_id, product_id, task_id) VALUES
            (1, 'X', 'shared', 'owner'), (1, 'Y', 'shared', 'deleted');
        INSERT INTO publish_tasks (id, product_id, store_id, listing_snapshot, progress, status) VALUES
            ('owner', 'shared', 1, '{"variants":[{"offerId":"X"}]}', '{}', 'pending'),
            ('snapshot', 'shared', 1, '{"variants":[{"skuCode":"X"}],"erpSkuCount":1}',
             '{"diagnostics":{"summary":{"offerIds":["Y"],"erpSkuCount":1}}}', 'pending'),
            ('multi', 'shared', 1, '{"variants":[{"offerId":"X"},{"skuCode":"Y"}],"erpSkuCount":2}',
             '{"diagnostics":{"summary":{"offerIds":["Y"],"erpSkuCount":2}}}', 'pending'),
            ('single', 'shared', 1, '{"variants":[],"singleOfferId":"Y"}',
             '{"diagnostics":{"summary":{"offerIds":["X"],"erpSkuCount":0}}}', 'pending'),
            ('summary', 'shared', 1, NULL,
             '{"diagnostics":{"summary":{"offerIds":["Y"],"erpSkuCount":1}}}', 'pending'),
            ('json-null', 'shared', 1, 'null',
             '{"diagnostics":{"summary":{"offerIds":["X"],"erpSkuCount":0}}}', 'pending'),
            ('excluded', 'shared', 1, NULL, '{"neverSubmitted":true}', 'failed')
    """)
    conn.exec_driver_sql(sql, execution_options={'no_parameters': True})
    assert conn.scalar(version) == '0050_offer_reservation_claims'
    claims = text('SELECT store_id, offer_id, task_id FROM offer_reservation_claims')
    expected = {
        (1, 'X', 'owner'), (1, 'X', 'snapshot'), (1, 'X', 'multi'), (1, 'X', 'json-null'),
        (1, 'Y', 'deleted'), (1, 'Y', 'summary'), (1, 'Y', 'single'), (1, 'Y', 'multi'),
    }
    assert set(conn.execute(claims)) == expected
    conn.exec_driver_sql("""
        INSERT INTO offer_reservations (store_id, offer_id, product_id, task_id)
        VALUES (2, 'X', 'shared', 'late');
        UPDATE offer_reservations SET task_id = 'replacement' WHERE store_id = 2
    """)
    assert set(conn.execute(claims)) == expected | {(2, 'X', 'late'), (2, 'X', 'replacement')}


def test_offline_upgrade_rolls_back_ambiguous_history(offline_upgrade):
    conn, sql, version = offline_upgrade
    conn.exec_driver_sql("""
        INSERT INTO offer_reservations (store_id, offer_id, product_id, task_id)
        VALUES (1, 'X', 'shared', 'owner');
        INSERT INTO publish_tasks (id, product_id, store_id, progress)
        VALUES ('legacy', 'shared', 1, '{"diagnostics":{"summary":{"offerIds":["X"],"erpSkuCount":2}}}')
    """)
    with pytest.raises(DBAPIError, match='ambiguous legacy offer mapping; task=legacy'):
        conn.exec_driver_sql(sql, execution_options={'no_parameters': True})
    conn.exec_driver_sql('ROLLBACK')
    assert conn.scalar(version) == '0049_offer_reservations'
    assert conn.scalar(text("SELECT to_regclass('offer_reservation_claims')")) is None
    assert conn.scalar(text('SELECT task_id FROM offer_reservations')) == 'owner'


def test_offline_upgrade_rejects_incomplete_snapshot_even_with_progress(offline_upgrade):
    conn, sql, version = offline_upgrade
    conn.exec_driver_sql("""
        INSERT INTO offer_reservations (store_id, offer_id, product_id, task_id)
        VALUES (1, 'private-offer', 'shared', 'owner');
        INSERT INTO publish_tasks (id, product_id, store_id, progress) VALUES
            ('valid', 'shared', 1, '{"diagnostics":{"summary":{"offerIds":["private-offer"]}}}'),
            ('variant-check', 'shared', 1, '{"diagnostics":{"summary":{"offerIds":["private-offer"]}}}')
    """)
    good = {'offerId': 'private-offer'}
    bad_items = [None, {}, 'invalid', {'offerId': ''}, {'skuCode': '  '}, {'offerId': 42},
                 {'offerId': 'Y\u2603'}, {'offerId': 'X' * 51}, {'skuCode': 'private-offer'},
                 {'offerId': 'A', 'skuCode': 'B'}]
    snapshots = [{'variants': [good, bad], 'erpSkuCount': 1} for bad in bad_items]
    snapshots.extend([
        {}, {'variants': []}, {'variants': 'bad'}, {'variants': [good, good]},
        {'variants': [good, {'offerId': False}], 'erpSkuCount': 2},
        {'variants': [good], 'erpSkuCount': 2},
        {'variants': [good], 'erpSkuCount': 'private-count'},
        {'variants': [good], 'erpSkuCount': 2147483647},
        {'variants': [good], 'erpSkuCount': 2147483648},
        {'variants': [good], 'erpSkuCount': 999999999999999999999999999999999999},
        {'variants': [good], 'erpSkuCount': '-1'},
        {'variants': [good], 'singleOfferId': 'private-offer', 'erpSkuCount': 1},
    ])
    # Each failed script rolls back to the same committed 0049 fixture.
    for snapshot in snapshots:
        conn.execute(text("""
            UPDATE publish_tasks SET listing_snapshot = CAST(:snapshot AS json)
            WHERE id = 'variant-check'
        """), {'snapshot': json.dumps(snapshot)})
        with pytest.raises(DBAPIError) as failure:
            conn.exec_driver_sql(sql, execution_options={'no_parameters': True})
        assert failure.value.orig.diag.message_primary == 'ambiguous legacy offer mapping; task=variant-check'
        assert 'private-' not in str(failure.value.orig)
        assert 'invalid input syntax for type integer' not in str(failure.value.orig)
        conn.exec_driver_sql('ROLLBACK')
        assert conn.scalar(version) == '0049_offer_reservations'
        assert conn.scalar(text("SELECT to_regclass('offer_reservation_claims')")) is None
        assert conn.scalar(text('SELECT task_id FROM offer_reservations')) == 'owner'
