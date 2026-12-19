"""创建本人规划及不含正文的创建幂等记录。"""

import os
import re

from alembic import op

revision = '0004_personal_plans'
down_revision = '0003_homework_materials'
branch_labels = None
depends_on = None

BUSINESS_SCHEMA = os.environ.get('BUSINESS_SCHEMA', 'zg')
if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', BUSINESS_SCHEMA):
    raise ValueError('BUSINESS_SCHEMA 只能包含标准 SQL 标识符字符')


def upgrade() -> None:
    """创建应用管理表；仅通过迁移流程显式部署。"""
    op.execute('CREATE SCHEMA IF NOT EXISTS service_storage')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.personal_plan (
            id text PRIMARY KEY,
            account_id text NOT NULL REFERENCES "{BUSINESS_SCHEMA}".account(account_id) ON DELETE CASCADE,
            scope text NOT NULL CHECK (scope IN ('year', 'month', 'week', 'day')),
            content text NOT NULL CHECK (btrim(content) <> ''),
            target_date date NOT NULL,
            position bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
            version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    ''')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.personal_plan_request (
            account_id text NOT NULL REFERENCES "{BUSINESS_SCHEMA}".account(account_id) ON DELETE CASCADE,
            request_key uuid NOT NULL,
            plan_id text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (account_id, request_key)
        )
    ''')
    op.execute('''
        CREATE INDEX IF NOT EXISTS ix_personal_plan_account_order
        ON service_storage.personal_plan (account_id, position)
    ''')
    role = os.environ.get('SERVICE_STORAGE_ROLE', '')
    if role:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', role):
            raise ValueError('SERVICE_STORAGE_ROLE 只能包含标准 SQL 标识符字符')
        op.execute(f'GRANT USAGE ON SCHEMA service_storage TO "{role}"')
        op.execute(
            'GRANT SELECT, INSERT, UPDATE, DELETE ON service_storage.personal_plan '
            f'TO "{role}"'
        )
        op.execute(
            'GRANT SELECT, INSERT ON service_storage.personal_plan_request '
            f'TO "{role}"'
        )


def downgrade() -> None:
    """防止普通降级删除用户规划。"""
    raise RuntimeError('本人规划表不支持自动降级删除，请先执行经审批的数据归档方案')
