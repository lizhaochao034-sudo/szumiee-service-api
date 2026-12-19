"""创建助教站内提醒的幂等回执与每日额度表。"""

import os
import re

from alembic import op

revision = '0006_reminder_deliveries'
down_revision = '0005_personal_todos'
branch_labels = None
depends_on = None

BUSINESS_SCHEMA = os.environ.get('BUSINESS_SCHEMA', 'zg')
if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', BUSINESS_SCHEMA):
    raise ValueError('BUSINESS_SCHEMA 只能包含标准 SQL 标识符字符')


def upgrade() -> None:
    """新增应用回执表并授予明确指定的运行角色最小权限。"""
    op.execute('CREATE SCHEMA IF NOT EXISTS service_storage')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.reminder_delivery (
            sender_id text NOT NULL
                REFERENCES "{BUSINESS_SCHEMA}".account(account_id) ON DELETE CASCADE,
            sender_role text NOT NULL CHECK (sender_role IN ('ta', 'department_head')),
            request_key uuid NOT NULL,
            student_id text NOT NULL
                REFERENCES "{BUSINESS_SCHEMA}".account(account_id) ON DELETE CASCADE,
            course_id text,
            message_id text NOT NULL UNIQUE
                REFERENCES "{BUSINESS_SCHEMA}".message(id) DEFERRABLE INITIALLY DEFERRED,
            sent_at_ms bigint NOT NULL CHECK (sent_at_ms >= 0),
            sent_day date NOT NULL,
            PRIMARY KEY (sender_id, request_key),
            UNIQUE (student_id, sent_day)
        )
    ''')

    role = os.environ.get('SERVICE_STORAGE_ROLE', '')
    if role:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', role):
            raise ValueError('SERVICE_STORAGE_ROLE 只能包含标准 SQL 标识符字符')
        op.execute('GRANT USAGE ON SCHEMA service_storage TO "' + role + '"')
        op.execute(
            'GRANT SELECT, INSERT ON service_storage.reminder_delivery TO "' + role + '"'
        )
        op.execute(
            f'GRANT SELECT, INSERT ON "{BUSINESS_SCHEMA}".message TO "{role}"'
        )
        op.execute(
            f'GRANT SELECT, INSERT, UPDATE ON "{BUSINESS_SCHEMA}".received_message TO "{role}"'
        )


def downgrade() -> None:
    """避免自动删除提醒历史和用户可见消息。"""
    raise RuntimeError('提醒发送记录不支持自动降级删除，请先执行经审批的数据归档方案')
