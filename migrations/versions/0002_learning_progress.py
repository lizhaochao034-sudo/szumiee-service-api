"""补齐业务库的登录会话、资料访问和学习进度结构。

此迁移作用于 BUSINESS_SCHEMA 指定的业务模式（默认 zg），与 0001 的
独立认证表不同。业务账号、课程资料、任务和章节表需要预先存在。
账号会话列用于登录和登出，课程资料列保存联调期的明文网盘提取码；
进度表按学员和任务记录完成状态，版本表按学员和章节记录并发校验版本号。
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
    """补充业务列和进度表，同名对象已存在时不校正其定义。"""
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    """删除进度表和新增列，即使这些对象在升级前就已存在。"""
    op.execute(DOWNGRADE_SQL)
