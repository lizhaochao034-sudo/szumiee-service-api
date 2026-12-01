"""在业务库补齐学习进度所需的结构。

本迁移面向业务 schema（默认 `zg`），与 0001 的独立认证库方案并存：
- `zg.account.session_id`：服务端会话（登录时写入，登出清空）
- `zg.course_material.access_code`：网盘提取码明文（联调期；正式版可改密文）
- `zg.task_progress`：学员 × 任务完成状态
- `zg.chapter_revision`：学员 × 章节版本号，用于并发校验

全部使用 IF NOT EXISTS，可在已有联调库上重复执行而不报错。
"""

import os

from alembic import op

revision = "0002_learning_progress"
down_revision = "0001_account"
branch_labels = None
depends_on = None

SCHEMA = os.environ.get("BUSINESS_SCHEMA", "zg")

UPGRADE_SQL = f"""
ALTER TABLE {SCHEMA}.account ADD COLUMN IF NOT EXISTS session_id uuid;

ALTER TABLE {SCHEMA}.course_material ADD COLUMN IF NOT EXISTS access_code text;

CREATE TABLE IF NOT EXISTS {SCHEMA}.task_progress (
    account_id text NOT NULL REFERENCES {SCHEMA}.account(account_id) ON DELETE CASCADE,
    course_id  text NOT NULL,
    chapter_id text NOT NULL,
    task_id    text NOT NULL,
    done       boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (account_id, course_id, chapter_id, task_id),
    FOREIGN KEY (course_id, chapter_id, task_id)
        REFERENCES {SCHEMA}.task(course_id, chapter_id, task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS {SCHEMA}.chapter_revision (
    account_id text NOT NULL REFERENCES {SCHEMA}.account(account_id) ON DELETE CASCADE,
    course_id  text NOT NULL,
    chapter_id text NOT NULL,
    version    integer NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, course_id, chapter_id),
    FOREIGN KEY (course_id, chapter_id)
        REFERENCES {SCHEMA}.chapter(course_id, chapter_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_task_progress_account
    ON {SCHEMA}.task_progress (account_id, course_id, chapter_id);
"""

DOWNGRADE_SQL = f"""
DROP TABLE IF EXISTS {SCHEMA}.chapter_revision;
DROP TABLE IF EXISTS {SCHEMA}.task_progress;
ALTER TABLE {SCHEMA}.course_material DROP COLUMN IF EXISTS access_code;
ALTER TABLE {SCHEMA}.account DROP COLUMN IF EXISTS session_id;
"""


def upgrade() -> None:
    """创建进度表并补列，兼容已有数据。"""
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    """回滚本次迁移创建的对象。"""
    op.execute(DOWNGRADE_SQL)
