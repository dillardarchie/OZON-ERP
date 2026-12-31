"""Alembic 迁移环境。

复用 erp.core.database 的引擎（自带 search_path=geekozon），
保证迁移表与业务表都落在 geekozon schema。
"""
from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from alembic import context  # noqa: E402

from erp.core.config import SCHEMA_NAME, database_url  # noqa: E402
from erp.core.database import Base, engine  # noqa: E402
from erp.modules.media import models as media_models  # noqa: F401,E402
from erp.modules.patrol import models as patrol_models  # noqa: F401,E402
from erp.modules.selection import models as selection_models  # noqa: F401,E402
from erp.modules.template import models as template_models  # noqa: F401,E402
from erp.modules.content_optimizer import models as content_optimizer_models  # noqa: F401,E402
from erp.modules.rich_content import models as rich_content_models  # noqa: F401,E402

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema=SCHEMA_NAME,
        version_table="alembic_version_geekozon",
    )
    with context.begin_transaction():
        context.run_migrations()


def _ensure_version_table_capacity(connection) -> None:
    """Alembic 默认 version_num 为 VARCHAR(32)，而 0041 迁移 revision 名长度为 33。

    在 PostgreSQL 上迁移前把版本表扩到 VARCHAR(64)（不存在时按 64 预建），
    避免更新 alembic_version_geekozon 时触发 StringDataRightTruncation。
    """
    if connection.dialect.name != "postgresql":
        return
    from sqlalchemy import text

    qualified = f'"{SCHEMA_NAME}"."alembic_version_geekozon"'
    exists = connection.execute(
        text("SELECT to_regclass(:name)"), {"name": f"{SCHEMA_NAME}.alembic_version_geekozon"}
    ).scalar()
    if exists:
        connection.execute(
            text(f"ALTER TABLE {qualified} ALTER COLUMN version_num TYPE VARCHAR(64)")
        )
    else:
        connection.execute(
            text(
                f"CREATE TABLE {qualified} ("
                "version_num VARCHAR(64) NOT NULL, "
                "CONSTRAINT alembic_version_geekozon_pkc PRIMARY KEY (version_num))"
            )
        )


def run_migrations_online() -> None:
    connectable = engine()
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            # 独立版本表并钉在 geekozon schema：public.alembic_version 属于
            # seller-platform 的迁移链，绝不能读也不能写
            version_table_schema=SCHEMA_NAME,
            version_table="alembic_version_geekozon",
        )
        with context.begin_transaction():
            _ensure_version_table_capacity(connection)
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
