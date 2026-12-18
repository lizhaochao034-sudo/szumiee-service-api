"""创建应用管理的大作业材料表，原件永久保留并按 1 MiB 分块存储。"""

import os
import re

from alembic import op

revision = '0003_homework_materials'
down_revision = '0002_learning_progress'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """创建材料元数据与分块表，并按需授权运行时数据库角色。"""
    op.execute('CREATE SCHEMA IF NOT EXISTS service_storage')
    op.execute('''
        CREATE TABLE IF NOT EXISTS service_storage.homework_material (
            object_key text PRIMARY KEY,
            owner_account_id text NOT NULL,
            course_id text NOT NULL,
            assignment_id text NOT NULL,
            file_type text NOT NULL CHECK (file_type IN ('ppt', 'video')),
            original_name text NOT NULL,
            content_type text NOT NULL,
            expected_size bigint NOT NULL CHECK (expected_size > 0),
            byte_size bigint,
            status text NOT NULL CHECK (status IN ('pending', 'uploaded')),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            uploaded_at timestamptz,
            CHECK ((status = 'pending' AND byte_size IS NULL AND uploaded_at IS NULL)
                OR (status = 'uploaded' AND byte_size = expected_size AND uploaded_at IS NOT NULL))
        )
    ''')
    op.execute('''
        CREATE TABLE IF NOT EXISTS service_storage.homework_material_chunk (
            object_key text NOT NULL REFERENCES service_storage.homework_material(object_key),
            chunk_index integer NOT NULL CHECK (chunk_index >= 0),
            payload bytea NOT NULL,
            PRIMARY KEY (object_key, chunk_index)
        )
    ''')
    role = os.environ.get('SERVICE_STORAGE_ROLE', '')
    if role:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', role):
            raise ValueError('SERVICE_STORAGE_ROLE 只能包含标准 SQL 标识符字符')
        op.execute(f'GRANT USAGE ON SCHEMA service_storage TO "{role}"')
        op.execute(
            'GRANT SELECT, INSERT, UPDATE ON service_storage.homework_material '
            f'TO "{role}"'
        )
        op.execute(
            'GRANT SELECT, INSERT ON service_storage.homework_material_chunk '
            f'TO "{role}"'
        )


def downgrade() -> None:
    """拒绝删除含永久附件的表，避免普通降级误删用户材料。"""
    raise RuntimeError('永久附件表不支持自动降级删除，请先执行经审批的归档方案')
