"""为真实账号库在应用表保存首次大作业草稿，避免向真实 submission 写不存在的状态。"""

import os

import sqlalchemy as sa

SCHEMA = os.environ.get('BUSINESS_SCHEMA', 'zg')
_FIELDS = """draft_id, repository_url, ppt_oss_key, ppt_original_name, video_oss_key,
             video_original_name, saved_at, submitted_submission_id"""


def uses_service_drafts(connection) -> bool:
    """仅当真实 submission 状态约束含五态时启用应用草稿表，旧合成库保持原路径。"""
    if connection is None:
        return False
    return bool(connection.execute(sa.text("""
        select exists (
            select 1 from pg_constraint
            where conrelid = to_regclass(:table) and contype = 'c'
              and pg_get_constraintdef(oid) like '%minister_approved%'
        )
    """), {'table': f'{SCHEMA}.submission'}).scalar())


def read_draft(connection, account: str, course: str, assignment: str, *, lock: bool = False):
    """读取本人该作业当前草稿或首次提交回执，不触碰业务 submission。"""
    clause = 'for update' if lock else ''
    return connection.execute(sa.text(f"""
        select {_FIELDS} from service_storage.homework_draft
        where account_id = :account and course_id = :course and assignment_id = :assignment
        {clause}
    """), {'account': account, 'course': course, 'assignment': assignment}).mappings().one_or_none()


def save_draft(connection, row, params: dict):
    """新建或原地更新同一份应用草稿，保存版本仅供草稿并发控制。"""
    if row is None:
        return connection.execute(sa.text(f"""
            insert into service_storage.homework_draft (
                draft_id, account_id, course_id, assignment_id, repository_url,
                ppt_oss_key, ppt_original_name, video_oss_key, video_original_name
            ) values (
                :id, :account, :course, :assignment, :repo,
                :ppt, :ppt_name, :video, :video_name
            ) returning {_FIELDS}
        """), params).mappings().one()
    return connection.execute(sa.text(f"""
        update service_storage.homework_draft set
            repository_url = :repo,
            saved_at = greatest(clock_timestamp(), saved_at + interval '1 microsecond'),
            ppt_oss_key = coalesce(:ppt, ppt_oss_key),
            ppt_original_name = coalesce(:ppt_name, ppt_original_name),
            video_oss_key = coalesce(:video, video_oss_key),
            video_original_name = coalesce(:video_name, video_original_name)
        where draft_id = :draft_id and account_id = :account
          and course_id = :course and assignment_id = :assignment
          and submitted_submission_id is null
        returning {_FIELDS}
    """), {**params, 'draft_id': row['draft_id']}).mappings().one_or_none()


def mark_submitted(connection, draft_id: str, submission_id: str):
    """将首次提交结果写回草稿回执；保留草稿行以支持同一请求安全重放。"""
    changed = connection.execute(sa.text("""
        update service_storage.homework_draft
        set submitted_submission_id = :submission, submitted_at = clock_timestamp()
        where draft_id = :draft and submitted_submission_id is null
    """), {'draft': draft_id, 'submission': submission_id})
    return changed.rowcount == 1
