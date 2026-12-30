"""PostgreSQL-only publish lock-order regressions using a disposable test schema."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from erp.core.database import Base
from erp.modules.catalog.models import Product
from erp.modules.publish import router as publish_router
from erp.modules.publish import service as publish_service
from erp.modules.publish.models import PublishTask
from erp.modules.store.models import Store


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
