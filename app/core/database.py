"""定义独立认证表的 SQLAlchemy 元数据与 PostgreSQL 引擎。

独立认证表供联调和初始化脚本使用，可通过 AUTH_SCHEMA 和 AUTH_TABLE
覆盖表名及模式。业务账号表的适配由 accounts 模块处理。
"""

import os

import sqlalchemy as sa
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.dialects.postgresql import ARRAY

AUTH_SCHEMA = os.environ.get("AUTH_SCHEMA", "service_auth")
AUTH_TABLE = os.environ.get("AUTH_TABLE", "account")
ROLES = ("student", "ta", "mgmt")

# 独立认证表要求角色数组至少含一项，并限制元素的取值范围。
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

    Returns:
        PostgreSQL 引擎；创建引擎时不会打开实际数据库连接。

    Raises:
        ValueError: 连接地址指定了不受支持的数据库或驱动。
    """
    parsed = make_url(url)
    if parsed.drivername not in {"postgresql", "postgresql+psycopg"}:
        raise ValueError("数据库 URL 必须使用 PostgreSQL 和 psycopg。")
    return sa.create_engine(
        parsed.set(drivername="postgresql+psycopg"),
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
    )
