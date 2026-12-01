"""定义账号表及 PostgreSQL 连接。

联调环境允许通过环境变量覆盖认证表的模式与表名：
  AUTH_SCHEMA（默认 service_auth）
  AUTH_TABLE （默认 account）

开发库没有 service_auth 模式时，可设为 zg / service_account 之类的独立表，
避免与业务表 zg.account 混用。
"""

import os

import sqlalchemy as sa
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.dialects.postgresql import ARRAY

AUTH_SCHEMA = os.environ.get("AUTH_SCHEMA", "service_auth")
AUTH_TABLE = os.environ.get("AUTH_TABLE", "account")
ROLES = ("student", "ta", "mgmt")
account_table = sa.Table(
    AUTH_TABLE,
    sa.MetaData(),
    sa.Column("account_id", sa.Uuid(), primary_key=True),
    sa.Column("username", sa.String(128)),
    sa.Column("name", sa.String(128)),
    sa.Column("password_hash", sa.Text()),
    sa.Column("roles", ARRAY(sa.Text())),
    sa.Column("session_id", sa.Uuid()),
    sa.CheckConstraint(
        "cardinality(roles) > 0 AND array_ndims(roles) = 1 "
        "AND array_lower(roles, 1) = 1 "
        "AND roles <@ ARRAY['student', 'ta', 'mgmt']::text[]",
        name="ck_service_account_roles",
    ),
    schema=AUTH_SCHEMA,
)


def database_engine(url: str) -> Engine:
    """创建延迟连接的 PostgreSQL 引擎。

    Args:
        url: PostgreSQL 连接地址，允许省略 psycopg 驱动名。
    """
    parsed = make_url(url)
    if parsed.drivername not in {"postgresql", "postgresql+psycopg"}:
        raise ValueError("数据库 URL 必须使用 PostgreSQL 和 psycopg。")
    return sa.create_engine(
        parsed.set(drivername="postgresql+psycopg"),
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
    )
