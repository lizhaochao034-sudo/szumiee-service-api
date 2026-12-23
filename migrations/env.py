"""配置并执行服务的 Alembic 迁移。

在线模式连接 PostgreSQL 应用迁移；离线模式只生成 SQL，不连接数据库，
但仍会读取迁移连接配置。两种模式使用相同的迁移版本表模式。
"""

import os

from alembic import context

from app.core.config import MigrationSettings
from app.core.database import AUTH_SCHEMA, database_engine

url = MigrationSettings().migration_database_url
if url is None:
    raise SystemExit("请设置 MIGRATION_DATABASE_URL。")

# 版本表默认放在认证模式下；业务库没有该模式时可通过 ALEMBIC_VERSION_SCHEMA 指定已有模式。
version_schema = os.environ.get("ALEMBIC_VERSION_SCHEMA", AUTH_SCHEMA)
engine = database_engine(url.get_secret_value())

if context.is_offline_mode():
    context.configure(dialect_name="postgresql", version_table_schema=version_schema)
    with context.begin_transaction():
        context.run_migrations()
else:
    with engine.connect() as connection:
        context.configure(connection=connection, version_table_schema=version_schema)
        with context.begin_transaction():
            context.run_migrations()
