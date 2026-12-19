"""创建本人待办、请求幂等记录和最近删除回执。"""

import os
import re

from alembic import op

revision = '0005_personal_todos'
down_revision = '0004_personal_plans'
branch_labels = None
depends_on = None

BUSINESS_SCHEMA = os.environ.get('BUSINESS_SCHEMA', 'zg')
if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', BUSINESS_SCHEMA):
    raise ValueError('BUSINESS_SCHEMA 只能包含标准 SQL 标识符字符')


def upgrade() -> None:
    """创建待办应用表；迁移仅由获批部署流程执行。"""
    op.execute('CREATE SCHEMA IF NOT EXISTS service_storage')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.personal_todo (
            id text PRIMARY KEY,
            account_id text NOT NULL REFERENCES "{BUSINESS_SCHEMA}".account(account_id) ON DELETE CASCADE,
            target_date date NOT NULL,
            content text,
            done boolean NOT NULL DEFAULT false,
            course_id text,
            chapter_id text,
            task_id text,
            deleted boolean NOT NULL DEFAULT false,
            position bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
            version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (account_id, id),
            CHECK (
                (course_id IS NULL AND chapter_id IS NULL AND task_id IS NULL
                    AND content IS NOT NULL AND btrim(content) <> '')
                OR
                (course_id IS NOT NULL AND chapter_id IS NOT NULL AND task_id IS NOT NULL
                    AND content IS NULL)
            )
        )
    ''')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.personal_todo_request (
            account_id text NOT NULL REFERENCES "{BUSINESS_SCHEMA}".account(account_id) ON DELETE CASCADE,
            request_key uuid NOT NULL,
            todo_id text NOT NULL,
            todo_version integer NOT NULL CHECK (todo_version >= 1),
            target_date date NOT NULL,
            content text,
            course_id text,
            chapter_id text,
            task_id text,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (account_id, request_key),
            FOREIGN KEY (account_id, todo_id)
                REFERENCES service_storage.personal_todo(account_id, id) ON DELETE CASCADE
        )
    ''')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.personal_todo_deletion (
            deletion_order bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            account_id text NOT NULL UNIQUE
                REFERENCES "{BUSINESS_SCHEMA}".account(account_id) ON DELETE CASCADE,
            todo_id text NOT NULL,
            version integer NOT NULL CHECK (version >= 2),
            deleted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY (account_id, todo_id)
                REFERENCES service_storage.personal_todo(account_id, id) ON DELETE CASCADE
        )
    ''')
    op.execute('''
        CREATE INDEX IF NOT EXISTS ix_personal_todo_account_date_order
        ON service_storage.personal_todo (account_id, target_date, position)
        WHERE NOT deleted
    ''')
    op.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS uq_personal_todo_task_day
        ON service_storage.personal_todo (account_id, target_date, course_id, chapter_id, task_id)
        WHERE NOT deleted AND task_id IS NOT NULL
    ''')

    role = os.environ.get('SERVICE_STORAGE_ROLE', '')
    if role:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', role):
            raise ValueError('SERVICE_STORAGE_ROLE 只能包含标准 SQL 标识符字符')
        op.execute(f'GRANT USAGE ON SCHEMA service_storage TO "{role}"')
        op.execute(
            'GRANT SELECT, INSERT, UPDATE ON service_storage.personal_todo '
            f'TO "{role}"'
        )
        op.execute(
            'GRANT SELECT, INSERT ON service_storage.personal_todo_request '
            f'TO "{role}"'
        )
        op.execute(
            'GRANT SELECT, INSERT, DELETE ON service_storage.personal_todo_deletion '
            f'TO "{role}"'
        )


def downgrade() -> None:
    """防止普通降级删除本人安排和请求历史。"""
    raise RuntimeError('本人待办表不支持自动降级删除，请先执行经审批的数据归档方案')
