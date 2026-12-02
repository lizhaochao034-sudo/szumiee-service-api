"""为本地联调准备学员、助教和管理员三种角色的演示账号。

通过 DATABASE_URL 连接业务库，要求目标模式的账号表已含会话列，
并且已有培养路线和目标课程。可用 BUSINESS_SCHEMA 和 DEMO_COURSE_NAME
覆盖默认模式和课程。内置密码易猜测，仅限联调环境。
"""

import os
import sys
from uuid import uuid4

import psycopg

from app.core.security import password_hasher

SCHEMA = os.environ.get("BUSINESS_SCHEMA", "zg")
COURSE_NAME = os.environ.get("DEMO_COURSE_NAME", "C 语言")

# 最后一项是展示标签，不写入业务库；落库角色取第三项。
ACCOUNTS = (
    ("xueyuan", "联调学员", "student", "xueyuan", "student"),
    ("zhujiao", "联调助教", "ta", "zhujiao", "ta"),
    ("buzhang", "部长", "mgmt", "buzhang", "admin"),
)


def main() -> None:
    """按登录名写入演示账号并补齐选课，保留既有选课状态。

    更新已有账号只覆盖联调所需的资料，保留账号 ID 并清空旧会话。

    Raises:
        SystemExit: 未设置 DATABASE_URL，或找不到目标课程。
        psycopg.Error: 连接数据库或执行事务失败。
    """
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        sys.exit("请提供 DATABASE_URL。")

    with psycopg.connect(url) as connection, connection.cursor() as cursor:
        cursor.execute(f"select route_id from {SCHEMA}.route order by route_id limit 1")
        route_id = cursor.fetchone()[0]
        cursor.execute(
            f"select course_id from {SCHEMA}.course where name = %s", (COURSE_NAME,)
        )
        course = cursor.fetchone()
        if course is None:
            sys.exit(f"找不到课程：{COURSE_NAME}")
        course_id = course[0]

        for username, name, role, password, _display in ACCOUNTS:
            values = {
                "username": username,
                "name": name,
                "roles": [role],
                "password_hash": password_hasher.hash(password),
                "route_id": route_id,
            }

            cursor.execute(
                f"select account_id from {SCHEMA}.account where username = %s", (username,)
            )
            row = cursor.fetchone()
            if row is None:
                account_id = str(uuid4())
                cursor.execute(
                    f"""insert into {SCHEMA}.account
                        (account_id, username, name, roles, password_hash, route_id,
                         school, major, grade, department, training_status, engineer_level,
                         theme, layout, notify_master, notify_forum, notify_learning, notify_agent)
                        values (%s, %s, %s, %s, %s, %s, '深圳大学', '生物医学工程', '2024',
                                '医工融合卓越工程师协会', '训练中', '初阶', 'light', 'standard',
                                true, true, true, true)""",
                    (account_id, username, name, [role], values["password_hash"], route_id),
                )
            else:
                account_id = row[0]
                cursor.execute(
                    f"""update {SCHEMA}.account
                        set username = %s, name = %s, roles = %s, password_hash = %s,
                            route_id = %s, session_id = null
                        where account_id = %s""",
                    (username, name, [role], values["password_hash"], route_id, account_id),
                )

            # 联调期间也为助教和管理员建立选课关系，以便访问课程内容。
            cursor.execute(
                f"""insert into {SCHEMA}.enrollment (account_id, course_id, completed)
                    values (%s, %s, false) on conflict (account_id, course_id) do nothing""",
                (account_id, course_id),
            )
            print(f"{'更新' if row else '新建'} {username}（{name}，{role}）")

        connection.commit()


if __name__ == "__main__":
    main()
