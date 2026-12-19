"""创建同记录重提的首次成功回执表，不保存作业版本历史。"""

import os
import re

from alembic import op

revision = '0008_homework_resubmission'
down_revision = '0007_report_batch_receipts'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """只新增应用回执表，不改变共享业务表结构。"""
    schema = os.environ.get('BUSINESS_SCHEMA', 'zg')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', schema):
        raise ValueError('BUSINESS_SCHEMA 只能包含标准 SQL 标识符字符')
    op.execute('CREATE SCHEMA IF NOT EXISTS service_storage')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.homework_resubmission_receipt (
            account_id text NOT NULL
                REFERENCES "{schema}".account(account_id) ON DELETE CASCADE,
            request_key text NOT NULL CHECK (length(btrim(request_key)) > 0),
            submission_id text NOT NULL,
            course_id text NOT NULL,
            payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
            receipt jsonb NOT NULL CHECK (jsonb_typeof(receipt) = 'object'),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (account_id, request_key),
            FOREIGN KEY (submission_id, account_id, course_id)
                REFERENCES "{schema}".submission(submission_id, student_account_id, course_id)
                ON DELETE CASCADE
        )
    ''')

    role = os.environ.get('SERVICE_STORAGE_ROLE', '')
    if role:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', role):
            raise ValueError('SERVICE_STORAGE_ROLE 只能包含标准 SQL 标识符字符')
        op.execute('GRANT USAGE ON SCHEMA service_storage TO "' + role + '"')
        op.execute(
            'GRANT SELECT, INSERT ON service_storage.homework_resubmission_receipt TO "' + role + '"'
        )


def downgrade() -> None:
    """重提回执用于网络重试对账，不自动删除。"""
    raise RuntimeError('重提回执不支持自动降级删除，请先执行经审批的数据归档方案')
