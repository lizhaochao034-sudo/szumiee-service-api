"""创建真实账号库使用的首次大作业草稿表。"""

import os
import re

from alembic import op

revision = '0009_homework_drafts'
down_revision = '0008_homework_resubmission'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """只新增应用草稿表，真实 submission 仍仅保存已正式提交的记录。"""
    schema = os.environ.get('BUSINESS_SCHEMA', 'zg')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', schema):
        raise ValueError('BUSINESS_SCHEMA 只能包含标准 SQL 标识符字符')
    op.execute('CREATE SCHEMA IF NOT EXISTS service_storage')
    op.execute(f'''
        CREATE TABLE IF NOT EXISTS service_storage.homework_draft (
            draft_id text PRIMARY KEY,
            account_id text NOT NULL
                REFERENCES "{schema}".account(account_id) ON DELETE CASCADE,
            course_id text NOT NULL,
            assignment_id text NOT NULL,
            repository_url text,
            ppt_oss_key text,
            ppt_original_name text,
            video_oss_key text,
            video_original_name text,
            saved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            submitted_submission_id text UNIQUE
                REFERENCES "{schema}".submission(submission_id) ON DELETE CASCADE,
            submitted_at timestamptz,
            UNIQUE (account_id, course_id, assignment_id),
            CHECK ((ppt_oss_key IS NULL) = (ppt_original_name IS NULL)),
            CHECK ((video_oss_key IS NULL) = (video_original_name IS NULL)),
            CHECK ((submitted_submission_id IS NULL) = (submitted_at IS NULL))
        )
    ''')

    role = os.environ.get('SERVICE_STORAGE_ROLE', '')
    if role:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', role):
            raise ValueError('SERVICE_STORAGE_ROLE 只能包含标准 SQL 标识符字符')
        op.execute('GRANT USAGE ON SCHEMA service_storage TO "' + role + '"')
        op.execute(
            'GRANT SELECT, INSERT, UPDATE ON service_storage.homework_draft TO "' + role + '"'
        )


def downgrade() -> None:
    """草稿与首次提交关联属于业务记录，不自动删除。"""
    raise RuntimeError('作业草稿不支持自动降级删除，请先执行经审批的数据归档方案')
