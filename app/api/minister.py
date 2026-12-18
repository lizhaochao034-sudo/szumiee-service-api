"""部长核对学员申请。仅办理初审，终审和发证由综合管理后台负责。"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
import sqlalchemy as sa

from app.api.auth import AuthRoute, Identity, auth_settings, check_origin, me, unavailable
from app.api.certification import (CourseCondition, LevelKey, _completed_courses, confirm_application,
                                   pending_applications, review_hold)
from app.api.learning import LEVELS, SCHEMA
from app.api.learning_models import ProgressError

router = APIRouter(
    prefix='/api/v1/mgmt/certification/applications', tags=['certification'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 422, 503)},
)


class ReviewCourse(BaseModel):
    id: str
    name: str | None
    submittedCompleted: bool
    completed: bool | None
    reportedAt: AwareDatetime | None


class MinisterItem(BaseModel):
    id: str
    studentId: str
    studentName: str
    level: LevelKey
    levelName: str
    submittedAt: AwareDatetime
    holdReason: str | None
    courses: list[ReviewCourse]


class MinisterQueue(BaseModel):
    managerId: str
    items: list[MinisterItem]


class ConfirmLevel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    managerId: str = Field(pattern=r'\S')
    changedCourseIds: list[str] = Field(description='页面已提示从已完成变为未完成的课程标识，按提交顺序排列')


class InitialReview(BaseModel):
    id: str
    status: Literal['pendingAdmin'] = 'pendingAdmin'
    reviewedAt: AwareDatetime


def _context(request: Request, user: Identity):
    """确认办理入口，实际任职在查询或写入事务中再次核实。"""
    if 'department_head' not in user.menu_scopes:
        raise HTTPException(403, '没有此项职务权限')
    if request.query_params:
        raise HTTPException(422, '初审接口不接收查询参数')
    store = getattr(request.app.state, 'application_store', None)
    provider = getattr(request.app.state, 'route_snapshot', None)
    if store is None or provider is None:
        raise unavailable()
    _, engine, _, _ = auth_settings(request)
    return engine, store, provider


def _student(connection, student: str, provider):
    """读取学员姓名、版本、完成记录和已有汇报时间，不要求补造免修过程。"""
    name = connection.scalar(sa.text(f'select (personal).name from {SCHEMA}.account where account_id=:student'),
                             {'student': student})
    reports = connection.execute(sa.text(f'''
        select item.course_id, max(outcome.completed_at) as reported_at
        from {SCHEMA}.submission item join {SCHEMA}.presentation_result outcome using (submission_id)
        where item.student_account_id=:student and outcome.result in ('pass','reject','通过','不通过')
        group by item.course_id
    '''), {'student': student})
    times = {row.course_id: row.reported_at for row in reports}
    return name, provider(connection, student), _completed_courses(connection, student), times


@router.get('', operation_id='readMinisterQueue')
def read_minister_queue(request: Request, user: Identity = Depends(me)) -> MinisterQueue:
    """在同一只读快照对照初审时的当前记录和提交依据，按申请顺序展示。"""
    engine, store, provider = _context(request, user)
    items = []
    students = {}
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql('set transaction isolation level repeatable read, read only')
            for item in pending_applications(connection, user.id, store):
                student = item.assignment.account_id
                if student not in students:
                    students[student] = _student(connection, student, provider)
                name, snapshot, recorded, times = students[student]
                reason = review_hold(item, snapshot, recorded)
                if student == user.id:
                    reason = '本人申请的经办安排待核对'
                courses = []
                for course in item.evidence:
                    key = course.course_id
                    current = recorded.get(key, CourseCondition(key, None, None))
                    courses.append(ReviewCourse(id=key, name=snapshot.names.get(key),
                                                submittedCompleted=course.completed, completed=current.completed,
                                                reportedAt=times.get(key)))
                items.append(MinisterItem(id=item.id, studentId=student, studentName=name or '姓名待核对',
                                          level=item.level, levelName=dict(LEVELS)[item.level],
                                          submittedAt=item.submitted_at, holdReason=reason, courses=courses))
    except sa.exc.SQLAlchemyError:
        raise unavailable() from None
    return MinisterQueue(managerId=user.id, items=items)


@router.post('/{id}/confirm', operation_id='confirmCertification', responses={409: {'model': ProgressError}})
def confirm_certification(id: str, body: ConfirmLevel, request: Request, user: Identity = Depends(me)) -> InitialReview:
    """按当前部长身份逐份办理，单条成功只转待后台终审。"""
    check_origin(request)
    if user.id != body.managerId:
        raise HTTPException(403, '登录账号已变化')
    engine, store, _ = _context(request, user)
    try:
        with engine.begin() as connection:
            reviewed = confirm_application(connection, user.id, id, store, tuple(body.changedCourseIds))
            return InitialReview(id=id, reviewedAt=reviewed)
    except sa.exc.SQLAlchemyError:
        raise unavailable() from None
