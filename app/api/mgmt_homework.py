"""读取部长名册中当前已提交的大作业汇报申请。"""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, me, unavailable
from app.api.homework_status import normalize_homework_status
from app.api.learning_models import ProgressError

router = APIRouter(
    prefix='/api/v1/mgmt', tags=['management-homework'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 422, 503)},
)

_PASSED = {'pass', '通过'}
_REJECTED = {'reject', '不通过'}
_REJECTED_SUBMISSION = {'rejected', '退回', '未通过'}
_DRAFT = {'draft', '草稿'}


class ManagementHomeworkSourceRow(BaseModel):
    """包含名册归属与单条当前申请所需的只读字段。"""

    model_config = ConfigDict(extra='forbid')

    scopeStudentId: str = Field(min_length=1)
    scopeCourseId: str = Field(min_length=1)
    studentId: str = Field(min_length=1)
    studentName: str = Field(min_length=1)
    submissionId: str = Field(min_length=1)
    courseId: str = Field(min_length=1)
    courseName: str = Field(min_length=1)
    assignmentName: str = Field(min_length=1)
    submittedAt: AwareDatetime | None
    submissionStatus: str = Field(min_length=1)
    materialReviewResult: str | None
    presentationResult: str | None
    schedulePublished: bool
    reportDate: date | None
    requiredTaskCount: int = Field(ge=0)
    completedRequiredTaskCount: int = Field(ge=0)


class ManagementHomeworkCourse(BaseModel):
    """当前汇报申请中可用于本地筛选的课程。"""

    id: str
    name: str


class ManagementHomeworkPrerequisites(BaseModel):
    """只读展示等级认证使用的三项前置检查。"""

    studyTasksComplete: bool
    materialReviewPassed: bool
    presentationPassed: bool


class ManagementHomeworkItem(BaseModel):
    """表示一名学员一门课程的当前汇报申请。"""

    submissionId: str
    studentId: str
    studentName: str
    courseId: str
    courseName: str
    assignmentName: str
    currentStep: Literal[2, 3, 4]
    status: Literal['pendingInspection', 'pendingSchedule', 'pendingPresentation', 'passed']
    reportDate: date | None
    prerequisites: ManagementHomeworkPrerequisites


class ManagementHomeworkStatus(BaseModel):
    """返回部长可见的当前申请及独立于学习阶段的课程选项。"""

    managerId: str
    courses: list[ManagementHomeworkCourse]
    items: list[ManagementHomeworkItem]


def _context(request: Request, user: Identity):
    """确认部长职责、无筛选参数及已配置的只读名册适配器。"""
    if 'department_head' not in user.menu_scopes:
        raise HTTPException(403, '没有此项职务权限')
    if request.query_params:
        raise HTTPException(422, '汇报情况不接收查询参数')

    store = getattr(request.app.state, 'management_student_store', None)
    reader = getattr(store, 'homework_status', None)
    if not callable(reader):
        raise unavailable()
    _, engine, _, _ = auth_settings(request)
    return engine, reader


def _item(row: ManagementHomeworkSourceRow) -> ManagementHomeworkItem | None:
    """校验当前提交关系并映射为四步流程；已终止轮次不进入列表。"""
    if row.scopeStudentId != row.studentId or row.scopeCourseId != row.courseId:
        raise unavailable()
    if row.completedRequiredTaskCount > row.requiredTaskCount:
        raise unavailable()

    submission_status = row.submissionStatus
    if submission_status in _DRAFT:
        if row.submittedAt is None:
            return None
        raise unavailable()
    normalized_status = normalize_homework_status(submission_status)
    if normalized_status is None:
        # 全局部长名册包含早期隔离样本；未知旧状态不冒充当前申请，也不阻断真实申请。
        return None
    submission_status = normalized_status
    if row.submittedAt is None:
        raise unavailable()

    if submission_status in _REJECTED_SUBMISSION:
        if row.presentationResult in _PASSED:
            raise unavailable()
        return None
    if row.materialReviewResult in _REJECTED:
        if submission_status in {'review', '审核中'}:
            raise unavailable()
        return None
    if row.presentationResult in _REJECTED:
        return None
    if row.materialReviewResult is not None and row.materialReviewResult not in _PASSED:
        raise unavailable()
    if row.presentationResult is not None and row.presentationResult not in _PASSED:
        raise unavailable()

    if row.presentationResult in _PASSED:
        if (submission_status not in {'scheduled', '已排期', 'passed', '通过'}
                or not row.schedulePublished or row.reportDate is None):
            raise unavailable()
        status = 'passed'
        current_step = 4
    elif submission_status in {'review', '审核中'}:
        if row.materialReviewResult is not None or row.schedulePublished:
            raise unavailable()
        status = 'pendingInspection'
        current_step = 2
    elif submission_status in {'approved', '材料已通过'}:
        if row.materialReviewResult not in _PASSED or row.schedulePublished:
            raise unavailable()
        status = 'pendingSchedule'
        current_step = 3
    elif submission_status in {'scheduled', '已排期'}:
        if row.materialReviewResult not in _PASSED or not row.schedulePublished or row.reportDate is None:
            raise unavailable()
        status = 'pendingPresentation'
        current_step = 4
    else:
        raise unavailable()

    prerequisites = ManagementHomeworkPrerequisites(
        studyTasksComplete=(row.requiredTaskCount > 0
                            and row.completedRequiredTaskCount == row.requiredTaskCount),
        materialReviewPassed=row.materialReviewResult in _PASSED,
        presentationPassed=row.presentationResult in _PASSED,
    )
    return ManagementHomeworkItem(
        submissionId=row.submissionId, studentId=row.studentId, studentName=row.studentName,
        courseId=row.courseId, courseName=row.courseName, assignmentName=row.assignmentName,
        currentStep=current_step, status=status, reportDate=row.reportDate, prerequisites=prerequisites,
    )


@router.get('/homework-status', operation_id='readManagementHomeworkStatus')
def read_management_homework_status(
        request: Request, user: Identity = Depends(me)) -> ManagementHomeworkStatus:
    """在部长当前名册中读取每门课唯一的当前已提交汇报申请。"""
    engine, reader = _context(request, user)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql('set transaction isolation level repeatable read, read only')
            source = [ManagementHomeworkSourceRow.model_validate(row)
                      for row in reader(connection, user.id)]
        seen_submissions = set()
        seen_students = {}
        seen_courses = {}
        seen_students_courses = set()
        items = []
        for row in source:
            if row.submissionId in seen_submissions:
                raise unavailable()
            seen_submissions.add(row.submissionId)
            if row.studentId in seen_students and seen_students[row.studentId] != row.studentName:
                raise unavailable()
            seen_students[row.studentId] = row.studentName
            if row.courseId in seen_courses and seen_courses[row.courseId] != row.courseName:
                raise unavailable()
            seen_courses[row.courseId] = row.courseName
            item = _item(row)
            if item is not None:
                if (item.studentId, item.courseId) in seen_students_courses:
                    raise unavailable()
                seen_students_courses.add((item.studentId, item.courseId))
                items.append((row.submittedAt, item))
    except (SQLAlchemyError, ValidationError, TypeError, ValueError):
        raise unavailable() from None

    items.sort(key=lambda entry: (entry[0], entry[1].submissionId))
    result_items = [item for _, item in items]
    courses = [ManagementHomeworkCourse(id=identifier, name=name)
               for identifier, name in sorted(seen_courses.items(), key=lambda item: (item[1].casefold(), item[0]))
               if any(current.courseId == identifier for current in result_items)]
    return ManagementHomeworkStatus(managerId=user.id, courses=courses, items=result_items)
