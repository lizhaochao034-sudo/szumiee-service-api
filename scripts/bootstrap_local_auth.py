"""在联调库的已有模式中准备认证表和测试账号。

通过 MIGRATION_DATABASE_URL 提供连接配置，可用 AUTH_SCHEMA 和 AUTH_TABLE
指定目标模式和表。脚本不创建数据库或模式，不写 Alembic 版本表，也不配置授权。
"""

import os
import sys
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import MigrationSettings
from app.core.database import ROLES, account_table, database_engine
from app.core.security import password_hasher


def main() -> None:
    """按登录名写入测试账号，更新时保留账号 ID 并清空会话。

    账号信息来自 TEST_USERNAME、TEST_NAME、TEST_PASSWORD 和 TEST_ROLE。

    Raises:
        SystemExit: 测试账号配置缺失或无效、缺少迁移连接，或建表、写入失败。
    """
    username = os.environ.get("TEST_USERNAME", "").strip()
    name = os.environ.get("TEST_NAME", "").strip()
    password = os.environ.get("TEST_PASSWORD", "")
    role = os.environ.get("TEST_ROLE", "student").strip()

    if not username or not name:
        sys.exit("请设置 TEST_USERNAME 与 TEST_NAME。")
    if not 1 <= len(password) <= 1024:
        sys.exit("请通过 TEST_PASSWORD 提供 1–1024 字符的测试密码。")
    if role not in ROLES:
        sys.exit(f"TEST_ROLE 必须是 {ROLES} 之一。")

    url = MigrationSettings().migration_database_url
    if url is None:
        sys.exit("请设置 MIGRATION_DATABASE_URL。")

    engine = database_engine(url.get_secret_value())
    try:
        # 只补缺失的表，不用此脚本修改已有认证表的定义。
        account_table.create(bind=engine, checkfirst=True)

        with engine.begin() as connection:
            existing = connection.scalar(
                sa.select(account_table.c.account_id).where(account_table.c.username == username)
            )
            values = {
                "name": name,
                "password_hash": password_hasher.hash(password),
                "roles": [role],
                "session_id": None,
            }

            if existing is None:
                connection.execute(
                    sa.insert(account_table).values(
                        account_id=uuid4(), username=username, **values
                    )
                )
                action = "创建"
            else:
                connection.execute(
                    sa.update(account_table)
                    .where(account_table.c.account_id == existing)
                    .values(**values)
                )
                action = "更新"
    except SQLAlchemyError as error:
        sys.exit(f"初始化失败：{type(error).__name__}")

    print(f"{action}测试账号 {username}（角色 {role}），表 {account_table.schema}.{account_table.name}。")


if __name__ == "__main__":
    main()
