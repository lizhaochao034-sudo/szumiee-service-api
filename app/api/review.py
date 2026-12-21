"""读取当轮材料并核对评分。日常审核按负责关系，现场评审按已发布的当场指派。"""

import json
from contextlib import contextmanager
from datetime import date as CalendarDate, datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
from typing import Literal
from urllib.parse import quote

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.auth import AuthRoute, Identity, auth_settings, check_origin, me, unavailable
from app.api.homework import SaveDraft, check_submission_ready
from app.api.homework_status import (
    homework_result, homework_status_values, homework_transition, normalize_homework_status,
)
from app.api.learning import SCHEMA, _lock_progress
from app.api.learning_models import ProgressError
from app.api.report_time import ReportPeriod, local_report_period
from app.core.roles import role_match_sql
from app.api.materials import Assignment, FileType, MaterialStore, material_response

router = APIRouter(
    prefix='/api/v1/ta/homework-submissions', tags=['homework-review'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 409, 422, 503)},
)


QueueStatus = Literal['review', 'scheduled']


class ReviewItem(BaseModel):
    submissionId: str
    studentId: str
    studentName: str
    courseId: str
    courseName: str
    assignmentName: str
    submittedAt: datetime
    status: QueueStatus
    batchName: str | None = None
    date: CalendarDate | None = None
    period: ReportPeriod | None = None


class CourseOption(BaseModel):
    id: str
    name: str


class ReviewQueue(BaseModel):
    reviewerId: str
    items: list[ReviewItem]
    courses: list[CourseOption]
    total: int = Field(description='当前筛选下的申请数，不随翻页改变')
    studentCount: int = Field(description='当前筛选下去重的学员数')
    allStudentCount: int = Field(description='全部可审核课程的去重学员数')


class Criterion(BaseModel):
    id: str
    name: str
    maxScore: float
    maxScoreText: str = Field(description='精确满分，按此十进制文本比较与显示')
    scoreStep: str | None = Field(description='十进制步长。仅开放确认时空值表示不限步长')
    items: list[str]


class DimensionScore(BaseModel):
    """一个后台维度只接收一个分数，考核点、满分与合计不由评审提供。"""

    model_config = ConfigDict(extra='forbid')
    key: str = Field(pattern=r'\S')
    score: Decimal = Field(ge=0, allow_inf_nan=False)


def _sum_scores(values: list[Decimal]) -> Decimal:
    """按实际整数位、小数位与可能的进位求和，避免默认十进制精度提前舍入。"""
    with localcontext() as context:
        whole = max(1, max(value.adjusted() for value in values) + 1)
        fraction = max(0, -min(value.as_tuple().exponent for value in values))
        context.prec = whole + fraction + len(str(len(values)))
        return sum(values, Decimal(0))


def _score_limits(criteria) -> dict[str, Decimal]:
    """仅以作业模板的原始数值为上限，不从页面展示值反推满分。"""
    if not criteria:
        raise HTTPException(409, '该课程暂无评分细则')
    limits = {}
    for criterion in criteria:
        key = criterion['id']
        maximum = criterion['maxScore']
        step = criterion.get('scoreStep')
        if step is not None and (not isinstance(step, Decimal) or not step.is_finite() or step <= 0):
            raise HTTPException(409, '评分步长配置异常，请核对作业模板')
        if (not key or not key.strip() or key in limits or not isinstance(maximum, Decimal)
                or not maximum.is_finite() or maximum < 0):
            raise HTTPException(409, '评分细则配置异常，请核对作业模板')
        limits[key] = maximum
    return limits


def score_totals(criteria, dimensions: list[DimensionScore]) -> tuple[Decimal, Decimal]:
    """按当次作业的全部维度复核分数，不按总分推断结论。

    Args:
        criteria: 当前事务从数据库读取的评分细则，满分保留十进制原值。
        dimensions: 每个维度的试算分数，顺序不限。

    Returns:
        实际合计和模板满分。

    Raises:
        HTTPException: 细则缺失或异常返回 409，输入维度或分值不符返回 422。
    """
    limits = _score_limits(criteria)
    scores = {row.key: row.score for row in dimensions}
    if len(scores) != len(dimensions) or scores.keys() != limits.keys():
        raise HTTPException(422, '请按评分细则填写全部维度，每项只填一次')
    if any(score > limits[key] for key, score in scores.items()):
        raise HTTPException(422, '分数不能超过该项满分')
    for criterion in criteria:
        step = criterion.get('scoreStep')
        if step is not None and Fraction(scores[criterion['id']]) % Fraction(step):
            raise HTTPException(422, f'请按该项步长 {step} 输入分数')
    return _sum_scores(list(scores.values())), _sum_scores(list(limits.values()))


class ReviewDetail(BaseModel):
    submissionId: str
    reviewerId: str
    pptName: str | None
    videoName: str | None
    repoUrl: str | None
    passBlocked: str | None
    canConfirmScore: bool = Field(description='当次评分细则、步长来源与站内通知均已就绪')
    rubricVersion: str | None = Field(description='本人当次评分细则的版本，日常审核或没有细则时为 null')
    criteria: list[Criterion] = Field(default_factory=list)


class MaterialAccess(BaseModel):
    url: str


class ReviewDecision(BaseModel):
    """经办身份只用于核对是否换号，不得代替服务端的登录身份。"""

    model_config = ConfigDict(extra='forbid')
    reviewerId: str = Field(min_length=1)
    result: Literal['pass', 'reject']
    comment: str | None = Field(default=None, max_length=500)

    def checked_comment(self) -> str | None:
        """N55：通过可留空，驳回必须提供可读原因。"""
        comment = (self.comment or '').strip()
        if self.result == 'reject' and not comment:
            raise HTTPException(422, '请填写不通过的原因')
        return comment or None


class ReviewReceipt(BaseModel):
    submissionId: str
    status: Literal['approved', 'rejected']
    notified: bool = Field(description='已在同一事务写入站内通知，不表示已读或已推送')


COMMON_SCOPE = f"""
    from {SCHEMA}.submission item
    join {SCHEMA}.account reviewer on reviewer.account_id = :reviewer
      and {role_match_sql('reviewer.roles', 'ta')}
    join {SCHEMA}.account student on student.account_id = item.student_account_id
    join {SCHEMA}.course course on course.course_id = item.course_id
    where item.submitted_at is not null and item.student_account_id <> :reviewer
      and exists (select 1 from {SCHEMA}.enrollment enrollment
                  where enrollment.account_id = item.student_account_id and enrollment.course_id = item.course_id
                    and enrollment.submission_id = item.submission_id)
"""

SCOPE = COMMON_SCOPE + f"""
      and exists (select 1 from {SCHEMA}.current_tutors tutor
                  where tutor.student_account_id = item.student_account_id and tutor.course_id = item.course_id
                    and tutor.tutor_account_id = :reviewer)
"""

ONSITE_SCOPE = COMMON_SCOPE + f"""
      and item.status in ('scheduled', 'processing', '已排期')
      and exists (select 1 from {SCHEMA}.presentation_schedule plan
                  where plan.submission_id = item.submission_id and plan.published
                    and plan.presentation_ta_account_id = :reviewer)
    and exists (select 1 from {SCHEMA}.material_review decision
                where decision.submission_id = item.submission_id and decision.result in ('pass', '通过'))
    and exists (select 1 from {SCHEMA}.member_homework work
                where work.account_id = item.student_account_id and work.course_id = item.course_id
                  and work.assignment_id = item.assignment_id and work.submission_id = item.submission_id
                  and work.publication in ('published', '已发布', 'draft', '草稿'))
    and not exists (select 1 from {SCHEMA}.presentation_result result where result.submission_id = item.submission_id)
"""


@contextmanager
def _transaction(request: Request, user: Identity, expected: str):
    """读取和写入都按当前登录身份发起，数据库异常不返回内部细节。"""
    if 'ta' not in user.menu_scopes or expected != user.id:
        raise HTTPException(403, '没有此项职务权限或登录账号已变化')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            yield connection
    except sa.exc.SQLAlchemyError:
        raise unavailable() from None


def _pending(connection, reviewer: str, submission: str, lock: bool = False, status: QueueStatus = 'review'):
    """每次取件和办理都按申请重新核对分配，日常办理不使用当场指派。"""
    scope = ONSITE_SCOPE if status == 'scheduled' else SCOPE
    clause = 'for update of item for share of reviewer' if lock else ''
    row = connection.execute(sa.text(f"""
        select item.*, course.name as course_name {scope} and item.submission_id = :submission {clause}
    """), {'reviewer': reviewer, 'submission': submission}).mappings().first()
    if not row:
        raise HTTPException(403, '不在你的负责范围')
    if normalize_homework_status(row['status']) != status:
        raise HTTPException(409, '该申请已处理')
    return row, Assignment(row['student_account_id'], row['course_id'], row['assignment_id'])


@router.get('', operation_id='readReviewQueue')
def read_queue(request: Request, user: Identity = Depends(me), status: QueueStatus = 'review',
               courseId: str | None = Query(None, min_length=1), page: int = Query(1, ge=1),
               pageSize: int = Query(20, ge=1, le=100)) -> ReviewQueue:
    """在同一快照下统计范围、筛选和分页，按申请列行、按学员去重计数。"""
    onsite = status == 'scheduled'
    scope = ONSITE_SCOPE if onsite else SCOPE
    ordering = '"date", "batchName", "submissionId"' if onsite else '"submittedAt", "submissionId"'
    plan_fields = f"""
        (select plan.batch from {SCHEMA}.presentation_schedule plan
         where plan.submission_id = item.submission_id) as "batchName",
        (select (plan.scheduled_at at time zone 'Asia/Shanghai')::date from {SCHEMA}.presentation_schedule plan
         where plan.submission_id = item.submission_id) as date,
        (select {local_report_period('plan.scheduled_at')} from {SCHEMA}.presentation_schedule plan
         where plan.submission_id = item.submission_id) as period,
    """ if onsite else ''
    with _transaction(request, user, user.id) as connection:
        result = connection.execute(sa.text(f"""
            with visible as (
                select item.submission_id as "submissionId", item.student_account_id as "studentId",
                       (student.personal).name as "studentName", item.course_id as "courseId", course.name as "courseName",
                       item.submitted_at as "submittedAt", cast(:queue_status as text) as status,
                       {plan_fields}
                       (select min(work.name) from {SCHEMA}.member_homework work
                        where work.account_id = item.student_account_id and work.course_id = item.course_id
                          and work.assignment_id = item.assignment_id and work.submission_id = item.submission_id
                       ) as "assignmentName"
                {scope} and item.status = any(:statuses)
            ), filtered as (
                select * from visible where "courseId" = coalesce(cast(:course as text), "courseId")
            ), portion as (
                select * from filtered order by {ordering} limit :size offset :offset
            ), courses as (
                select distinct "courseId" as id, "courseName" as name from visible
            )
            select count(*) as total, count(distinct "studentId") as "studentCount",
                   (select count(distinct "studentId") from visible) as "allStudentCount",
                   (select jsonb_agg(courses order by name, id) from courses) as courses,
                   (select jsonb_agg(portion order by {ordering}) from portion) as items
            from filtered
        """), {'reviewer': user.id, 'course': courseId, 'statuses': list(homework_status_values(status)),
               'queue_status': status, 'size': pageSize, 'offset': (page - 1) * pageSize}).mappings().one()
        items = result['items'] or []
        if any(not item['assignmentName'] for item in items):
            raise unavailable()
        return ReviewQueue(reviewerId=user.id, items=items, courses=result['courses'] or [], total=result['total'],
                           studentCount=result['studentCount'], allStudentCount=result['allStudentCount'])


def _repository(row) -> str | None:
    """只允许打开与保存草稿时相同规则的仓库地址。"""
    try:
        return SaveDraft.validate_repository(row['repository_url'])
    except ValueError:
        return None


def _rubric_version(reviewer: str, submission: str, assignment: str, criteria) -> str | None:
    """将页面所见的评分依据绑定到人和当次申请，保留数据库满分的原始精度。"""
    if not criteria:
        return None
    rows = [(row['id'], row['pos'], row['name'], str(row['maxScore']), row['items'], 'scoreStep' in row,
             str(row['scoreStep']) if row.get('scoreStep') is not None else None) for row in criteria]
    payload = json.dumps([reviewer, submission, assignment, rows], ensure_ascii=False, separators=(',', ':'))
    return sha256(payload.encode('utf-8')).hexdigest()


def _onsite_rubric(connection, reviewer: str, submission: str, read_steps=None):
    """在同一事务核对指派和作业模板，步长来源完整时逐维度绑定版本。"""
    rows = connection.execute(sa.text(f"""
        with eligible as (
            select item.assignment_id, item.ppt_original_name, item.video_original_name, item.repository_url
            {ONSITE_SCOPE} and item.submission_id = :submission
        )
        select eligible.*, rule.assignment_id as configured, rule.criterion_id as id, rule.pos, rule.name,
               rule.max_score as "maxScore", rule.items
        from eligible left join {SCHEMA}.grading_criterion rule using (assignment_id)
        order by rule.pos, rule.criterion_id
    """), {'reviewer': reviewer, 'submission': submission}).mappings().all()
    if not rows:
        raise HTTPException(403, '不在你的负责范围')
    item = rows[0]
    criteria = rows if item['configured'] is not None else []
    if criteria and read_steps is not None:
        steps = read_steps(connection, item['assignment_id'])
        if steps is not None and steps.keys() == {row['id'] for row in criteria}:
            criteria = [dict(row, scoreStep=steps[row['id']]) for row in criteria]
    version = _rubric_version(reviewer, submission, item['assignment_id'], criteria)
    return item, criteria, version


def check_onsite_score(connection, reviewer: str, submission: str, version: str,
                       dimensions: list[DimensionScore]) -> tuple[Decimal, Decimal]:
    """复核当前评审的当轮输入。只读试算，不替代正式保存时的加锁、复查与写入。

    Args:
        connection: 调用方已完成登录和职责核对的事务连接。
        reviewer: 从当前登录身份取得的评审编号，不接受页面指定身份。
        submission: 本次申请编号。
        version: 现场详情返回的细则版本。
        dimensions: 现场各大项得分。

    Returns:
        复核后的合计和满分，不产生通过结论。

    Raises:
        HTTPException: 本人无权办理返回 403，细则失效返回 409，分值不符返回 422。
    """
    _, criteria, current = _onsite_rubric(connection, reviewer, submission)
    if current is None or current != version:
        raise HTTPException(409, '评分细则不可用或已变化，请刷新后重新评分')
    return score_totals(criteria, dimensions)


@router.get('/{id}', operation_id='readReviewDetail')
def read_detail(id: str, request: Request, reviewerId: str = Query(min_length=1),
                user: Identity = Depends(me), status: QueueStatus = 'review') -> ReviewDetail:
    """读当次材料，现场细则按作业取自后台。点击下载时再次核对权限。"""
    with _transaction(request, user, reviewerId) as connection:
        if status == 'scheduled':
            read_steps = getattr(request.app.state, 'score_steps', None)
            row, criteria, version = _onsite_rubric(connection, user.id, id, read_steps)
            if criteria:
                _score_limits(criteria)
            enabled = bool(criteria and 'scoreStep' in criteria[0] and getattr(request.app.state, 'score_notice', None))
            display = [dict(rule, maxScoreText=format(rule['maxScore'], 'f'),
                            scoreStep=format(rule['scoreStep'], 'f') if rule.get('scoreStep') is not None else None)
                       for rule in criteria]
            return ReviewDetail(submissionId=id, reviewerId=user.id, pptName=row['ppt_original_name'],
                                videoName=row['video_original_name'], repoUrl=_repository(row),
                                passBlocked=None, criteria=display, rubricVersion=version, canConfirmScore=enabled)
        row, owner = _pending(connection, user.id, id)
        blocked = None
        try:
            check_submission_ready(connection, owner, getattr(request.app.state, 'material_store', None), row)
        except HTTPException as error:
            if error.status_code not in (409, 503):
                raise
            blocked = error.detail
        return ReviewDetail(submissionId=id, reviewerId=user.id, pptName=row['ppt_original_name'],
                            videoName=row['video_original_name'], repoUrl=_repository(row),
                            passBlocked=blocked, rubricVersion=None, canConfirmScore=False)


@router.get('/{id}/materials/{kind}', operation_id='accessReviewMaterial')
def access_material(id: str, kind: Literal['ppt', 'video', 'repo'], request: Request,
                    reviewerId: str = Query(min_length=1), user: Identity = Depends(me),
                    status: QueueStatus = 'review') -> MaterialAccess:
    """按当前负责范围返回稳定的同源下载路由或仓库地址。"""
    with _transaction(request, user, reviewerId) as connection:
        row, owner = _pending(connection, user.id, id, status=status)
        if kind == 'repo':
            url = _repository(row)
        else:
            store = getattr(request.app.state, 'material_store', None)
            if store is None:
                raise unavailable()
            key = row[f'{kind}_oss_key']
            if key and getattr(store, 'supports_authenticated_streaming', False):
                url = (f'/api/v1/ta/homework-submissions/{quote(id, safe="")}/materials/{kind}/content'
                       f'?reviewerId={quote(user.id, safe="")}&status={status}')
            else:
                url = store.download_url(owner, kind, key) if key else None
        if not url:
            raise HTTPException(409, '材料暂不可用，请刷新队列')
        return MaterialAccess(url=url)


@router.get(
    '/{id}/materials/{kind}/content', operation_id='downloadReviewMaterial',
    response_class=Response,
    responses={
        200: {
            'description': '经当前评审职责与业务状态核验后的数据库原件流',
            'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}},
        },
        404: {'model': ProgressError},
        409: {'model': ProgressError},
    },
)
def download_review_material(id: str, kind: FileType, request: Request,
                             reviewerId: str = Query(min_length=1), user: Identity = Depends(me),
                             status: QueueStatus = 'review') -> Response:
    """重新核验当前评审范围后，分块返回获准查看的当轮材料。"""
    with _transaction(request, user, reviewerId) as connection:
        row, owner = _pending(connection, user.id, id, status=status)
        key = row[f'{kind}_oss_key']
        store: MaterialStore | None = getattr(request.app.state, 'material_store', None)
        if store is None or not getattr(store, 'supports_authenticated_streaming', False) or not key:
            raise HTTPException(409, '材料暂不可用，请刷新队列')
        material = store.open(owner, kind, key)
        if material is None or material.file_name != row[f'{kind}_original_name']:
            raise HTTPException(409, '材料暂不可用，请刷新队列')
        return material_response(material)


@router.post('/{id}/review', operation_id='reviewHomework')
def review_homework(id: str, body: ReviewDecision, request: Request, user: Identity = Depends(me)) -> ReviewReceipt:
    """同一申请只能办理一次，结论、经办记录与站内通知在同一事务提交。"""
    check_origin(request)
    with _transaction(request, user, body.reviewerId) as connection:
        _, target = _pending(connection, user.id, id)
        _lock_progress(connection, target.account)
        row, owner = _pending(connection, user.id, id, lock=True)
        if target != owner:
            raise HTTPException(409, '申请已变化，请刷新队列')
        comment = body.checked_comment()
        passed = body.result == 'pass'
        if passed:
            check_submission_ready(connection, owner, getattr(request.app.state, 'material_store', None), row)
        notify = getattr(request.app.state, 'review_notice', None)
        if notify is None:
            raise HTTPException(503, '站内通知暂不可用，审核未保存')
        status = 'approved' if passed else 'rejected'
        params = dict(submission=id, reviewer=user.id, result=homework_result(row['status'], passed),
                      status=homework_transition(row['status'], status), comment=comment,
                      current_status=row['status'])
        changed = connection.execute(sa.text(f"""
            update {SCHEMA}.submission set status = :status
            where submission_id = :submission and status = :current_status
              and exists (select 1 {SCOPE} and item.submission_id = :submission)
        """), params)
        if changed.rowcount != 1:
            raise HTTPException(409, '审核范围或状态已变化')
        connection.execute(sa.text(f"""
            insert into {SCHEMA}.material_review (submission_id, reviewer_account_id, result, comment, reviewed_at)
            values (:submission, :reviewer, :result, :comment, clock_timestamp())
        """), params)
        title = '材料已通过，待排期' if passed else '材料未通过，请修改'
        message = f"{row['course_name']}：{title}" + (f'。审核意见：{comment}' if comment else '')
        notify(connection, user.id, owner.account, title, message)
        return ReviewReceipt(submissionId=id, status=status, notified=True)
