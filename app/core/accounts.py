"""为业务账号表和独立认证表提供统一的账号与会话操作。

AUTH_MODE 为 account 时使用业务账号表，否则使用独立认证表。
此模块声明运行时需要的列并执行查询或更新，不负责建表；会话写入的
事务提交与回滚由调用方管理。
"""

import os
from functools import lru_cache

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import Engine, RowMapping

# 两种模式的主键类型不同，以下仅声明运行时依赖的表和身份列。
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


# 账号查询与会话更新。
def password_hash_of(connection, table: sa.Table, username: str) -> str | None:
    """按登录名读取账号的密码哈希。

    Args:
        connection: 调用方提供的数据库连接。
        table: 当前认证模式的账号表。
        username: 登录名。

    Returns:
        存储的哈希；没有匹配的登录名时返回 None。
    """
    return connection.scalar(sa.select(table.c.password_hash).where(table.c.username == username))


def claim_session(connection, table: sa.Table, username: str, expected_hash: str, session_id) -> RowMapping | None:
    """仅在密码哈希未变化时替换服务端会话。

    Args:
        connection: 调用方管理事务的数据库连接。
        table: 当前认证模式的账号表。
        username: 已通过密码校验的登录名。
        expected_hash: 密码校验时读取的哈希。
        session_id: 本次登录生成的会话标识。

    Returns:
        更新后的账号标识、姓名和角色；账号或哈希不再匹配时返回 None。
    """
    # 把哈希纳入更新条件，避免密码在校验后、写会话前变更仍能登录。
    return connection.execute(
        sa.update(table)
        .where(table.c.username == username, table.c.password_hash == expected_hash)
        .values(session_id=session_id)
        .returning(*[table.c[name] for name in IDENTITY_COLUMNS])
    ).mappings().one_or_none()


def identity_by_session(connection, table: sa.Table, account_id, session_id) -> RowMapping | None:
    """查询仍与指定会话绑定的账号身份。

    Args:
        connection: 调用方提供的数据库连接。
        table: 当前认证模式的账号表。
        account_id: 会话令牌中的账号标识。
        session_id: 会话令牌中的会话标识。

    Returns:
        匹配的账号标识、姓名和角色；没有匹配记录时返回 None。
    """
    return connection.execute(
        sa.select(*[table.c[name] for name in IDENTITY_COLUMNS]).where(
            table.c.account_id == account_id, table.c.session_id == session_id
        )
    ).mappings().one_or_none()


def clear_session(connection, table: sa.Table, account_id, session_id) -> None:
    """仅撤销与指定账号和会话标识同时匹配的会话。

    Args:
        connection: 调用方管理事务的数据库连接。
        table: 当前认证模式的账号表。
        account_id: 要退出的账号标识。
        session_id: 要撤销的会话标识。
    """
    # 按会话标识匹配，避免迟到的登出请求清除后来签发的会话。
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
    """从运行配置获取数据库引擎。

    Args:
        settings: 包含运行时连接地址的服务配置。

    Returns:
        缓存的 PostgreSQL 引擎；未配置连接时返回 None。
    """
    url = settings.database_url
    if url is None:
        return None
    return _cached_engine(url.get_secret_value())
