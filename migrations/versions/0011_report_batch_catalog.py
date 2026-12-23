"""保存部长新建的汇报批次名称，供后续复用与删除。"""

import os
import re

from alembic import op

revision = '0011_report_batch_catalog'
down_revision = '0010_cert_application_receipt'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """只新增应用批次目录表，不改真实汇报安排。"""
    schema = os.environ.get('BUSINESS_SCHEMA', 'zg')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', schema):
        raise ValueError('BUSINESS_SCHEMA 只能包含标准 SQL 标识符字符')
    op.execute('CREATE SCHEMA IF NOT EXISTS service_storage')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.report_batch_catalog (
            batch_id text PRIMARY KEY CHECK (length(btrim(batch_id)) > 0),
            name text NOT NULL UNIQUE
                CHECK (length(btrim(name)) > 0 AND length(name) <= 40 AND name = btrim(name)),
            created_by text NOT NULL
                REFERENCES "{schema}".account(account_id) ON DELETE CASCADE,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    ''')

    role = os.environ.get('SERVICE_STORAGE_ROLE', '')
    if role:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', role):
            raise ValueError('SERVICE_STORAGE_ROLE 只能包含标准 SQL 标识符字符')
        op.execute('GRANT USAGE ON SCHEMA service_storage TO "' + role + '"')
        op.execute(
            'GRANT SELECT, INSERT, DELETE ON service_storage.report_batch_catalog TO "' + role + '"'
        )


def downgrade() -> None:
    """自定义批次属于业务记录，不自动降级删除。"""
    raise RuntimeError('汇报批次目录不支持自动降级删除，请先执行经审批的数据归档方案')
