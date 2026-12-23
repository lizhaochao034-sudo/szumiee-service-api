"""汇总部长可见的阶段学员情况，不推断尚未确认的关注规则。"""

from collections import defaultdict
from typing import Literal, Protocol

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, model_validator
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, me, unavailable
from app.api.learning_models import ProgressError

Phase = Literal['basic', 'mid', 'high', 'top']
CourseState = Literal['已完成', '在学', '未开始', '待核对']
MatrixState = Literal['completed', 'inProgress', 'notStarted', 'unknown']

router = APIRouter(
    prefix='/api/v1/mgmt/students', tags=['management-students'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 404, 422, 503)},
)
attention_router = APIRouter(
    prefix='/api/v1/mgmt', tags=['management-students'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 422, 503)},
)


class ManagementCourseAssignment(BaseModel):
    """管理范围中的一名学员与一门阶段课程的当前状态。"""

    studentId: str = Field(pattern=r'\S')
    courseId: str = Field(pattern=r'\S')
    phase: Phase | None
    state: CourseState


class ManagementStudentStore(Protocol):
    """由已核实的数据适配层提供当前培养范围内的课程记录。"""

    def assignments(self, connection, manager_id: str) -> list[ManagementCourseAssignment]: ...

    def matrix(self, connection, manager_id: str) -> list['ManagementMatrixAssignment']: ...

    def learning_progress(self, connection, manager_id: str, student_id: str) -> dict | None:
        """只返回授权学员当前选课版本的最小学习树；范围外学员返回 None。"""
        ...

    def attention(self, connection, manager_id: str) -> list['ManagementAttentionSource']:
        """仅读取部长当前名册中的显式关注状态，不推断状态。"""
        ...


class ManagementLearningTask(BaseModel):
    """部长只读学习树中的任务状态，不含本人编辑字段。"""

    taskId: str = Field(pattern=r'\S')
    taskName: str = Field(pattern=r'\S')
    requirement: Literal['required', 'optional'] | None
    done: bool


class ManagementLearningSection(BaseModel):
    """当前课程版本中的小节及其最小任务状态。"""

    sectionId: str = Field(pattern=r'\S')
    sectionName: str = Field(pattern=r'\S')
    tasks: list[ManagementLearningTask]


class ManagementLearningChapter(BaseModel):
    """学员当前版本的章节进度；锁定时不提供内部学习明细。"""

    chapterId: str = Field(pattern=r'\S')
    chapterName: str = Field(pattern=r'\S')
    locked: bool
    progressPercent: int | None = Field(ge=0, le=100)
    sections: list[ManagementLearningSection]

    @model_validator(mode='after')
    def validate_locked_content(self):
        """锁定章节隐藏进度与明细，未锁定章节必须有可展示进度。"""
        if self.locked and (self.progressPercent is not None or self.sections):
            raise ValueError('锁定章节不得包含进度或学习明细')
        if not self.locked and self.progressPercent is None:
            raise ValueError('未锁定章节必须提供进度')
        return self


class ManagementLearningCourse(BaseModel):
    """学员当前选课版本的课程及必做进度。"""

    courseId: str = Field(pattern=r'\S')
    courseName: str = Field(pattern=r'\S')
    phase: Phase | None
    progressPercent: int = Field(ge=0, le=100)
    courseCompleted: bool | None
    chapters: list[ManagementLearningChapter]


class ManagementStudentLearningProgress(BaseModel):
    """部长查看单名学员的最小只读学习树。"""

    managerId: str = Field(pattern=r'\S')
    studentId: str = Field(pattern=r'\S')
    studentName: str = Field(pattern=r'\S')
    courses: list[ManagementLearningCourse]


class MemberStateCounts(BaseModel):
    """按成员而非选课行统计的阶段状态分布。"""

    completed: int = Field(ge=0)
    inProgress: int = Field(ge=0)
    notStarted: int = Field(ge=0)
    unknown: int = Field(ge=0)


class AttentionSummary(BaseModel):
    """关注规则未确认时明确返回未知，而不伪造零人。"""

    status: Literal['thresholdPending'] = 'thresholdPending'
    count: None = Field(default=None, description='Q8 阈值未确认，关注人数未知')


class ManagementStudentOverview(BaseModel):
    """部长学生情况的去重人数、状态分布与关注规则可用性。"""

    phase: Phase | None
    memberCount: int = Field(ge=0)
    unknownPhaseMemberCount: int = Field(ge=0)
    statusCounts: MemberStateCounts
    attention: AttentionSummary


class ManagementAttentionSource(BaseModel):
    """适配层提供的关注状态、明确在学课程和更新时间。"""

    studentId: str = Field(pattern=r'\S')
    studentName: str = Field(pattern=r'\S')
    status: Literal['停滞', '偏慢', '正常', '更快'] | None
    updatedAt: AwareDatetime | None
    studyStatus: Literal['在学', '无在学课程', '待核对']
    studyingCourses: list['ManagementAttentionCourse']

    @model_validator(mode='after')
    def validate_studying_courses(self):
        """在适配器边界拒绝重复课程或与列表不一致的在学状态。"""
        course_ids = [course.courseId for course in self.studyingCourses]
        if len(course_ids) != len(set(course_ids)):
            raise ValueError('在学课程不得重复')
        if (self.studyStatus == '在学') != bool(self.studyingCourses):
            raise ValueError('在学状态必须与明确课程列表一致')
        return self


class ManagementAttentionCourse(BaseModel):
    """关注行中有明确在学依据的课程及可核对的当前章。"""

    courseId: str = Field(pattern=r'\S')
    courseName: str = Field(pattern=r'\S')
    currentChapterName: str | None = Field(default=None, pattern=r'\S')


class ManagementAttentionItem(BaseModel):
    """部长关注列表中的学员状态、在学课程和更新时间。"""

    studentId: str = Field(pattern=r'\S')
    studentName: str = Field(pattern=r'\S')
    status: Literal['停滞', '偏慢']
    updatedAt: AwareDatetime | None
    studyStatus: Literal['在学', '无在学课程', '待核对']
    studyingCourses: list[ManagementAttentionCourse]

    @model_validator(mode='after')
    def validate_studying_courses(self):
        """仅在状态为在学时允许返回课程，并拒绝重复课程。"""
        course_ids = [course.courseId for course in self.studyingCourses]
        if len(course_ids) != len(set(course_ids)):
            raise ValueError('在学课程不得重复')
        if (self.studyStatus == '在学') != bool(self.studyingCourses):
            raise ValueError('在学状态必须与明确课程列表一致')
        return self


class ManagementAttentionList(BaseModel):
    """标明部长关注列表的数据来源及尚未确认的关注规则。"""

    managerId: str = Field(pattern=r'\S')
    source: Literal['database', 'virtual'] = Field(
        description='名册来源；数据库来源不代表已具备正式关注风险状态'
    )
    thresholdStatus: Literal['thresholdPending'] = 'thresholdPending'
    count: None = Field(default=None, description='正式关注人数与阈值仍未知')
    unknownCount: int = Field(ge=0)
    truncated: bool
    items: list[ManagementAttentionItem]


class ManagementMatrixAssignment(BaseModel):
    """阶段课程矩阵中的一条学员选课状态。"""

    studentId: str = Field(pattern=r'\S')
    studentName: str = Field(pattern=r'\S')
    courseId: str = Field(pattern=r'\S')
    courseName: str = Field(pattern=r'\S')
    phase: Phase | None
    state: CourseState
    status: Literal['正常', '待核对'] = '待核对'
    duties: list[str] = Field(default_factory=list)


class ManagementMatrixCourse(BaseModel):
    """矩阵的一列课程及其阶段归属。"""

    id: str = Field(pattern=r'\S')
    name: str = Field(pattern=r'\S')
    phase: Phase | None


class ManagementMatrixCell(BaseModel):
    """矩阵单元格的互斥课程状态。"""

    courseId: str = Field(pattern=r'\S')
    state: MatrixState


class ManagementMatrixStudent(BaseModel):
    """矩阵中的一名去重学员及其课程单元格。"""

    studentId: str = Field(pattern=r'\S')
    name: str = Field(pattern=r'\S')
    status: Literal['正常', '待核对']
    duties: list[str]
    cells: list[ManagementMatrixCell]


class ManagementStudentMatrix(BaseModel):
    """部长按阶段查看的学员与课程状态矩阵。"""

    phase: Phase | None
    courses: list[ManagementMatrixCourse]
    students: list[ManagementMatrixStudent]


def _context(request: Request, user: Identity):
    """核对部长职责、唯一查询参数及已配置的名册适配器。"""
    if 'department_head' not in user.menu_scopes:
        raise HTTPException(403, '没有此项职务权限')
    params = request.query_params
    if any(key != 'phase' or len(params.getlist(key)) != 1 for key in params):
        raise HTTPException(422, '学生情况查询参数无效')

    store: ManagementStudentStore | None = getattr(request.app.state, 'management_student_store', None)
    if store is None:
        raise unavailable()
    _, engine, _, _ = auth_settings(request)
    return engine, store


def _member_state(rows: list[ManagementCourseAssignment]) -> Literal[
        'completed', 'inProgress', 'notStarted', 'unknown']:
    """将同一成员阶段内的多门课程收敛为互斥状态。"""
    states = [row.state for row in rows]
    if '待核对' in states:
        return 'unknown'
    if all(state == '已完成' for state in states):
        return 'completed'
    if all(state == '未开始' for state in states):
        return 'notStarted'
    return 'inProgress'


def _overview(rows: list[ManagementCourseAssignment], phase: Phase | None) -> ManagementStudentOverview:
    """校验来源唯一性并按成员、阶段聚合状态。"""
    seen_assignments = set()
    course_phases = {}
    unknown_phase_members = set()
    members = defaultdict(list)

    for row in rows:
        assignment = (row.studentId, row.courseId)
        if assignment in seen_assignments:
            raise unavailable()
        seen_assignments.add(assignment)
        if row.courseId in course_phases and course_phases[row.courseId] != row.phase:
            raise unavailable()
        course_phases[row.courseId] = row.phase
        if row.phase is None:
            unknown_phase_members.add(row.studentId)
        if phase is None or row.phase == phase:
            members[row.studentId].append(row)

    counts = {'completed': 0, 'inProgress': 0, 'notStarted': 0, 'unknown': 0}
    for member_rows in members.values():
        counts[_member_state(member_rows)] += 1

    return ManagementStudentOverview(
        phase=phase,
        memberCount=len(members),
        unknownPhaseMemberCount=len(unknown_phase_members) if phase is None else 0,
        statusCounts=MemberStateCounts(**counts),
        attention=AttentionSummary(),
    )


def _matrix(rows: list[ManagementMatrixAssignment], phase: Phase | None) -> ManagementStudentMatrix:
    """按课程列和学员行生成矩阵，并拒绝冲突或缺失来源。"""
    course_by_id: dict[str, ManagementMatrixCourse] = {}
    student_rows: dict[str, list[ManagementMatrixAssignment]] = defaultdict(list)
    student_names: dict[str, str] = {}
    student_status: dict[str, Literal['正常', '待核对']] = {}
    student_duties: dict[str, list[str]] = {}
    seen_assignments: set[tuple[str, str]] = set()

    for row in rows:
        assignment = (row.studentId, row.courseId)
        if assignment in seen_assignments:
            raise unavailable()
        seen_assignments.add(assignment)
        existing_course = course_by_id.get(row.courseId)
        course = ManagementMatrixCourse(id=row.courseId, name=row.courseName, phase=row.phase)
        if existing_course is not None and existing_course != course:
            raise unavailable()
        course_by_id[row.courseId] = course
        previous_name = student_names.setdefault(row.studentId, row.studentName)
        if previous_name != row.studentName:
            raise unavailable()
        previous_status = student_status.setdefault(row.studentId, row.status)
        if previous_status != row.status:
            raise unavailable()
        previous_duties = student_duties.setdefault(row.studentId, list(row.duties))
        if previous_duties != row.duties:
            raise unavailable()
        if phase is None or row.phase == phase:
            student_rows[row.studentId].append(row)

    phase_order = {None: -1, 'basic': 0, 'mid': 1, 'high': 2, 'top': 3}
    courses = sorted(
        (course for course in course_by_id.values() if phase is None or course.phase == phase),
        key=lambda course: (phase_order[course.phase], course.id),
    )
    course_ids = {course.id for course in courses}
    students = []
    for student_id in sorted(student_rows):
        cells = [ManagementMatrixCell(
            courseId=row.courseId,
            state={
                '已完成': 'completed', '在学': 'inProgress',
                '未开始': 'notStarted', '待核对': 'unknown',
            }[row.state],
        ) for row in sorted(student_rows[student_id], key=lambda item: item.courseId)
            if row.courseId in course_ids]
        students.append(ManagementMatrixStudent(
            studentId=student_id, name=student_names[student_id], cells=cells,
            status=student_status[student_id], duties=student_duties[student_id],
        ))
    return ManagementStudentMatrix(phase=phase, courses=courses, students=students)


@router.get('/overview', operation_id='readManagementStudentOverview')
def read_management_student_overview(
        request: Request, phase: Phase | None = None,
        user: Identity = Depends(me)) -> ManagementStudentOverview:
    """在部长当前授权范围内读取去重学生情况。"""
    engine, store = _context(request, user)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql('set transaction isolation level repeatable read, read only')
            source = store.assignments(connection, user.id)
            rows = [ManagementCourseAssignment.model_validate(row) for row in source]
    except (SQLAlchemyError, ValidationError, TypeError):
        raise unavailable() from None
    return _overview(rows, phase)


@attention_router.get('/attention', operation_id='readManagementAttention', response_model=ManagementAttentionList)
def read_management_attention(
        request: Request, user: Identity = Depends(me)) -> ManagementAttentionList:
    """读取当前部长名册和可核实的显式关注状态。

    正式阈值尚未确认时不推断风险状态，并将正式关注人数保留为未知。
    """
    if 'department_head' not in user.menu_scopes:
        raise HTTPException(403, '没有此项职务权限')
    if request.query_params:
        raise HTTPException(422, '关注名单不接受查询参数')

    store: ManagementStudentStore | None = getattr(request.app.state, 'management_student_store', None)
    reader = getattr(store, 'attention', None) if store is not None else None
    if not callable(reader):
        raise unavailable()
    source_kind = getattr(type(store), 'attention_source', 'virtual')
    if source_kind not in ('database', 'virtual'):
        raise unavailable()
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql('set transaction isolation level repeatable read, read only')
            source = [ManagementAttentionSource.model_validate(row)
                      for row in reader(connection, user.id)]
        student_ids = [item.studentId for item in source]
        if len(student_ids) != len(set(student_ids)):
            raise unavailable()
    except HTTPException:
        raise
    except (SQLAlchemyError, ValidationError, TypeError, ValueError):
        raise unavailable() from None
    unknown_count = sum(item.status is None for item in source)
    attention = ordered_management_attention(source)
    return ManagementAttentionList(
        managerId=user.id,
        source=source_kind,
        unknownCount=unknown_count,
        truncated=len(attention) > 6,
        items=attention[:6],
    )


def ordered_management_attention(source: list[ManagementAttentionSource]) -> list[ManagementAttentionItem]:
    """按部长关注列表既定顺序筛出可展示的停滞与偏慢学员。"""
    attention = [ManagementAttentionItem.model_validate(item.model_dump())
                 for item in source if item.status in ('停滞', '偏慢')]
    attention.sort(key=lambda item: (
        0 if item.status == '停滞' else 1,
        item.updatedAt is None,
        -item.updatedAt.timestamp() if item.updatedAt is not None else 0,
        item.studentName,
        item.studentId,
    ))
    return attention


@router.get('/matrix', operation_id='readManagementStudentMatrix')
def read_management_student_matrix(
        request: Request, phase: Phase | None = None,
        user: Identity = Depends(me)) -> ManagementStudentMatrix:
    """在部长当前授权范围内读取阶段课程矩阵。"""
    engine, store = _context(request, user)
    matrix_reader = getattr(store, 'matrix', None)
    if not callable(matrix_reader):
        raise unavailable()
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql('set transaction isolation level repeatable read, read only')
            source = matrix_reader(connection, user.id)
            rows = [ManagementMatrixAssignment.model_validate(row) for row in source]
    except (SQLAlchemyError, ValidationError, TypeError):
        raise unavailable() from None
    return _matrix(rows, phase)


@router.get('/{student_id}/learning-progress', operation_id='readManagementStudentLearningProgress',
            response_model=ManagementStudentLearningProgress)
def read_management_student_learning_progress(
        student_id: str, request: Request,
        user: Identity = Depends(me)) -> ManagementStudentLearningProgress:
    """读取部长当前名册中指定学员的最小只读学习树。"""
    engine, store = _context(request, user)
    if request.query_params:
        raise HTTPException(422, '学员学习情况不接受查询参数')
    reader = getattr(store, 'learning_progress', None)
    if not callable(reader):
        raise unavailable()

    try:
        with engine.connect() as connection:
            connection.exec_driver_sql('set transaction isolation level repeatable read, read only')
            source = reader(connection, user.id, student_id)
            if source is None:
                raise HTTPException(404, '学员不在当前管理范围')
            result = ManagementStudentLearningProgress.model_validate({**source, 'managerId': user.id})
    except HTTPException:
        raise
    except (SQLAlchemyError, ValidationError, TypeError, ValueError):
        raise unavailable() from None

    if result.studentId != student_id or not result.courses:
        raise unavailable()
    course_ids = [course.courseId for course in result.courses]
    if len(course_ids) != len(set(course_ids)):
        raise unavailable()
    for course in result.courses:
        chapter_ids = [chapter.chapterId for chapter in course.chapters]
        if len(chapter_ids) != len(set(chapter_ids)):
            raise unavailable()
        for chapter in course.chapters:
            section_ids = [section.sectionId for section in chapter.sections]
            if len(section_ids) != len(set(section_ids)):
                raise unavailable()
            for section in chapter.sections:
                task_ids = [task.taskId for task in section.tasks]
                if len(task_ids) != len(set(task_ids)):
                    raise unavailable()
    return result
