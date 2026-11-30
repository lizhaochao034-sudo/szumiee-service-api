"""在联调库里创建认证表并写入一个测试账号。

与 alembic 迁移的区别：不要求数据库级建库/建模式权限，也不写迁移版本表；
表名与模式由 AUTH_SCHEMA / AUTH_TABLE 决定，可复用已有 schema（例如 zg）。

用法（连接串通过环境变量提供，不写在命令行）：

    set MIGRATION_DATABASE_URL=postgresql://.../zhuogong_dev
    set AUTH_SCHEMA=zg
    set AUTH_TABLE=service_account
    set TEST_USERNAME=demo-student
    set TEST_NAME=联调学员
    set TEST_PASSWORD=...
    python -m scripts.bootstrap_local_auth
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
    """建表并写入测试账号；重复执行保留账号 ID 并清空会话。"""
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
