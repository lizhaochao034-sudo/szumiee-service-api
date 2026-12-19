"""在真实账号库的原提交记录上保存重提草稿并恢复待审，不新增作业轮次。"""

import json

import sqlalchemy as sa
from fastapi import HTTPException

from app.api.materials import Assignment
from app.api.resubmission import RoundReceipt, Resubmission


class AccountRoundStore:
    """用同一条 ``zg.submission`` 记录承载材料修改和重新送审。"""

    def history(self, connection, owner: Assignment, submissions: set[str]) -> list[str] | None:
        """仅在只有本人这一条作业记录时返回单元素链，不推断旧的多轮关系。"""
        if len(submissions) != 1:
            return None
        identifier = next(iter(submissions))
        found = connection.execute(sa.text("""
            select 1 from zg.submission
            where submission_id = :id and student_account_id = :account
              and course_id = :course and assignment_id = :assignment
        """), {'id': identifier, **vars(owner)}).scalar_one_or_none()
        return [identifier] if found else None

    def draft(self, connection, owner: Assignment, previous: str):
        """读取原申请当前已保存的材料，首次打开时以原送审时间作为版本。"""
        return connection.execute(sa.text("""
            select submission_id, repository_url, ppt_oss_key, ppt_original_name,
                   video_oss_key, video_original_name,
                   coalesce(saved_at, submitted_at) as saved_at
            from zg.submission
            where submission_id = :previous and student_account_id = :account
              and course_id = :course and assignment_id = :assignment
        """), {'previous': previous, **vars(owner)}).mappings().one_or_none()

    def save(self, connection, owner: Assignment, previous: str, materials: dict):
        """原地保存三项材料并提升草稿版本，审核状态仍保持数据库的退回值。"""
        row = connection.execute(sa.text("""
            update zg.submission set
                repository_url = :repository_url,
                ppt_oss_key = :ppt_oss_key, ppt_original_name = :ppt_original_name,
                video_oss_key = :video_oss_key, video_original_name = :video_original_name,
                saved_at = greatest(clock_timestamp(),
                    coalesce(saved_at, submitted_at, '-infinity'::timestamptz) + interval '1 microsecond')
            where submission_id = :previous and student_account_id = :account
              and course_id = :course and assignment_id = :assignment
              and status = 'rejected' and submitted_at is not null and passed_at is null
            returning submission_id, repository_url, ppt_oss_key, ppt_original_name,
                      video_oss_key, video_original_name, saved_at
        """), {'previous': previous, **vars(owner), **materials}).mappings().one_or_none()
        if row is None:
            raise HTTPException(409, '当前申请已变化，请刷新学习进度')
        return row

    def find(self, connection, account: str, key: str):
        """按本人操作键回放首次成功回执，避免网络重试重复清空审核状态。"""
        row = connection.execute(sa.text("""
            select payload, receipt from service_storage.homework_resubmission_receipt
            where account_id = :account and request_key = :key
        """), {'account': account, 'key': key}).mappings().one_or_none()
        if row is None:
            return None
        return Resubmission.model_validate(row['payload']), RoundReceipt.model_validate(row['receipt'])

    def create(self, connection, owner: Assignment, previous: str, body: Resubmission,
               materials: dict) -> RoundReceipt:
        """把原记录重置为待审并清除旧结论，再在同一事务保存幂等回执。"""
        params = {'previous': previous, **vars(owner), **materials}
        submitted = connection.execute(sa.text("""
            update zg.submission set status = 'submitted', submitted_at = clock_timestamp(),
                saved_at = clock_timestamp(), passed_at = null,
                repository_url = :repository_url,
                ppt_oss_key = :ppt_oss_key, ppt_original_name = :ppt_original_name,
                video_oss_key = :video_oss_key, video_original_name = :video_original_name
            where submission_id = :previous and student_account_id = :account
              and course_id = :course and assignment_id = :assignment
              and status = 'rejected' and submitted_at is not null and passed_at is null
              and exists (select 1 from zg.enrollment current_course
                          where current_course.account_id = :account and current_course.course_id = :course
                            and current_course.submission_id = :previous)
            returning submitted_at
        """), params).scalar_one_or_none()
        if submitted is None:
            raise HTTPException(409, '当前申请已变化，请刷新学习进度')
        # 同一记录只保留一次当前审核；旧结论与评分必须移除，后续才能在同一主键下重新办理。
        for statement in (
            'delete from zg.criterion_score where submission_id = :previous',
            'delete from zg.presentation_result where submission_id = :previous',
            'delete from zg.presentation_schedule where submission_id = :previous',
            'delete from zg.material_review where submission_id = :previous',
        ):
            connection.execute(sa.text(statement), params)
        receipt = RoundReceipt(id=previous, previousId=previous, status='review', submittedAt=submitted)
        connection.execute(sa.text("""
            insert into service_storage.homework_resubmission_receipt (
                account_id, request_key, submission_id, course_id, payload, receipt
            ) values (
                :account, :request_key, :previous, :course, cast(:payload as jsonb), cast(:receipt as jsonb)
            )
        """), {'account': owner.account, 'request_key': body.requestKey, 'previous': previous,
                'course': owner.course, 'payload': json.dumps(body.model_dump(mode='json'), ensure_ascii=False),
                'receipt': json.dumps(receipt.model_dump(mode='json'), ensure_ascii=False)})
        return receipt
