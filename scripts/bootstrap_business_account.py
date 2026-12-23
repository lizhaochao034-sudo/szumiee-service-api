"""初始化一个可用业务账号表登录并已选课的联调学员。

使用 MIGRATION_DATABASE_URL 连接业务库，在 BUSINESS_SCHEMA 指定的模式
（默认 zg）补齐会话列；账号、培养路线、课程和选课表须预先存在。
测试密码由 TEST_PASSWORD 提供，只将密码哈希写入账号表。
"""

import os
import sys
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import MigrationSettings
from app.core.database import database_engine
from app.core.security import password_hasher

SCHEMA = os.environ.get("BUSINESS_SCHEMA", "zg")

ACCOUNT_COLUMNS = (
    "account_id", "username", "name", "password_hash", "roles", "route_id",
    "school", "major", "grade", "department", "training_status", "engineer_level",
    "theme", "layout", "notify_master", "notify_forum", "notify_learning", "notify_agent",
)


def main() -> None:
    """按登录名写入测试学员，并为其补齐指定课程的选课关系。

    可用 TEST_USERNAME、TEST_NAME 和 TEST_COURSE_NAME 覆盖默认值。
    更新已有账号时保留 ID，但清空当前会话。

    Raises:
        SystemExit: 密码或迁移连接缺失、密码长度不合法、课程不存在，
            或事务执行失败。
    """
    username = os.environ.get("TEST_USERNAME", "demo-student").strip()
    name = os.environ.get("TEST_NAME", "联调学员").strip()
    password = os.environ.get("TEST_PASSWORD", "")
    course_name = os.environ.get("TEST_COURSE_NAME", "C 语言").strip()

    if not 1 <= len(password) <= 1024:
        sys.exit("请通过 TEST_PASSWORD 提供测试密码。")
    url = MigrationSettings().migration_database_url
    if url is None:
        sys.exit("请设置 MIGRATION_DATABASE_URL。")

    engine = database_engine(url.get_secret_value())
    try:
        # 将补列、账号更新和选课放在同一事务，避免留下只完成一半的初始化。
        with engine.begin() as connection:
            connection.execute(sa.text(
                f"ALTER TABLE {SCHEMA}.account ADD COLUMN IF NOT EXISTS session_id uuid"
            ))

            route_id = connection.scalar(sa.text(
                f"SELECT route_id FROM {SCHEMA}.route ORDER BY route_id LIMIT 1"
            ))
            course_id = connection.scalar(
                sa.text(f"SELECT course_id FROM {SCHEMA}.course WHERE name = :n"), {"n": course_name}
            )
            if course_id is None:
                sys.exit(f"找不到课程：{course_name}")

            existing = connection.scalar(
                sa.text(f"SELECT account_id FROM {SCHEMA}.account WHERE username = :u"), {"u": username}
            )
            values = {
                "name": name,
                "password_hash": password_hasher.hash(password),
                "roles": ["student"],
                "route_id": route_id,
                "school": "深圳大学",
                "major": "生物医学工程",
                "grade": "2024",
                "department": "医工融合卓越工程师协会",
                "training_status": "训练中",
                "engineer_level": "初阶",
                "theme": "light",
                "layout": "standard",
                "notify_master": True,
                "notify_forum": True,
                "notify_learning": True,
                "notify_agent": True,
                "session_id": None,
            }

            if existing is None:
                account_id = str(uuid4())
                payload = {"account_id": account_id, "username": username, **values}
                cols = ", ".join(payload)
                params = ", ".join(f":{k}" for k in payload)
                connection.execute(
                    sa.text(f"INSERT INTO {SCHEMA}.account ({cols}) VALUES ({params})"), payload
                )
                action = "创建"
            else:
                account_id = existing
                assignments = ", ".join(f"{k} = :{k}" for k in values)
                connection.execute(
                    sa.text(
                        f"UPDATE {SCHEMA}.account SET {assignments} WHERE account_id = :aid"
                    ),
                    {**values, "aid": account_id},
                )
                action = "更新"

            # 保留已有选课的完成状态，只在缺少关系时新增。
            connection.execute(
                sa.text(
                    f"INSERT INTO {SCHEMA}.enrollment (account_id, course_id, completed) "
                    "VALUES (:aid, :cid, false) ON CONFLICT (account_id, course_id) DO NOTHING"
                ),
                {"aid": account_id, "cid": course_id},
            )
    except SQLAlchemyError as error:
        sys.exit(f"初始化失败：{type(error).__name__}: {str(error).splitlines()[0]}")

    print(f"{action}账号 {username}（{account_id}），已选课程 {course_name}（{course_id}）。")


if __name__ == "__main__":
    main()
