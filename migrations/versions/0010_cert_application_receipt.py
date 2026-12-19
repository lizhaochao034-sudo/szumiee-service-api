"""保存真实等级申请的提交版本与逐课依据回执。"""

import os
import re

from alembic import op

revision = '0010_cert_application_receipt'
down_revision = '0009_homework_drafts'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """只新增应用回执表，不改变真实 certification 的字段或状态机。"""
    schema = os.environ.get('BUSINESS_SCHEMA', 'zg')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', schema):
        raise ValueError('BUSINESS_SCHEMA 只能包含标准 SQL 标识符字符')
    op.execute('CREATE SCHEMA IF NOT EXISTS service_storage')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.certification_application_receipt (
            account_id text NOT NULL
                REFERENCES "{schema}".account(account_id) ON DELETE CASCADE,
            request_key text NOT NULL CHECK (length(btrim(request_key)) > 0),
            certification_id text NOT NULL UNIQUE
                REFERENCES "{schema}".certification(certification_id) ON DELETE CASCADE,
            level text NOT NULL CHECK (level IN ('basic', 'mid', 'high', 'top')),
            route_id text NOT NULL CHECK (length(btrim(route_id)) > 0),
            release text NOT NULL CHECK (length(btrim(release)) > 0),
            evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'array'),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (account_id, request_key)
        )
    ''')
    role = os.environ.get('SERVICE_STORAGE_ROLE', '')
    if role:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', role):
            raise ValueError('SERVICE_STORAGE_ROLE 只能包含标准 SQL 标识符字符')
        op.execute('GRANT USAGE ON SCHEMA service_storage TO "' + role + '"')
        op.execute(
            'GRANT SELECT, INSERT ON service_storage.certification_application_receipt TO "' + role + '"'
        )


def downgrade() -> None:
    """申请版本回执用于初审和回溯，不自动删除。"""
    raise RuntimeError('认定申请回执不支持自动降级删除，请先执行经审批的数据归档方案')
