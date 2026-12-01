"""创建/更新三个联调账号（学员、助教、管理员）。

幂等：按 username 判断，存在就更新密码与资料，不存在就插入。
默认密码与用户名相同，仅用于联调，不要用于生产。

用法（本机，隧道在 56435）：
    DATABASE_URL=postgresql://w:<密码>@127.0.0.1:56435/zhuogong_dev \
    python -m scripts.bootstrap_demo_accounts
"""

import os
import sys
from uuid import uuid4

import psycopg

from app.core.security import password_hasher

SCHEMA = os.environ.get("BUSINESS_SCHEMA", "zg")
COURSE_NAME = os.environ.get("DEMO_COURSE_NAME", "C 语言")

# 用户名、显示名、角色、密码
ACCOUNTS = (
    ("xueyuan", "联调学员", "student", "xueyuan", "student"),
    ("zhujiao", "联调助教", "ta", "zhujiao", "ta"),
    ("buzhang", "部长", "mgmt", "buzhang", "admin"),
)


def main() -> None:
    """按用户名写入三个联调账号，并为他们选上指定课程。"""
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
            # 联调期间让助教/管理员也能看到课程内容
            cursor.execute(
                f"""insert into {SCHEMA}.enrollment (account_id, course_id, completed)
                    values (%s, %s, false) on conflict (account_id, course_id) do nothing""",
                (account_id, course_id),
            )
            print(f"{'更新' if row else '新建'} {username}（{name}，{role}）")
        connection.commit()


if __name__ == "__main__":
    main()
