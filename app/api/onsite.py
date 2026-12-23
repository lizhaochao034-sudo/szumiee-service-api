"""确认当场评审的单人成绩，配置和站内收件写入就绪后才允许保存。"""

from decimal import Decimal
from typing import Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from app.api.auth import AuthRoute, Identity, check_origin, me
from app.api.homework_status import homework_result, homework_transition, normalize_homework_status
from app.api.learning import SCHEMA, _lock_progress
from app.core.roles import role_match_sql
from app.api.learning_models import ProgressError
from app.api.report_actions import lock_report_batch
from app.api.review import DimensionScore, _onsite_rubric, _transaction, score_totals

router = APIRouter(
    prefix='/api/v1/ta/homework-submissions', tags=['homework-review'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 409, 422, 503)},
)


class SubmittedDimension(BaseModel):
    """以原始十进制文本传递分数，避免 JSON 数字经过浏览器舍入。"""

    model_config = ConfigDict(extra='forbid')
    key: str = Field(pattern=r'\S')
    score: str = Field(pattern=r'^[0-9]+(?:\.[0-9]+)?$')


class ScoreConfirmation(BaseModel):
    """评审提交本人看到的模板版本、各大项分数和结论。未通过时必须填写答辩记录。"""

    model_config = ConfigDict(extra='forbid')
    reviewerId: str = Field(pattern=r'\S')
    rubricVersion: str = Field(pattern=r'\S')
    dimensions: list[SubmittedDimension] = Field(min_length=1)
    result: Literal['pass', 'reject']
    comment: str | None = Field(default=None, max_length=1000)

    @field_validator('comment')
    @classmethod
    def clean_comment(cls, value: str | None) -> str | None:
        """保留正文，纯空白不作为原因。"""
        return (value or '').strip() or None

    @model_validator(mode='after')
    def require_reason(self):
        """D005 通过可不填写，不通过时给学员留下修改依据。"""
        if self.result == 'reject' and not self.comment:
            raise ValueError('请在答辩记录中说明不通过的原因。')
        return self


class ConfirmedScore(BaseModel):
    """事务内的核对结果，提交成功后才可通知调用方。"""

    submissionId: str
    status: Literal['passed', 'rejected']
    total: Decimal
    maxTotal: Decimal
    notified: bool = Field(description='已在本次事务写入站内收件，不代表学员已读')

    @field_serializer('total', 'maxTotal', when_used='json')
    def serialize_score(self, value: Decimal) -> str:
        """仅在生成 JSON 时展开指数，内部仍按原始十进制数核对。"""
        return format(value, 'f')


class PresentationEvaluation(BaseModel):
    """无评分细则的现场汇报：由到场评审填写评价并判断是否通过。"""

    model_config = ConfigDict(extra='forbid')
    reviewerId: str = Field(pattern=r'\S')
    result: Literal['pass', 'reject']
    comment: str | None = Field(default=None, max_length=1000)

    @field_validator('comment')
    @classmethod
    def clean_comment(cls, value: str | None) -> str | None:
        """保留评价正文，纯空白不作为不通过原因。"""
        return (value or '').strip() or None

    @model_validator(mode='after')
    def require_reason(self):
        """通过时评价选填；不通过时留给学员明确原因。"""
        if self.result == 'reject' and not self.comment:
            raise ValueError('请在汇报评价中说明不通过的原因。')
        return self


class ConfirmedPresentation(BaseModel):
    """汇报评价保存后的结论回执，不包含未配置的分数。"""

    submissionId: str
    status: Literal['passed', 'rejected']
    notified: bool


def _lock_target(connection, reviewer: str, submission: str):
    """先按改派和发布的顺序获取批次及学员锁，再重新读取指派和申请。"""
    params = dict(reviewer=reviewer, submission=submission)
    target = connection.execute(sa.text(f"""
        select plan.batch_id, item.student_account_id as student
        from {SCHEMA}.presentation_schedule plan join {SCHEMA}.submission item using (submission_id)
        where plan.submission_id = :submission and plan.published and plan.presentation_ta_account_id = :reviewer
    """), params).mappings().one_or_none()
    if not target:
        raise HTTPException(403, '不在你的当场评审范围')
    if not target['batch_id']:
        raise HTTPException(409, '请先核对本场批次')
    lock_report_batch(connection, target['batch_id'])
    _lock_progress(connection, target['student'])
    row = connection.execute(sa.text(f"""
        select item.assignment_id, item.status, item.student_account_id as student, plan.batch_id, course.name,
               exists (select 1 from {SCHEMA}.presentation_result result
                       where result.submission_id = :submission) as scored
        from {SCHEMA}.presentation_schedule plan join {SCHEMA}.submission item using (submission_id)
        join {SCHEMA}.account reviewer on reviewer.account_id = :reviewer
            and {role_match_sql('reviewer.roles', 'ta')}
        join {SCHEMA}.course course on course.course_id = item.course_id
        join {SCHEMA}.enrollment current_course on current_course.account_id = item.student_account_id
            and current_course.course_id = item.course_id and current_course.submission_id = item.submission_id
        join {SCHEMA}.material_review decision on decision.submission_id = item.submission_id
        where item.submission_id = :submission and plan.published and plan.presentation_ta_account_id = :reviewer
            and item.student_account_id <> :reviewer
        for update of plan, item for share of reviewer, current_course, decision
    """), params).mappings().one_or_none()
    if not row:
        raise HTTPException(403, '不在你的当场评审范围')
    if row['batch_id'] != target['batch_id'] or row['student'] != target['student']:
        raise HTTPException(409, '当场安排已变化，请刷新队列')
    if row['scored'] or normalize_homework_status(row['status']) != 'scheduled':
        raise HTTPException(409, '该申请已办理或不在待评分状态')
    connection.execute(sa.text(f"""
        select criterion_id from {SCHEMA}.grading_criterion where assignment_id = :assignment
        order by criterion_id for share
    """), {'assignment': row['assignment_id']})
    return row


def _save_dimensions(connection, submission, assignment, criteria, dimensions):
    """按当前模板顺序保存，逐项比对数据库回读值，拒绝存储时静默舍入。"""
    scores = {entry.key: entry.score for entry in dimensions}
    rows = [dict(submission=submission, assignment=assignment, key=rule['id'], pos=rule['pos'],
                 score=scores[rule['id']], maximum=rule['maxScore']) for rule in criteria]
    connection.execute(sa.text(f"""
        insert into {SCHEMA}.criterion_score (submission_id, assignment_id, criterion_id, pos, score, max_score)
        values (:submission, :assignment, :key, :pos, :score, :maximum)
    """), rows)
    stored = connection.execute(sa.text(f"""
        select assignment_id, criterion_id, pos, score, max_score from {SCHEMA}.criterion_score
        where submission_id = :submission order by pos, criterion_id
    """), {'submission': submission}).all()
    expected = [(assignment, row['key'], row['pos'], row['score'], row['maximum']) for row in rows]
    if stored != expected:
        raise HTTPException(409, '逐项得分未能按原值保存，请核对评分配置')


def confirm_score(connection, reviewer: str, submission: str, body: ScoreConfirmation,
                  notify, read_steps) -> ConfirmedScore:
    """在同一事务内复核并确认一份现场成绩，并触发数据库同步适用的课程完成结论。

    Args:
        connection: 调用方开启的事务连接，外层负责最终提交或回滚。
        reviewer: 登录态核对后的当场评审账号，不能由表单指定。
        submission: 学员本次申请编号。
        body: 经校验的逐项分数和评审自主选择的结论。
        notify: 仅使用同一连接写入站内收件记录的函数，不向外部推送。
        read_steps: 根据当次作业读出完整步长配置的函数，缺失时禁止保存。

    Returns:
        按当前维度复核的分数和结论，不代表已在外层事务提交。

    Raises:
        HTTPException: 范围失效、重复办理、评分不符或通知不可用时停止确认。
    """
    if body.reviewerId != reviewer:
        raise HTTPException(403, '登录账号已变化，请重新进入队列')
    if notify is None or read_steps is None:
        raise HTTPException(503, '评分配置或站内通知暂不可用，评分未保存')
    with connection.begin_nested():
        target = _lock_target(connection, reviewer, submission)
        _, criteria, version = _onsite_rubric(connection, reviewer, submission, read_steps)
        if not version or version != body.rubricVersion:
            raise HTTPException(409, '评分细则不可用或已变化，请刷新后重新评分')
        if 'scoreStep' not in criteria[0]:
            raise HTTPException(503, '评分步长尚未核实，评分未保存')
        dimensions = [DimensionScore(key=row.key, score=Decimal(row.score)) for row in body.dimensions]
        total, maximum = score_totals(criteria, dimensions)
        params = dict(submission=submission, reviewer=reviewer,
                      result=homework_result(target['status'], body.result == 'pass'), comment=body.comment)
        completed = connection.scalar(sa.text(f"""
            insert into {SCHEMA}.presentation_result (submission_id, reviewer_account_id, result, comment, completed_at)
            values (:submission, :reviewer, :result, :comment, clock_timestamp())
            on conflict (submission_id) do nothing returning completed_at
        """), params)
        if completed is None:
            raise HTTPException(409, '该申请已评分')
        _save_dimensions(connection, submission, target['assignment_id'], criteria, dimensions)
        passed = body.result == 'pass'
        status = 'passed' if passed else 'rejected'
        changed = connection.execute(sa.text(f"""
            update {SCHEMA}.submission set status = :status, passed_at = :passed_at
            where submission_id = :submission and status = :current_status
        """), dict(submission=submission,
                   status=homework_transition(target['status'], status), passed_at=completed if passed else None,
                   current_status=target['status']))
        if changed.rowcount != 1:
            raise HTTPException(409, '申请已变化，请刷新队列')
        title = '现场汇报已通过' if passed else '现场汇报未通过'
        content = f"{target['name']}：{title}" + (f'。答辩记录：{body.comment}' if body.comment else '')
        notify(connection, reviewer, target['student'], title, content)
        return ConfirmedScore(submissionId=submission, status=status, total=total, maxTotal=maximum, notified=True)


def confirm_presentation(connection, reviewer: str, submission: str, body: PresentationEvaluation,
                         notify) -> ConfirmedPresentation:
    """没有评分细则时只保存汇报评价与结论；配置了细则的作业仍走逐项评分。"""
    if body.reviewerId != reviewer:
        raise HTTPException(403, '登录账号已变化，请重新进入队列')
    if notify is None:
        raise HTTPException(503, '站内通知暂不可用，汇报评价未保存')
    with connection.begin_nested():
        target = _lock_target(connection, reviewer, submission)
        configured = connection.scalar(sa.text(f"""
            select exists (select 1 from {SCHEMA}.grading_criterion where assignment_id = :assignment)
        """), {'assignment': target['assignment_id']})
        if configured:
            raise HTTPException(409, '该作业已配置评分细则，请按评分细则评价')
        completed = connection.scalar(sa.text(f"""
            insert into {SCHEMA}.presentation_result
                (submission_id, reviewer_account_id, result, comment, completed_at)
            values (:submission, :reviewer, :result, :comment, clock_timestamp())
            on conflict (submission_id) do nothing returning completed_at
        """), dict(submission=submission, reviewer=reviewer,
                   result=homework_result(target['status'], body.result == 'pass'), comment=body.comment))
        if completed is None:
            raise HTTPException(409, '该申请已评价')
        passed = body.result == 'pass'
        status = 'passed' if passed else 'rejected'
        changed = connection.execute(sa.text(f"""
            update {SCHEMA}.submission set status = :status, passed_at = :passed_at
            where submission_id = :submission and status = :current_status
        """), dict(submission=submission, status=homework_transition(target['status'], status),
                   passed_at=completed if passed else None, current_status=target['status']))
        if changed.rowcount != 1:
            raise HTTPException(409, '申请已变化，请刷新队列')
        title = '现场汇报已通过' if passed else '现场汇报未通过'
        content = f"{target['name']}：{title}" + (f'。汇报评价：{body.comment}' if body.comment else '')
        notify(connection, reviewer, target['student'], title, content)
        return ConfirmedPresentation(submissionId=submission, status=status, notified=True)


@router.post('/{id}/score', operation_id='scoreHomework')
def score_homework(id: str, body: ScoreConfirmation, request: Request, user: Identity = Depends(me)) -> ConfirmedScore:
    """确认前核对登录身份与当场指派，只有事务提交成功才返回评分回执。"""
    check_origin(request)
    with _transaction(request, user, body.reviewerId) as connection:
        return confirm_score(connection, user.id, id, body, getattr(request.app.state, 'score_notice', None),
                             getattr(request.app.state, 'score_steps', None))


@router.post('/{id}/evaluation', operation_id='evaluatePresentation', status_code=201)
def evaluate_presentation(id: str, body: PresentationEvaluation, request: Request,
                          user: Identity = Depends(me)) -> ConfirmedPresentation:
    """确认无评分细则作业的汇报评价，结论与站内通知在同一事务保存。"""
    check_origin(request)
    with _transaction(request, user, body.reviewerId) as connection:
        return confirm_presentation(connection, user.id, id, body,
                                    getattr(request.app.state, 'score_notice', None))
