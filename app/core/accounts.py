"""账号来源适配层。

两种模式，由环境变量 AUTH_MODE 选择：

  account（默认）—— 直接读写业务账号表 zg.account，登录名与密码即业务账号；
  table          —— 读独立的认证表（AUTH_SCHEMA / AUTH_TABLE），用于没有业务账号表的库。

zg.account 本来没有 session_id 列，联调时通过迁移补一个可空列；
若该列不存在，登录会返回 503 而不是静默失败。
"""

import os
from functools import lru_cache

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import Engine, RowMapping

AUTH_MODE = os.environ.get("AUTH_MODE", "account")
AUTH_SCHEMA = os.environ.get("AUTH_SCHEMA", "service_auth")
AUTH_TABLE = os.environ.get("AUTH_TABLE", "account")
BUSINESS_SCHEMA = os.environ.get("BUSINESS_SCHEMA", "zg")

IDENTITY_COLUMNS = ("account_id", "name", "roles")


def _business_table() -> sa.Table:
    """业务账号表：主键为文本，含登录名、密码哈希、角色与当前会话。"""
    return sa.Table(
        "account",
        sa.MetaData(),
        sa.Column("account_id", sa.Text(), primary_key=True),
        sa.Column("username", sa.Text()),
        sa.Column("name", sa.Text()),
        sa.Column("password_hash", sa.Text()),
        sa.Column("roles", ARRAY(sa.Text())),
        sa.Column("session_id", sa.Uuid()),
        schema=BUSINESS_SCHEMA,
    )


def _auth_table() -> sa.Table:
    """独立认证表：主键为 UUID。"""
    return sa.Table(
        AUTH_TABLE,
        sa.MetaData(),
        sa.Column("account_id", sa.Uuid(), primary_key=True),
        sa.Column("username", sa.String(128)),
        sa.Column("name", sa.String(128)),
        sa.Column("password_hash", sa.Text()),
        sa.Column("roles", ARRAY(sa.Text())),
        sa.Column("session_id", sa.Uuid()),
        schema=AUTH_SCHEMA,
    )


def table() -> sa.Table:
    """返回当前模式使用的账号表。"""
    return _business_table() if AUTH_MODE == "account" else _auth_table()


def password_hash_of(connection, table: sa.Table, username: str) -> str | None:
    """按登录名取密码哈希；不存在返回 None。"""
    return connection.scalar(sa.select(table.c.password_hash).where(table.c.username == username))


def claim_session(connection, table: sa.Table, username: str, expected_hash: str, session_id) -> RowMapping | None:
    """原子地写入新会话并要求命中原哈希，返回账号身份。"""
    return connection.execute(
        sa.update(table)
        .where(table.c.username == username, table.c.password_hash == expected_hash)
        .values(session_id=session_id)
        .returning(*[table.c[name] for name in IDENTITY_COLUMNS])
    ).mappings().one_or_none()


def identity_by_session(connection, table: sa.Table, account_id, session_id) -> RowMapping | None:
    """校验账号与会话绑定关系，返回账号身份。"""
    return connection.execute(
        sa.select(*[table.c[name] for name in IDENTITY_COLUMNS]).where(
            table.c.account_id == account_id, table.c.session_id == session_id
        )
    ).mappings().one_or_none()


def clear_session(connection, table: sa.Table, account_id, session_id) -> None:
    """撤销匹配的会话。"""
    connection.execute(
        sa.update(table)
        .where(table.c.account_id == account_id, table.c.session_id == session_id)
        .values(session_id=None)
    )


@lru_cache(maxsize=4)
def _cached_engine(url: str) -> Engine:
    """按连接串缓存引擎，避免每个请求新建连接池把隧道连接耗光。"""
    from .database import database_engine

    return database_engine(url)


def engine_for(settings) -> Engine | None:
    """由运行配置取得（复用的）数据库引擎；未配置返回 None。"""
    url = settings.database_url
    if url is None:
        return None
    return _cached_engine(url.get_secret_value())
