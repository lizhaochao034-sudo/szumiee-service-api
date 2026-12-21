"""提供本人已正式提交的大作业历史与单轮材料。"""

from datetime import date, datetime
from decimal import Decimal
from urllib.parse import urlsplit

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel

from app.api.homework_status import normalize_homework_status
from app.api.learning import SCHEMA, current_account
from app.api.learning_models import ProgressError
from app.api.report_time import ReportPeriod, local_report_period
from app.api.materials import Assignment, MaterialStore
from app.core import accounts

router = APIRouter(
    prefix='/api/v1/me/homework-submissions', tags=['homework-history'],
    responses={401: {'model': ProgressError}, 404: {'model': ProgressError},
                503: {'model': ProgressError}},
)
STATUSES = ('review', 'approved', 'scheduled', 'passed', 'rejected')


class HomeworkHistoryItem(BaseModel):
    """仅描述一份本人已正式提交的申请。"""

    id: str
    courseId: str
    courseName: str
    assignmentId: str
    assignmentName: str
    status: str
    round: int | None
    submittedAt: datetime
    scheduledDate: date | None
    scheduledPeriod: ReportPeriod | None = None
    score: dict | None


class HomeworkHistoryPage(BaseModel):
    """返回筛选后的本人申请与总数。"""

    accountId: str
    items: list[HomeworkHistoryItem]
    total: int


class HomeworkDetailFile(BaseModel):
    """已核对归属的单个汇报材料。"""

    fileName: str
    downloadUrl: str | None


class HomeworkDetailBatch(BaseModel):
    """已发布并对学员可见的现场安排。"""

    batchName: str
    date: date
    period: ReportPeriod | None = None
    assistantName: str | None


class HomeworkDetailReport(BaseModel):
    """当轮的实际现场结论及必要的未通过原因。"""

    result: str
    reason: str | None
    reviewerName: str | None
    completedAt: datetime


class HomeworkScoreDimension(BaseModel):
    """按当轮留存的顺序展示一项原始分数。"""

    position: int
    score: str
    maxScore: str


class HomeworkDetailScore(BaseModel):
    """完整且属于当轮现场结果的成绩快照。"""

    dimensions: list[HomeworkScoreDimension]
    total: str
    maxTotal: str


class HomeworkSubmissionDetail(BaseModel):
    """描述单轮本人提交材料、公开反馈及可核验历史。"""

    accountId: str
    id: str
    courseId: str
    courseName: str
    assignmentId: str
    assignmentName: str
    status: str
    round: int | None
    submittedAt: datetime
    scheduledDate: date | None
    score: HomeworkDetailScore | None
    repoUrl: str | None
    ppt: HomeworkDetailFile | None
    video: HomeworkDetailFile | None
    reviewComment: str | None
    batch: HomeworkDetailBatch | None
    report: HomeworkDetailReport | None
    history: list[HomeworkHistoryItem]


def _status(row) -> str:
    """按当轮材料与实际现场结论映射可展示状态，不从总分推断通过。"""
    if row['report_result'] in ('pass', '通过'):
        return 'passed'
    if row['report_result'] in ('reject', '不通过'):
        return 'rejected'
    stage = normalize_homework_status(row['status'])
    if stage == 'scheduled' and row['published']:
        return 'scheduled'
    if stage == 'approved':
        return 'approved'
    if stage == 'review':
        return 'review'
    return 'rejected' if stage == 'rejected' else 'unknown'


def _safe_repository(value: str | None) -> str | None:
    """仅展示无凭据的 HTTP(S) 地址，避免旧记录渗出账号口令。"""
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme in ('http', 'https') and parsed.hostname and not parsed.username and not parsed.password else None
    except ValueError:
        return None


def _history_summaries(request: Request, connection, account_id: str, course_id: str | None,
                       assignment_id: str | None = None) -> list[HomeworkHistoryItem]:
    """先按本人、课程和作业复核完整链，再由调用方筛选分页或按轮次显示。"""
    read_chain = getattr(getattr(request.app.state, 'round_store', None), 'history', None)
    if assignment_id is not None and not callable(read_chain):
        return []
    statement = sa.text(f'''
        select item.submission_id as id, item.course_id as "courseId",
               coalesce(course.name, '') as "courseName", item.assignment_id as "assignmentId",
               coalesce(work.name, assignment.name, '') as "assignmentName", item.status,
               item.submitted_at as "submittedAt",
               (select outcome.result from {SCHEMA}.presentation_result outcome
                where outcome.submission_id=item.submission_id) as report_result,
               exists (select 1 from {SCHEMA}.presentation_schedule plan
                       where plan.submission_id=item.submission_id and plan.published) as published,
                (select (plan.scheduled_at at time zone 'Asia/Shanghai')::date
                from {SCHEMA}.presentation_schedule plan
                where plan.submission_id=item.submission_id and plan.published) as "scheduledDate",
               (select {local_report_period('plan.scheduled_at')}
                from {SCHEMA}.presentation_schedule plan
                where plan.submission_id=item.submission_id and plan.published) as "scheduledPeriod",
               (select sum(score.score) from {SCHEMA}.criterion_score score
                where score.submission_id=item.submission_id) as total,
               (select sum(score.max_score) from {SCHEMA}.criterion_score score
                where score.submission_id=item.submission_id) as maximum,
               (select count(*) from {SCHEMA}.criterion_score score
                where score.submission_id=item.submission_id) as score_count,
               (select count(*) from {SCHEMA}.presentation_result outcome
                where outcome.submission_id=item.submission_id) as report_count
        from {SCHEMA}.submission item
        left join {SCHEMA}.course course on course.course_id=item.course_id
        left join {SCHEMA}.assignment assignment on assignment.assignment_id=item.assignment_id
        left join lateral (select member.name from {SCHEMA}.member_homework member
            where member.account_id=item.student_account_id and member.course_id=item.course_id
            and member.assignment_id=item.assignment_id and member.submission_id=item.submission_id
            order by member.name limit 1) work on true
        where item.student_account_id=:account
          and (cast(:course as text) is null or item.course_id=cast(:course as text))
          and (cast(:assignment as text) is null or item.assignment_id=cast(:assignment as text))
          and item.submitted_at is not null and item.status not in ('draft','草稿')
        order by item.submitted_at desc, item.submission_id desc
    ''')
    params = {'account': account_id, 'course': course_id, 'assignment': assignment_id}
    rows = connection.execute(statement, params).mappings().all()
    rounds = {}
    if callable(read_chain):
        groups = {}
        for row in rows:
            owner = Assignment(account_id, row['courseId'], row['assignmentId'])
            groups.setdefault(owner, set()).add(row['id'])
        for owner, identifiers in groups.items():
            chain = read_chain(connection, owner, identifiers)
            if chain and len(chain) == len(identifiers) and set(chain) == identifiers:
                rounds.update({identifier: index for index, identifier in enumerate(chain, start=1)})
    summaries = []
    for row in rows:
        state = _status(row)
        score = None
        if row['report_count'] == 1 and row['score_count'] and row['total'] is not None and row['maximum'] is not None:
            score = {'total': str(row['total']), 'maxTotal': str(row['maximum'])}
        summaries.append(HomeworkHistoryItem(**{**dict(row), 'status': state,
                                                'round': rounds.get(row['id']), 'score': score}))
    if assignment_id is not None:
        return sorted(summaries, key=lambda item: item.round) if rounds else []
    return summaries


@router.get('', operation_id='readMyHomeworkHistory', response_model=HomeworkHistoryPage)
def read_history(request: Request, response: Response,
                 courseId: str | None = Query(None, min_length=1),
                 status: str | None = Query(None, min_length=1),
                 page: int = Query(1, ge=1), pageSize: int = Query(20, ge=1, le=100)):
    """分页读取本人正式提交的作业，不将草稿或其他学员记录纳入结果。

    Args:
        request: 已登录学员的请求。
        response: 用于禁止缓存敏感的本人材料索引。
        courseId: 可选课程筛选。
        status: 可选逗号分隔的正式申请状态。
        page: 从 1 开始的页码。
        pageSize: 每页数量，最多 100。

    Returns:
        按提交时间与申请编号降序排列的本人历史页。

    Raises:
        HTTPException: 未登录、筛选值无效或数据源暂不可用。
    """
    response.headers['Cache-Control'] = 'no-store'
    account_id = current_account(request)
    selected = tuple(dict.fromkeys(status.split(','))) if status is not None else ()
    if any(value not in STATUSES for value in selected):
        raise HTTPException(422, '申请状态筛选值无效')
    query = request.query_params
    if set(query) - {'courseId', 'status', 'page', 'pageSize'} or any(len(query.getlist(key)) > 1 for key in query):
        raise HTTPException(422, '申请历史查询参数无效')
    try:
        with accounts.engine_for(request.app.state.settings).connect() as connection:
            items = _history_summaries(request, connection, account_id, courseId)
        if selected:
            items = [item for item in items if item.status in selected]
        offset = (page - 1) * pageSize
        return HomeworkHistoryPage(accountId=account_id, items=items[offset:offset + pageSize], total=len(items))
    except HTTPException:
        raise
    except sa.exc.SQLAlchemyError:
        raise HTTPException(503, '服务暂不可用') from None


@router.get('/{submission_id}', operation_id='readMyHomeworkSubmission', response_model=HomeworkSubmissionDetail)
def read_submission(request: Request, response: Response, submission_id: str):
    """读取单份本人申请的材料、审核意见、公开排期与当次评分。

    Args:
        request: 已登录学员的请求。
        response: 禁止缓存材料与临时下载地址。
        submission_id: 本人提交记录编号。

    Returns:
        当前申请详细信息；未核实的历史关联不会推测或串接。

    Raises:
        HTTPException: 未登录、申请不属于本人或数据源暂不可用。
    """
    response.headers['Cache-Control'] = 'no-store'
    account_id = current_account(request)
    if request.query_params:
        raise HTTPException(422, '申请详情不接受查询参数')
    try:
        with accounts.engine_for(request.app.state.settings).connect() as connection:
            row = connection.execute(sa.text(f'''
                select item.*, coalesce(course.name, '') as course_name,
                       coalesce(work.name, assignment.name, '') as assignment_name,
                       review.result as material_result, review.comment as material_comment,
                       (select count(*) from {SCHEMA}.material_review other
                        where other.submission_id=item.submission_id) as material_count,
                       report.result as report_result,
                       case when report.result in ('reject','不通过') then report.comment end as report_reason,
                       report.completed_at, (assessor.personal).name as reviewer_name,
                       plan.batch, (plan.scheduled_at at time zone 'Asia/Shanghai')::date as scheduled_date,
                       {local_report_period('plan.scheduled_at')} as scheduled_period,
                       (assistant.personal).name as assistant_name
                from {SCHEMA}.submission item
                left join {SCHEMA}.course course on course.course_id=item.course_id
                left join {SCHEMA}.assignment assignment on assignment.assignment_id=item.assignment_id
                left join lateral (select member.name from {SCHEMA}.member_homework member
                    where member.account_id=item.student_account_id and member.course_id=item.course_id
                    and member.assignment_id=item.assignment_id and member.submission_id=item.submission_id
                    order by member.name limit 1) work on true
                left join {SCHEMA}.material_review review on review.submission_id=item.submission_id
                left join {SCHEMA}.presentation_result report on report.submission_id=item.submission_id
                left join {SCHEMA}.account assessor on assessor.account_id=report.reviewer_account_id
                left join {SCHEMA}.presentation_schedule plan on plan.submission_id=item.submission_id and plan.published
                left join {SCHEMA}.account assistant on assistant.account_id=plan.presentation_ta_account_id
                where item.submission_id=:id and item.student_account_id=:account
                  and item.submitted_at is not null and item.status not in ('draft','草稿')
            '''), {'id': submission_id, 'account': account_id}).mappings().one_or_none()
            if row is None or row['material_count'] > 1:
                raise HTTPException(404, '申请不存在')
            owner = Assignment(account_id, row['course_id'], row['assignment_id'])
            history = _history_summaries(request, connection, account_id, owner.course, owner.assignment)
            round_number = next((item.round for item in history if item.id == submission_id), None)
            if round_number is None:
                history = []
            store: MaterialStore | None = getattr(request.app.state, 'material_store', None)
            materials = {}
            for kind in ('ppt', 'video'):
                key = row[f'{kind}_oss_key']
                name = row[f'{kind}_original_name']
                valid = key and name and store and store.uploaded_name(owner, kind, key) == name
                materials[kind] = {'fileName': name, 'downloadUrl': store.download_url(owner, kind, key)} if valid else None
            report_count = connection.execute(sa.text(f'''
                select count(*) from {SCHEMA}.presentation_result where submission_id=:id
            '''), {'id': submission_id}).scalar_one()
            score_rows = connection.execute(sa.text(f'''
                select pos, criterion_id, score, max_score from {SCHEMA}.criterion_score
                where submission_id=:id order by pos, criterion_id
            '''), {'id': submission_id}).mappings().all()
            scores = None
            if report_count == 1 and score_rows:
                scores = HomeworkDetailScore(
                    dimensions=[HomeworkScoreDimension(position=r['pos'], score=str(r['score']),
                                                       maxScore=str(r['max_score'])) for r in score_rows],
                    total=str(sum((Decimal(r['score']) for r in score_rows), Decimal(0))),
                    maxTotal=str(sum((Decimal(r['max_score']) for r in score_rows), Decimal(0))),
                )
            result = row['report_result'] if report_count == 1 else None
            status_row = {'report_result': result, 'status': row['status'], 'published': row['scheduled_date'] is not None}
            return {'accountId': account_id, 'id': submission_id, 'courseId': row['course_id'], 'courseName': row['course_name'],
                    'assignmentId': row['assignment_id'], 'assignmentName': row['assignment_name'],
                    'status': _status(status_row), 'round': round_number, 'submittedAt': row['submitted_at'],
                    'scheduledDate': row['scheduled_date'], 'scheduledPeriod': row['scheduled_period'], 'score': scores,
                    'repoUrl': _safe_repository(row['repository_url']), 'ppt': materials['ppt'], 'video': materials['video'],
                    'reviewComment': row['material_comment'],
                    'batch': HomeworkDetailBatch(batchName=row['batch'], date=row['scheduled_date'],
                                                 period=row['scheduled_period'],
                                                 assistantName=row['assistant_name']) if row['scheduled_date'] else None,
                    'report': HomeworkDetailReport(result='pass' if result in ('pass','通过') else 'reject',
                                                   reason=row['report_reason'], reviewerName=row['reviewer_name'],
                                                   completedAt=row['completed_at'])
                    if result in ('pass','通过','reject','不通过') else None,
                    'history': history}
    except HTTPException:
        raise
    except sa.exc.SQLAlchemyError:
        raise HTTPException(503, '服务暂不可用') from None
