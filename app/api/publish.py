"""部长选择汇报作业及待排期申请。"""

from datetime import date as CalendarDate, datetime
from typing import Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from app.api.auth import AuthRoute, Identity, auth_settings, me, unavailable
from app.api.homework_status import homework_status_values
from app.api.learning import SCHEMA
from app.api.learning_models import ProgressError
from app.core.roles import role_match_sql

router = APIRouter(
    prefix='/api/v1/mgmt', tags=['report-publishing'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 422, 503)},
)


class ReportAssignment(BaseModel):
    id: str
    name: str
    courseName: str
    description: str | None


class AssignmentOptions(BaseModel):
    managerId: str
    items: list[ReportAssignment]


class ReportCandidate(BaseModel):
    submissionId: str
    studentId: str
    studentName: str
    approvedAt: datetime
    requiredTasksDone: bool


class CandidateList(BaseModel):
    managerId: str
    total: int
    items: list[ReportCandidate]


class BatchAssistant(BaseModel):
    id: str
    name: str


class PublishedBatch(BaseModel):
    id: str | None
    name: str
    assignmentId: str
    courseId: str
    courseName: str
    assignmentName: str
    date: CalendarDate
    period: Literal['上午', '下午'] | None = None
    studentCount: int
    assistant: BatchAssistant | None
    createdAt: datetime | None


class PublishedBatches(BaseModel):
    managerId: str
    total: int
    items: list[PublishedBatch]


def _read(request: Request, user: Identity, query: str, **params):
    """名单与职务取自同一快照，区分撤职和有权限但暂无数据。"""
    if 'department_head' not in user.menu_scopes:
        raise HTTPException(403, '没有此项职务权限')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.connect() as connection:
            result = connection.execute(sa.text(f"""
                select data.* from {SCHEMA}.account manager cross join lateral ({query}) data
                where manager.account_id = :manager
                  and {role_match_sql('manager.roles', 'department_head')}
            """), dict(manager=user.id, **params)).mappings().first()
    except sa.exc.SQLAlchemyError:
        raise unavailable() from None
    if result is None:
        raise HTTPException(403, '没有此项职务权限')
    return result


@router.get('/homework-assignments', operation_id='readReportAssignments')
def assignments(request: Request, user: Identity = Depends(me)) -> AssignmentOptions:
    """按已发布的课程分配读取作业，即使目前无人待排期也能查看说明。"""
    result = _read(request, user, f"""
        select jsonb_agg(options order by "courseName", name, id) as items from (
            select work.assignment_id as id, work.name, course.name as "courseName", work.description
            from {SCHEMA}.assignment work join {SCHEMA}.course course using (course_id)
            where exists (select 1 from {SCHEMA}.member_homework member
                          where member.course_id = work.course_id and member.assignment_id = work.assignment_id
                            and member.publication in ('published', '已发布', 'draft', '草稿'))
        ) options
    """)
    return AssignmentOptions(managerId=user.id, items=result['items'] or [])


@router.get('/homework-submissions', operation_id='readReportCandidates')
def candidates(request: Request, assignmentId: str = Query(min_length=1), user: Identity = Depends(me),
               status: Literal['approved'] = 'approved', scheduled: Literal['false'] = 'false',
               page: int = Query(1, ge=1), pageSize: int = Query(20, ge=1, le=100)) -> CandidateList:
    """只列当轮材料已通过且未发布安排的申请，当前必做完成情况仅供参考。"""
    result = _read(request, user, f"""
        with eligible as (
            select item.submission_id as "submissionId", item.student_account_id as "studentId",
                   (student.personal).name as "studentName", decision.reviewed_at as "approvedAt", item.course_id
            from {SCHEMA}.submission item
            join {SCHEMA}.account student on student.account_id = item.student_account_id
            join {SCHEMA}.material_review decision on decision.submission_id = item.submission_id
            join {SCHEMA}.assignment work on work.assignment_id = item.assignment_id and work.course_id = item.course_id
            where item.assignment_id = :assignment and item.status = any(:statuses)
              and decision.result = any(:passed_results)
              and exists (select 1 from {SCHEMA}.enrollment enrollment
                          where enrollment.account_id = item.student_account_id and enrollment.course_id = item.course_id
                            and enrollment.submission_id = item.submission_id)
              and exists (select 1 from {SCHEMA}.member_homework member
                          where member.account_id = item.student_account_id and member.course_id = item.course_id
                            and member.assignment_id = item.assignment_id
                            and member.publication in ('published', '已发布', 'draft', '草稿')
                            and member.submission_id = item.submission_id)
              and not exists (select 1 from {SCHEMA}.presentation_schedule schedule
                              where schedule.submission_id = item.submission_id and schedule.published is true)
        ), portion as (
            select * from eligible order by "approvedAt", "submissionId" limit :size offset :offset
        ), candidates as (
            select "submissionId", "studentId", "studentName", "approvedAt",
                   (select coalesce(bool_and(progress.done is true), false)
                    from {SCHEMA}.task task left join {SCHEMA}.task_progress progress
                      on progress.account_id = portion."studentId" and progress.course_id = task.course_id
                     and progress.chapter_id = task.chapter_id and progress.task_id = task.task_id
                    where task.course_id = portion.course_id and task.requirement = 'required') as "requiredTasksDone"
            from portion
        )
        select count(*) as total,
               (select jsonb_agg(candidates order by "approvedAt", "submissionId") from candidates) as items
        from eligible
    """, assignment=assignmentId, statuses=list(homework_status_values('approved')),
          passed_results=['pass', '通过'], size=pageSize, offset=(page - 1) * pageSize)
    return CandidateList(managerId=user.id, total=result['total'], items=result['items'] or [])


@router.get('/report-batches', operation_id='readPublishedBatches')
def published_batches(request: Request, user: Identity = Depends(me), courseId: str | None = Query(None, min_length=1),
                      assignmentId: str | None = Query(None, min_length=1),
                      dateFrom: CalendarDate | None = None, dateTo: CalendarDate | None = None,
                      page: int = Query(1, ge=1), pageSize: int = Query(20, ge=1, le=100)) -> PublishedBatches:
    """按汇报日读取已发布的安排。缺批次标识的旧记录分行返回，避免误合并同名批次。"""
    if dateFrom and dateTo and dateFrom > dateTo:
        raise HTTPException(422, '开始日期不能晚于结束日期')
    result = _read(request, user, f"""
        with published as (
            select nullif(trim(schedule.batch_id), '') as id, schedule.batch as name, item.submission_id,
                   item.student_account_id, item.course_id, item.assignment_id, schedule.published_at,
                   (schedule.scheduled_at at time zone 'Asia/Shanghai')::date as day,
                   case when (schedule.scheduled_at at time zone 'Asia/Shanghai')::time = time '00:00' then null
                        when (schedule.scheduled_at at time zone 'Asia/Shanghai')::time < time '12:00' then '上午'
                        else '下午' end as period,
                   schedule.presentation_ta_account_id as reviewer
            from {SCHEMA}.presentation_schedule schedule join {SCHEMA}.submission item using (submission_id)
            where schedule.published is true and item.course_id = coalesce(cast(:course as text), item.course_id)
              and item.assignment_id = coalesce(cast(:work as text), item.assignment_id)
        ), grouped as (
            select id, name, course_id, assignment_id, day, period, reviewer,
                   case when id is null then submission_id end as separate,
                   count(distinct student_account_id) as students, min(published_at) as created
            from published
            where day >= coalesce(cast(:start as date), day) and day <= coalesce(cast(:end as date), day)
            group by id, name, course_id, assignment_id, day, period, reviewer, separate
        ), portion as (
            select *, row_number() over (order by day desc, course_id, assignment_id, name, id, reviewer, separate) as pos
            from grouped order by pos limit :size offset :offset
        ), details as (
            select portion.id, portion.name, portion.course_id as "courseId", course.name as "courseName",
                   portion.assignment_id as "assignmentId",
                   work.name as "assignmentName", day as date, period, students as "studentCount", created as "createdAt",
                   case when reviewer is not null then jsonb_build_object('id', reviewer, 'name', (assistant.personal).name)
                   end as assistant, pos
            from portion left join {SCHEMA}.course course using (course_id)
            left join {SCHEMA}.assignment work using (assignment_id, course_id)
            left join {SCHEMA}.account assistant on assistant.account_id = portion.reviewer
        )
        select count(*) as total,
               (select jsonb_agg(to_jsonb(details) - 'pos' order by pos) from details) as items
        from grouped
    """, course=courseId, work=assignmentId, start=dateFrom, end=dateTo, size=pageSize, offset=(page - 1) * pageSize)
    items = result['items'] or []
    for item in items:
        if not item['courseName'] or not item['assignmentName'] or (item['assistant'] and not item['assistant']['name']):
            raise unavailable()
    return PublishedBatches(managerId=user.id, total=result['total'], items=items)
