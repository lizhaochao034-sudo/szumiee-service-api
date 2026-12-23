"""按当前部长职责发布汇报安排、保存首次回执、改期和指派一名评审。"""

from contextlib import contextmanager
from datetime import date as CalendarDate, time as ClockTime
from typing import Annotated, Literal
from uuid import uuid4

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, field_validator

from app.api.auth import AuthRoute, Identity, auth_settings, check_origin, me, unavailable
from app.api.homework_status import homework_status_values, normalize_homework_status
from app.api.learning import SCHEMA, _lock_progress
from app.api.learning_models import ProgressError
from app.api.report_time import ClockTime, ReportPeriod, local_report_period, report_period
from app.api.publish import BatchAssistant, _read
from app.core.roles import role_match_sql

router = APIRouter(
    prefix='/api/v1/mgmt', tags=['report-publishing'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 404, 409, 422, 503)},
)
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _calendar_day(value):
    """发布和改期共用日期格式，禁止把数字时间戳误读成汇报日期。"""
    if not isinstance(value, str) or len(value) != 10 or value[4] != '-' or value[7] != '-':
        raise ValueError('请填写汇报日期')
    return value


ReportDay = Annotated[CalendarDate, BeforeValidator(_calendar_day)]


class PublishRequest(BaseModel):
    """由当前操作生成一次请求键，网络中断后重发原请求。"""

    model_config = ConfigDict(extra='forbid')
    managerId: Identifier
    assignmentId: Identifier
    submissionIds: list[Identifier] = Field(min_length=1)
    date: ReportDay
    period: Literal['上午', '下午'] | None = None
    batchName: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    assistantId: Identifier | None = None
    idempotencyKey: Identifier

    @field_validator('submissionIds')
    @classmethod
    def unique_ids(cls, values):
        """拒绝重复勾选，按申请编号固定加锁和重试比对顺序。"""
        if len(values) != len(set(values)):
            raise ValueError('申请重复')
        return sorted(values)


class RescheduleRequest(BaseModel):
    """部长核对日期和通知人数后才能改变现有批次。"""

    model_config = ConfigDict(extra='forbid')
    managerId: Identifier
    expectedDate: ReportDay
    expectedStudentCount: int = Field(strict=True, gt=0)
    date: ReportDay
    period: ReportPeriod | None = None


class AssignRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    managerId: Identifier
    assistantId: Identifier
    expectedAssistantId: Identifier | None


class AssistantOptions(BaseModel):
    managerId: str
    items: list[BatchAssistant]


class BatchSummary(BaseModel):
    id: str
    name: str
    date: CalendarDate
    period: ReportPeriod | None = None
    studentCount: int
    assistant: BatchAssistant | None


class AssignmentReceipt(BaseModel):
    batch: BatchSummary
    notifiedCount: int


class PublishReceipt(AssignmentReceipt):
    skipped: list[str] = Field(default_factory=list)


@router.get('/report-assistants', operation_id='readReportAssistants')
def report_assistants(request: Request, user: Identity = Depends(me)) -> AssistantOptions:
    """按当前任职读取评审选项，不要求与学员有日常负责关系。"""
    result = _read(request, user, f"""
        select jsonb_agg(options order by name, id) as items from (
            select account_id as id, (personal).name as name from {SCHEMA}.account
            where {role_match_sql('roles', 'ta')}
        ) options
    """)
    return AssistantOptions(managerId=user.id, items=result['items'] or [])


@contextmanager
def _transaction(request, user, expected):
    """检查来源、换号和任职，缺少通知接入时不写入安排。"""
    check_origin(request)
    if expected != user.id or 'department_head' not in user.menu_scopes:
        raise HTTPException(403, '没有此项职务权限或登录账号已变化')
    notify = getattr(request.app.state, 'report_notice', None)
    if notify is None:
        raise unavailable()
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            current = connection.execute(sa.text(f"""
                select 1 from {SCHEMA}.account where account_id = :manager
                    and {role_match_sql('roles', 'department_head')}
                    for share
            """), {'manager': user.id}).scalar()
            if not current:
                raise HTTPException(403, '部长职责已变化')
            yield connection, notify
    except sa.exc.SQLAlchemyError:
        raise unavailable() from None


def _lock(connection, key):
    connection.execute(sa.text('select pg_advisory_xact_lock(hashtextextended(:key, 0))'),
                       {'key': f'{SCHEMA}:report:{key}'})


def _report_day_label(day, period):
    """站内通知按与界面相同的日历和时段表述，不输出零点占位。"""
    return f'{day} {period}' if period else str(day)


def _assistant(connection, assistant_id, attendees):
    if assistant_id is None:
        return None
    name = connection.execute(sa.text(f"""
        select (personal).name from {SCHEMA}.account where account_id = :assistant
            and {role_match_sql('roles', 'ta')} for share
    """), {'assistant': assistant_id}).scalar()
    if not name or assistant_id in attendees:
        raise HTTPException(409, '该助教暂不能担任本场评审，请重新选择')
    return BatchAssistant(id=assistant_id, name=name)


def lock_report_batch(connection, batch_id: str) -> None:
    """评分与改派使用相同的事务锁。评分只锁定本人的申请，不要求同场其他人都未评分。"""
    _lock(connection, f'batch:{batch_id}')


def _batch_rows(connection, batch_id):
    """用同一把批次锁串行化追加名单、改期和改派，无法唯一判断的历史安排保持原状。"""
    lock_report_batch(connection, batch_id)
    rows = connection.execute(sa.text(f"""
        select plan.batch, (plan.scheduled_at at time zone 'Asia/Shanghai')::date as day,
               (plan.scheduled_at at time zone 'Asia/Shanghai')::time as day_time,
               {local_report_period('plan.scheduled_at')} as period,
               plan.presentation_ta_account_id as reviewer, item.student_account_id as student,
               item.assignment_id, item.status, work.name as title
        from {SCHEMA}.presentation_schedule plan join {SCHEMA}.submission item using (submission_id)
        join {SCHEMA}.assignment work using (assignment_id, course_id)
        where plan.batch_id = :batch and plan.published order by plan.submission_id for update of plan, item
    """), {'batch': batch_id}).mappings().all()
    if not rows:
        raise HTTPException(404, '未找到已发布的批次')
    if len({(row.batch, row.day, getattr(row, 'day_time', None), getattr(row, 'period', None),
             row.assignment_id, row.reviewer)
            for row in rows}) != 1:
        raise HTTPException(409, '批次安排不一致，请先核对')
    if any(normalize_homework_status(row.status) != 'scheduled' for row in rows):
        raise HTTPException(409, '批次已开始办理或已经结束')
    return rows


def _report_period(value: ClockTime | None) -> Literal['上午', '下午'] | None:
    """旧安排以零点表示尚未约定时段；其余按当日中午划分上午和下午。"""
    return report_period(value)


def _reschedule_period(first, requested: Literal['上午', '下午'] | None):
    """有已确认时段的批次必须明确提供时段；保留旧客户端更新日期时的原时段。"""
    current = first.get('period') if isinstance(first, dict) else getattr(first, 'period', None)
    if current is None:
        return requested
    if requested is not None and requested != current:
        raise HTTPException(409, '请在现有安排中单独调整时段')
    return current


def _candidates(connection, body):
    """锁定每位学员后重查当次申请，任何一项失效均不发布。"""
    params = dict(ids=body.submissionIds, assignment=body.assignmentId)
    students = connection.execute(sa.text(f"""
        select distinct student_account_id from {SCHEMA}.submission
        where submission_id = any(:ids) and assignment_id = :assignment order by student_account_id
    """), params).scalars().all()
    for student in students:
        _lock_progress(connection, student)
    rows = connection.execute(sa.text(f"""
        select item.submission_id as id, item.student_account_id as student, work.name as title
        from {SCHEMA}.submission item join {SCHEMA}.assignment work using (assignment_id, course_id)
        join {SCHEMA}.material_review decision using (submission_id)
        join {SCHEMA}.enrollment enrollment on enrollment.account_id = item.student_account_id
          and enrollment.course_id = item.course_id and enrollment.submission_id = item.submission_id
        where item.submission_id = any(:ids) and item.assignment_id = :assignment
          and item.status = any(:approved_statuses) and decision.result = any(:passed_results)
          and exists (select 1 from {SCHEMA}.member_homework member where member.account_id = item.student_account_id
                      and member.course_id = item.course_id and member.assignment_id = item.assignment_id
                      and member.submission_id = item.submission_id
                      and member.publication in ('published', '已发布', 'draft', '草稿'))
          and not exists (select 1 from {SCHEMA}.presentation_schedule plan where plan.submission_id = item.submission_id)
        order by item.submission_id for update of item for share of enrollment, decision, work
    """), {**params, 'approved_statuses': list(homework_status_values('approved')),
           'passed_results': ['pass', '通过']}).mappings().all()
    if [row.id for row in rows] != body.submissionIds or sorted(row.student for row in rows) != students:
        raise HTTPException(409, '名单已变化或存在已排期的申请，请刷新候选名单')
    return rows


@router.post('/report-batches', operation_id='publishReportBatch', status_code=201)
def publish_batch(body: PublishRequest, request: Request, user: Identity = Depends(me)) -> PublishReceipt:
    """一次发布全部申请及站内通知。同一部长以相同请求重试时返回首次回执。"""
    with _transaction(request, user, body.managerId) as (connection, notify):
        receipts = getattr(request.app.state, 'report_receipts', None)
        if receipts is None:
            raise unavailable()
        payload = body.model_dump(mode='json')
        _lock(connection, f'key:{user.id}:{body.idempotencyKey}')
        saved = receipts.find(connection, user.id, body.idempotencyKey)
        if saved:
            if saved.payload != payload:
                raise HTTPException(409, '该请求键已有其他发布内容，请核对首次安排')
            return PublishReceipt.model_validate(saved.receipt)
        _lock(connection, f'name:{body.batchName}')
        matches = connection.execute(sa.text(f"""
            select distinct batch_id from {SCHEMA}.presentation_schedule where batch = :name and published
        """), {'name': body.batchName}).scalars().all()
        if len(matches) > 1 or (matches and not matches[0]):
            raise HTTPException(409, '同名历史批次归属待核对')
        if matches:
            batch_id = matches[0]
        else:
            catalog = getattr(request.app.state, 'report_batch_store', None)
            saved = catalog.find_by_name(connection, body.batchName) if catalog is not None else None
            batch_id = saved['id'] if saved else str(uuid4())
        existing = _batch_rows(connection, batch_id) if matches else []
        reviewer = body.assistantId
        period = body.period
        if existing:
            first = existing[0]
            if first.assignment_id != body.assignmentId or first.day != body.date:
                raise HTTPException(409, '已有同名批次的作业或日期不同，请核对')
            if reviewer is not None and reviewer != first.reviewer:
                raise HTTPException(409, '请在已有安排中单独调整评审')
            reviewer = first.reviewer
            stored_period = _report_period(getattr(first, 'day_time', None))
            if stored_period is not None and period is not None and stored_period != period:
                raise HTTPException(409, '已有批次的上下午与本次选择不同，请核对')
            if stored_period is None and period is not None:
                # 旧批次未约定时段，部长首次补选时统一整个批次的时段。
                changed_slot = connection.execute(sa.text(f"""
                    update {SCHEMA}.presentation_schedule
                    set scheduled_at = (cast(:day as timestamp) + make_interval(mins => :minutes))
                                       at time zone 'Asia/Shanghai'
                    where batch_id = :batch and published
                """), {'batch': batch_id, 'day': body.date, 'minutes': 8 * 60 if period == '上午' else 14 * 60})
                if changed_slot.rowcount != len(existing):
                    raise HTTPException(409, '批次成员已变化，请刷新安排')
                for old in existing:
                    notify(connection, user.id, old.student, '汇报日期已变更',
                           f'{old.title} · {old.batch}，汇报时间补全为 {_report_day_label(body.date, period)}。评审安排不变。')
            period = stored_period or period
        rows = _candidates(connection, body)
        attendees = {row.student for row in existing}
        if attendees.intersection(row.student for row in rows):
            raise HTTPException(409, '本批次已包含所选学员')
        attendees.update(row.student for row in rows)
        assistant = _assistant(connection, reviewer, attendees)
        connection.execute(sa.text(f"""
            insert into {SCHEMA}.presentation_schedule
                (submission_id, batch_id, batch, scheduled_at, published, published_at, published_by,
                 presentation_ta_account_id)
            values (:id, :batch_id, :name, (cast(:day as timestamp) + make_interval(mins => :minutes))
                                              at time zone 'Asia/Shanghai', true,
                    clock_timestamp(), :manager, :assistant)
        """), [dict(id=row.id, batch_id=batch_id, name=body.batchName, day=body.date,
                    minutes=(8 * 60 if period == '上午' else 14 * 60) if period else 0,
                    manager=user.id, assistant=reviewer) for row in rows])
        changed = connection.execute(sa.text(f"""
            update {SCHEMA}.submission set status = case status
                    when 'approved' then 'scheduled' when 'minister_approved' then 'processing' end
            where submission_id = any(:ids) and status in ('approved', 'minister_approved')
        """), {'ids': body.submissionIds})
        if changed.rowcount != len(rows):
            raise HTTPException(409, '名单发生变化，请重新核对')
        for row in rows:
            dayText = f'{body.date} {period}' if period else body.date
            text = f'{row.title} · {body.batchName} · {dayText}。具体上下午以群内通知为准，名单由培训部确认。'
            notify(connection, user.id, row.student, '汇报安排已发布', text)
        batch = BatchSummary(id=batch_id, name=body.batchName, date=body.date,
                             period=period, studentCount=len(attendees), assistant=assistant)
        result = PublishReceipt(batch=batch, notifiedCount=len(rows))
        receipts.save(connection, user.id, body.idempotencyKey, payload, result.model_dump(mode='json'))
        return result


@router.put('/report-batches/{id}/date', operation_id='rescheduleReportBatch')
def reschedule_batch(
    id: str, body: RescheduleRequest, request: Request, user: Identity = Depends(me),
) -> AssignmentReceipt:
    """整批改期并逐人通知。重试已生效的日期不重复写入，不改变首次发布回执或当场评审。"""
    with _transaction(request, user, body.managerId) as (connection, notify):
        rows = _batch_rows(connection, id)
        first = rows[0]
        attendees = {row.student for row in rows}
        assistant = _assistant(connection, first.reviewer, attendees)
        period = _reschedule_period(first, body.period)
        batch = BatchSummary(id=id, name=first.batch, date=body.date, period=period,
                             studentCount=len(attendees), assistant=assistant)
        if first.day == body.date and (body.period is None or body.period == _report_period(first.day_time)):
            return AssignmentReceipt(batch=batch, notifiedCount=0)
        if first.day != body.expectedDate or len(attendees) != body.expectedStudentCount:
            raise HTTPException(409, '日期或人数已变更，请刷新安排后核对')
        old_clock = getattr(first, 'day_time', None)
        old_period = _report_period(old_clock)
        if old_period is not None and period == old_period:
            new_clock = old_clock
        else:
            new_clock = ClockTime(8 if period == '上午' else 14) if period else ClockTime(0)
        changed = connection.execute(sa.text(f"""
            update {SCHEMA}.presentation_schedule
            set scheduled_at = (cast(:day as timestamp) + cast(:clock as interval)) at time zone 'Asia/Shanghai'
            where batch_id = :batch and published
        """), dict(day=body.date, clock=new_clock, batch=id))
        if changed.rowcount != len(rows):
            raise HTTPException(409, '批次成员已变化，请刷新安排')
        old_label = _report_day_label(first.day, old_period)
        new_label = _report_day_label(body.date, period)
        change_text = f'汇报日期由 {old_label} 改为 {new_label}' if old_label != new_label else f'汇报时间仍为 {new_label}'
        text = f'{first.title} · {first.batch}，{change_text}。' + (
            '具体上下午以群内通知为准。' if period is None else '')
        for student in sorted(attendees):
            if period is not None:
                notify(connection, user.id, student, '汇报日期已变更',
                       f'{first.title} · {first.batch}，{change_text}。评审安排不变。')
            notify(connection, user.id, student, '汇报日期已变更', text)
        return AssignmentReceipt(batch=batch, notifiedCount=len(attendees))


@router.put('/report-batches/{id}/assistant', operation_id='assignReportAssistant')
def assign_assistant(id: str, body: AssignRequest, request: Request, user: Identity = Depends(me)) -> AssignmentReceipt:
    """只变更这场汇报的评审。重复选择同一人时不再写入或通知。"""
    with _transaction(request, user, body.managerId) as (connection, notify):
        rows = _batch_rows(connection, id)
        first = rows[0]
        attendees = {row.student for row in rows}
        assistant = _assistant(connection, body.assistantId, attendees)
        period = _report_period(getattr(first, 'day_time', None))
        batch = BatchSummary(id=id, name=first.batch, date=first.day, period=period,
                             studentCount=len(attendees), assistant=assistant)
        if first.reviewer == body.assistantId:
            return AssignmentReceipt(batch=batch, notifiedCount=0)
        if first.reviewer != body.expectedAssistantId:
            raise HTTPException(409, '评审已变更，请刷新安排后核对')
        changed = connection.execute(sa.text(f"""
            update {SCHEMA}.presentation_schedule set presentation_ta_account_id = :assistant
            where batch_id = :batch and published
        """), dict(assistant=body.assistantId, batch=id))
        if changed.rowcount != len(rows):
            raise HTTPException(409, '批次成员已变化，请刷新安排')
        for student in sorted(attendees):
            text = f'{first.title} · {first.batch} · {first.day}，评审助教为{assistant.name}。'
            notify(connection, user.id, student, '汇报评审已更新', text)
        return AssignmentReceipt(batch=batch, notifiedCount=len(attendees))
