"""为培养业务账号与独立认证表提供统一的认证查询。

业务账号从复合字段读取当前有效任命；独立认证表使用扁平角色列。
此模块不创建或迁移数据库结构。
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
    """声明业务账号主键和会话列，复合字段由专用 SQL 读取。"""
    return sa.Table(
        "account",
        sa.MetaData(),
        sa.Column("account_id", sa.Text(), primary_key=True),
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


def _is_business_account(table: sa.Table) -> bool:
    """判断是否使用实际的培养业务账号表。"""
    return table.name == "account" and table.schema == BUSINESS_SCHEMA and AUTH_MODE == "account"


def _business_account_query(
    connection, table: sa.Table, selection: str, predicate: str
) -> sa.TextClause:
    """构造引用数据库账号复合字段的查询。"""
    preparer = connection.dialect.identifier_preparer
    qualified_table = f"{preparer.quote_schema(table.schema)}.{preparer.quote(table.name)}"
    return sa.text(f"""
        SELECT {selection}
        FROM {qualified_table}
        WHERE {predicate}
    """)


def _business_identity_select(connection, table: sa.Table, predicate: str) -> sa.TextClause:
    """读取账号展示名及当前任命种类，不使用生成的兼容角色列。"""
    preparer = connection.dialect.identifier_preparer
    qualified_table = f"{preparer.quote_schema(table.schema)}.{preparer.quote(table.name)}"
    personal_column = preparer.quote("personal")
    duties_column = preparer.quote("职务")
    return sa.text(f"""
        SELECT account_id,
               COALESCE(({personal_column}).name, '') AS name,
               COALESCE(ARRAY(
                   SELECT DISTINCT active_duty.kind::text
                   FROM unnest(({duties_column}).active) AS active_duty
               ), ARRAY[]::text[]) AS active_duty_kinds
        FROM {qualified_table}
        WHERE {predicate}
    """)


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
    if _is_business_account(table):
        query = _business_account_query(
            connection,
            table,
            '("login").password_hash',
            '("login").username = :username',
        )
        return connection.scalar(query, {"username": username})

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
    if _is_business_account(table):
        preparer = connection.dialect.identifier_preparer
        qualified_table = f"{preparer.quote_schema(table.schema)}.{preparer.quote(table.name)}"
        account_id = connection.execute(
            sa.text(f"""
                UPDATE {qualified_table}
                SET session_id = :session_id
                WHERE ("login").username = :username
                  AND ("login").password_hash = :expected_hash
                RETURNING account_id
            """),
            {
                "session_id": session_id,
                "username": username,
                "expected_hash": expected_hash,
            },
        ).scalar_one_or_none()
        if account_id is None:
            return None
        return identity_by_session(connection, table, account_id, session_id)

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
    if _is_business_account(table):
        query = _business_identity_select(
            connection,
            table,
            "account_id = :account_id AND session_id = :session_id",
        )
        return connection.execute(
            query,
            {"account_id": account_id, "session_id": session_id},
        ).mappings().one_or_none()

    return connection.execute(
        sa.select(*[table.c[name] for name in IDENTITY_COLUMNS]).where(
            table.c.account_id == account_id, table.c.session_id == session_id
        )
    ).mappings().one_or_none()


def restore_cleared_session(connection, table: sa.Table, account_id, session_id) -> bool:
    """恢复业务账号集合刷新时清空的同一会话。

    仅用于本次已通过签名和账户核对的业务账号会话。账号仍没有任何 active
    职务且会话位为空时，才把同一个 session_id 写回；若账号已被另一登录
    替换会话，或有有效职务的账号被撤销会话，均不恢复。

    Args:
        connection: 调用方用于恢复会话的数据库连接。
        table: 当前认证模式使用的账号表。
        account_id: 令牌中的账号标识。
        session_id: 令牌中已核对的会话标识。

    Returns:
        成功恢复同一会话时为 True，否则为 False。
    """
    if not _is_business_account(table):
        return False
    preparer = connection.dialect.identifier_preparer
    qualified_table = f"{preparer.quote_schema(table.schema)}.{preparer.quote(table.name)}"
    duties_column = preparer.quote("职务")
    restored = connection.execute(sa.text(f"""
        UPDATE {qualified_table}
        SET session_id = :session_id
        WHERE account_id = :account_id
          AND session_id IS NULL
          AND cardinality(({duties_column}).active) = 0
        RETURNING account_id
    """), {'account_id': account_id, 'session_id': session_id}).scalar_one_or_none()
    return restored is not None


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
