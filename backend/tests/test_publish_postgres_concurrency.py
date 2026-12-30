"""PostgreSQL-only publish lock-order regressions using a disposable test schema."""
from __future__ import annotations

import os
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
from erp.modules.publish.models import OfferReservation, OfferReservationClaim, PublishTask
from erp.modules.store.models import Store


def _reservation_claim_revision():
    path = Path(__file__).parents[1] / 'alembic/versions/0050_offer_reservation_claims.py'
    spec = spec_from_file_location('reservation_claim_revision_pg', path)
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    return revision


@pytest.fixture
def isolated_postgres_sessions():
    url = os.environ.get('ITEM198_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('ITEM198_TEST_POSTGRES_URL must point to a disposable PostgreSQL test database')
    if make_url(url).get_backend_name() != 'postgresql' or 'test' not in (make_url(url).database or '').lower():
        pytest.fail('ITEM198_TEST_POSTGRES_URL must name a PostgreSQL database containing test')

    engine = create_engine(url, pool_size=5, max_overflow=0)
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


def test_offer_reservation_claim_migration_on_postgres(isolated_postgres_sessions):
    engine = isolated_postgres_sessions.kw['bind']
    schema = engine.get_execution_options()['schema_translate_map'][None]
    revision = _reservation_claim_revision()
    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        connection.execute(text('DROP TABLE offer_reservation_claims'))
        connection.execute(text(
            "INSERT INTO offer_reservations(store_id, offer_id, product_id, task_id) "
            "VALUES (1, 'X', 'product', 'first')"
        ))
        with Operations.context(MigrationContext.configure(connection)):
            revision.upgrade()
        assert connection.scalar(text('SELECT task_id FROM offer_reservation_claims')) == 'first'
        connection.execute(text(
            "INSERT INTO offer_reservation_claims(store_id, offer_id, task_id) "
            "VALUES (1, 'X', 'second')"
        ))

    with pytest.raises(DBAPIError, match='additional owners'):
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            with Operations.context(MigrationContext.configure(connection)):
                revision.downgrade()

    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        assert connection.scalar(text('SELECT count(*) FROM offer_reservation_claims')) == 2
        connection.execute(text("DELETE FROM offer_reservation_claims WHERE task_id = 'second'"))
        with Operations.context(MigrationContext.configure(connection)):
            revision.downgrade()
        assert connection.scalar(text('SELECT task_id FROM offer_reservations')) == 'first'

    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        with Operations.context(MigrationContext.configure(connection)):
            revision.upgrade()
        assert connection.scalar(text('SELECT task_id FROM offer_reservation_claims')) == 'first'
