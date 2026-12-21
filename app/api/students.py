"""助教日常学员名单、关注列表、本人负责课程的章节详情与同范围六列导出。"""

import csv
from collections import defaultdict
from contextlib import contextmanager
from datetime import date as CalendarDate, timedelta, timezone
from fractions import Fraction
from io import StringIO
from typing import Annotated, Literal, Protocol
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field, ValidationError
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, me
from app.api.learning import SCHEMA, LEVEL_ALIASES, LEVELS, course_percentage, round_half_up
from app.api.learning_models import ProgressError
from app.api.report_time import ReportPeriod
from app.api.report_time import local_report_period
from app.api.staff import RosterMember

router = APIRouter(
    prefix='/api/v1/ta', tags=['students'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 422, 503)},
)
Status = Literal['停滞', '偏慢', '正常', '更快']
Label = Annotated[str, Field(pattern=r'\S')]
PageNumber = Annotated[int | None, Query(ge=1)]
CourseFilter = Annotated[str | None, Query(pattern=r'\S')]
LEVEL_NAMES = dict(LEVELS)


class AssignedCourse(BaseModel):
    """当前助教可见的课程选项。"""

    id: Label
    name: Label


class AssignmentRow(AssignedCourse):
    """适配层先限定助教、学员和同门课程，缺少当前位置时不猜测。"""

    student_id: Label
    student_name: Label
    level: str | None
    completed: bool | None
    active: bool | None
    chapter: Label | None
    updated_at: AwareDatetime | None
    status: Status | None

    @property
    def state(self) -> Literal['已完成', '在学', '未开始', '待核对']:
        """账号逐课完成位优先，缺少依据时不由任务进度推断。"""
        if self.completed is True:
            return '已完成'
        if self.completed is None or self.active is None:
            return '待核对'
        return '在学' if self.active else '未开始'


class ChapterCounts(BaseModel):
    """按目录顺序返回每章的必做完成数及必做总数。"""

    id: Label
    name: Label
    number: Label
    done: int = Field(ge=0)
    total: int = Field(ge=0)


class StudentRow(RosterMember):
    """表格与导出共用的六列，学员标识只供打开抽屉。"""

    phase: str
    studying: str
    chapter: str
    updatedAt: AwareDatetime | None
    status: Status | None


class TutorScope(BaseModel):
    """课程选项始终来自当前助教，列表人数按筛选后、分页前计算。"""

    tutorId: str
    courseId: str | None
    courses: list[AssignedCourse]
    total: int


class TutorStudents(TutorScope):
    """本人日常负责的学员名单。"""

    items: list[StudentRow]


class AttentionStudent(RosterMember):
    """关注行只展示姓名、状态和当前范围的更新时间。"""

    status: Literal['停滞', '偏慢']
    updatedAt: AwareDatetime | None


class PublishedAssignmentCount(BaseModel):
    """所选课程当前发布的大作业及负责范围内的当期报名数。"""

    id: Label
    name: Label
    submittedCount: int = Field(ge=0)


class WorkbenchReportRow(BaseModel):
    """助教工作台仅显示汇报项目、日期、时段、姓名和阶段，不暴露长作业名。"""

    submissionId: str
    studentId: str
    studentName: str
    courseId: str
    courseName: str
    status: Literal['scheduled']
    date: CalendarDate
    period: ReportPeriod | None = None


class TutorAttention(TutorScope):
    """返回关注名单及按课程筛选的助教工作台摘要。"""

    source: Literal['database', 'virtual']
    studentCount: int = Field(ge=0)
    pendingReviewCount: int = Field(ge=0)
    pendingEvaluationCount: int = Field(ge=0)
    pendingRecognitionCount: int = Field(ge=0)
    unknownCount: int = Field(ge=0)
    items: list[AttentionStudent]
    averageProgressPercent: int | None = Field(ge=0, le=100)
    publishedAssignments: list[PublishedAssignmentCount]
    upcomingReports: list[WorkbenchReportRow] = Field(default_factory=list)


class StudentChapter(BaseModel):
    """详情只公开章节定位与进度格状态。"""

    id: str
    name: str
    number: str
    state: Literal['完成', '进行中', '未开始']


class StudentCourse(AssignedCourse):
    """课程完成与任务进度分别展示。"""

    state: Literal['已完成', '在学', '未开始', '待核对']
    progressPercent: int = Field(ge=0, le=100)
    chapters: list[StudentChapter]


class TutorStudent(BaseModel):
    """当前筛选范围内一名学员的逐课进度。"""

    tutorId: str
    courseId: str | None
    student: StudentRow
    courses: list[StudentCourse]


class StudentStore(Protocol):
    """查询先按日常负责关系和选课约束，禁止使用单场评审范围。"""

    attention_source: Literal['database', 'virtual']

    def assignments(self, connection, tutor: str, student: str | None) -> list[AssignmentRow]: ...

    def chapters(self, connection, tutor: str, student: str, course: str) -> list[ChapterCounts]: ...


def _unavailable():
    return HTTPException(503, '学员名单暂不可用')


@contextmanager
def _snapshot(request: Request, user: Identity, *, paginated: bool = False):
    """每次重读当前身份及日常关系，名单和详情在同一快照内组装。"""
    if 'ta' not in user.menu_scopes:
        raise HTTPException(403, '没有此项职务权限')
    params = request.query_params
    allowed = ('courseId', 'page', 'pageSize') if paginated else ('courseId',)
    if any(key not in allowed or len(params.getlist(key)) != 1 for key in params):
        raise HTTPException(422, '学员查询参数无效')
    store: StudentStore | None = getattr(request.app.state, 'student_store', None)
    if store is None:
        raise _unavailable()
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            yield store, connection
    except (ValidationError, SQLAlchemyError):
        raise _unavailable() from None


def _student(rows: list[AssignmentRow]) -> StudentRow:
    """多课逐一显示位置，不从第一门课猜出一个统一位置。"""
    first = rows[0]
    if len({row.id for row in rows}) != len(rows) or any(
        (row.student_id, row.student_name, row.status) != (first.student_id, first.student_name, first.status)
        for row in rows
    ):
        raise _unavailable()
    active = [row for row in rows if row.state == '在学']
    # 没有在学课程时保留刚完成课程的学习位置，避免课程完成的瞬间整行学习情况消失。
    current = active or [row for row in rows if row.state == '已完成']
    phases = dict.fromkeys(LEVEL_NAMES.get(LEVEL_ALIASES.get(row.level), '待核对') for row in current)
    chapters = [f'{row.name} · {row.chapter or "—"}' if len(current) > 1 else row.chapter or '—' for row in current]
    empty = '待核对' if any(row.state == '待核对' for row in rows) else '—'
    return StudentRow(
        id=first.student_id,
        name=first.student_name,
        phase='、'.join(phases) or empty,
        studying='、'.join(row.name for row in current) or empty,
        chapter='、'.join(chapters) or '—',
        updatedAt=max((row.updated_at for row in rows if row.updated_at), default=None),
        status=first.status,
    )


def _list(rows: list[AssignmentRow], tutor: str, course: str | None, page=None, size=None) -> TutorStudents:
    """先按所选负责课程筛选，再按学员去重和切页。"""
    options = {}
    groups = defaultdict(list)
    for row in rows:
        if options.setdefault(row.id, row.name) != row.name:
            raise _unavailable()
        if course is None or row.id == course:
            groups[row.student_id].append(row)
    start = ((page or 1) - 1) * (size or 0)
    identifiers = sorted(groups)[start:start + (size or len(groups))]
    return TutorStudents(
        tutorId=tutor,
        courseId=course,
        courses=[AssignedCourse(id=key, name=options[key]) for key in sorted(options)],
        total=len(groups),
        items=[_student(sorted(groups[key], key=lambda row: row.id)) for key in identifiers],
    )


def _student_values(student_ids: list[str]) -> tuple[str, dict[str, str]]:
    """为只读汇总建立可绑定的学员集合，避免把账号标识拼入 SQL。"""
    unique_ids = sorted(set(student_ids))
    values = ', '.join(f'(:student_{index})' for index in range(len(unique_ids)))
    params = {f'student_{index}': student_id for index, student_id in enumerate(unique_ids)}
    return values, params


def _average_course_progress(connection, course_id: str, student_ids: list[str]) -> int | None:
    """按课程必做章节均值计算每位负责学员进度，再对学员等权平均。"""
    values, params = _student_values(student_ids)
    if not params:
        return None

    rows = connection.execute(sa.text(f"""
        with roster(student_id) as (values {values}), chapter_progress as (
            select roster.student_id, chapter.chapter_id,
                   count(distinct case when task.requirement = 'required' then task.task_id end) as total,
                   count(distinct case when task.requirement = 'required' and progress.done is true
                                        then task.task_id end) as done
            from roster cross join {SCHEMA}.chapter chapter
            left join {SCHEMA}.task task
              on task.course_id = chapter.course_id and task.chapter_id = chapter.chapter_id
            left join {SCHEMA}.task_progress progress
              on cast(progress.account_id as text) = roster.student_id
             and progress.course_id = chapter.course_id
             and progress.chapter_id = chapter.chapter_id and progress.task_id = task.task_id
            where chapter.course_id = :course_id
            group by roster.student_id, chapter.chapter_id
        )
        select student_id, chapter_id, done, total
        from chapter_progress order by student_id, chapter_id
    """), {**params, 'course_id': course_id}).mappings().all()

    progress_by_student = {student_id: [] for student_id in params.values()}
    chapters_by_student = {student_id: set() for student_id in params.values()}
    for row in rows:
        student_id = str(row['student_id'])
        chapter_id = str(row['chapter_id'])
        if student_id not in progress_by_student or chapter_id in chapters_by_student[student_id]:
            raise _unavailable()
        try:
            done = int(row['done'])
            total = int(row['total'])
        except (TypeError, ValueError):
            raise _unavailable() from None
        if done < 0 or total < 0 or done > total:
            raise _unavailable()
        chapters_by_student[student_id].add(chapter_id)
        progress_by_student[student_id].append((done, total))

    percentages = [course_percentage(chapters) for chapters in progress_by_student.values()]
    average = sum(percentages, Fraction()) / len(percentages)
    return round_half_up(average)


def _published_assignment_counts(connection, course_id: str,
                                 student_ids: list[str]) -> list[PublishedAssignmentCount]:
    """读取课程当前可办理作业，并按负责学员去重统计有效当期申请。"""
    values, params = _student_values(student_ids)
    if not params:
        return []

    rows = connection.execute(sa.text(f"""
        with roster(student_id) as (values {values}), published as (
            select work.assignment_id, work.name
            from {SCHEMA}.assignment work
            where work.course_id = :course_id and exists (
                select 1 from {SCHEMA}.member_homework member
                where member.course_id = work.course_id and member.assignment_id = work.assignment_id
                  and member.publication in ('published', '已发布', 'draft', '草稿')
            )
        ), submitted as (
            select work.assignment_id, count(distinct roster.student_id) as submitted_count
            from roster
            join {SCHEMA}.member_homework work
              on cast(work.account_id as text) = roster.student_id and work.course_id = :course_id
             and work.publication in ('published', '已发布', 'draft', '草稿')
            join {SCHEMA}.submission item
              on item.submission_id = work.submission_id
             and item.student_account_id = work.account_id and item.course_id = work.course_id
             and item.assignment_id = work.assignment_id and item.submitted_at is not null
             and item.status not in ('draft', '草稿')
            join {SCHEMA}.enrollment enrollment
              on enrollment.account_id = item.student_account_id
             and enrollment.course_id = item.course_id and enrollment.submission_id = item.submission_id
            group by work.assignment_id
        )
        select published.assignment_id as id, published.name,
               coalesce(submitted.submitted_count, 0) as submitted_count
        from published left join submitted using (assignment_id)
        order by published.name, published.assignment_id
    """), {**params, 'course_id': course_id}).mappings().all()

    assignments = []
    for row in rows:
        submitted = int(row['submitted_count'])
        if submitted < 0 or submitted > len(params):
            raise _unavailable()
        assignments.append(PublishedAssignmentCount(
            id=str(row['id']), name=row['name'], submittedCount=submitted,
        ))
    if len({item.id for item in assignments}) != len(assignments):
        raise _unavailable()
    return assignments


@router.get('/attention', operation_id='readTutorAttention')
def read_attention(request: Request, courseId: CourseFilter = None, user: Identity = Depends(me)) -> TutorAttention:
    """读取负责范围、待评价汇报与选定课程的进度和报名摘要。"""
    with _snapshot(request, user) as (store, connection):
        source = getattr(store, 'attention_source', None)
        if source not in ('database', 'virtual'):
            raise _unavailable()
        roster = _list(store.assignments(connection, user.id, None), user.id, courseId)
        average = None
        assignments = []
        upcoming = []
        pending_review, pending_evaluation, pending_recognition = 0, 0, 0
        counter = getattr(type(store), 'attention_counts', None)
        if source == 'database' and callable(counter):
            pending_review, pending_evaluation, pending_recognition = store.attention_counts(connection, user.id)
        if courseId and any(course.id == courseId for course in roster.courses) and roster.items:
            student_ids = [student.id for student in roster.items]
            average = _average_course_progress(connection, courseId, student_ids)
            assignments = _published_assignment_counts(connection, courseId, student_ids)
        reader = getattr(store, 'upcoming_reports', None)
        if source == 'database' and callable(reader) and roster.items:
            upcoming = reader(connection=connection, tutor=user.id, students=[student.id for student in roster.items],
                              course=courseId)
    items = [
        AttentionStudent(id=row.id, name=row.name, status=row.status, updatedAt=row.updatedAt)
        for row in roster.items if row.status in ('停滞', '偏慢')
    ]
    return TutorAttention(
        tutorId=user.id, courseId=courseId, courses=roster.courses, source=source, studentCount=roster.total,
        pendingReviewCount=pending_review, pendingEvaluationCount=pending_evaluation,
        pendingRecognitionCount=pending_recognition,
        unknownCount=sum(row.status is None for row in roster.items), total=len(items), items=items,
        averageProgressPercent=average, publishedAssignments=assignments, upcomingReports=upcoming,
    )


@router.get('/students', operation_id='readTutorStudents')
def read_students(request: Request, courseId: CourseFilter = None, page: PageNumber = None,
                  pageSize: PageNumber = None, user: Identity = Depends(me)) -> TutorStudents:
    """读取当前助教负责的六列名单及可选课程。"""
    if page is not None and pageSize is None:
        raise HTTPException(422, '请指定每页数量')
    with _snapshot(request, user, paginated=True) as (store, connection):
        return _list(store.assignments(connection, user.id, None), user.id, courseId, page, pageSize)


def _cell(value: str) -> str:
    """让以公式符号开头的姓名、课程或章节按普通文本打开。"""
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r', '\n')) else value


def _csv(items: list[StudentRow]) -> bytes:
    """生成带 UTF-8 签名的六列文件，字段按表格顺序排列。"""
    output = StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(['姓名', '目前阶段', '在学课程', '当前章节', '最后更新时间', '状态'])
    local = timezone(timedelta(hours=8))
    for item in items:
        updated = item.updatedAt.astimezone(local).strftime('%Y-%m-%d %H:%M') if item.updatedAt else '—'
        values = [item.name, item.phase, item.studying, item.chapter, updated, item.status or '待核对']
        writer.writerow([_cell(value) for value in values])
    return output.getvalue().encode('utf-8-sig')


@router.get('/students/export', operation_id='exportTutorStudents', response_class=Response, responses={
    200: {'content': {'text/csv': {'schema': {'type': 'string', 'format': 'binary'}}},
          'headers': {'X-Roster-Owner': {'schema': {'type': 'string'}}}},
})
def export_students(request: Request, courseId: CourseFilter = None, user: Identity = Depends(me)) -> Response:
    """重新核对日常范围，导出当前筛选的全部学员，不接受旧名单或分页。"""
    with _snapshot(request, user) as (store, connection):
        result = _list(store.assignments(connection, user.id, None), user.id, courseId)
    return Response(_csv(result.items), media_type='text/csv', headers={
        'Content-Disposition': 'attachment; filename="students.csv"',
        'X-Roster-Owner': quote(user.id, safe=''),
    })


def _course(row: AssignmentRow, counts: list[ChapterCounts]) -> StudentCourse:
    """按本人学习页的必做口径计算逐课进度。"""
    if len({chapter.id for chapter in counts}) != len(counts) or any(item.done > item.total for item in counts):
        raise _unavailable()
    chapters = [StudentChapter(
        id=item.id, name=item.name, number=item.number,
        state='完成' if item.total and item.done == item.total else '进行中' if item.done else '未开始',
    ) for item in counts]
    return StudentCourse(
        id=row.id, name=row.name, state=row.state, chapters=chapters,
        progressPercent=round_half_up(course_percentage((item.done, item.total) for item in counts)),
    )


@router.get('/students/{id}', operation_id='readTutorStudent', responses={404: {'model': ProgressError}})
def read_student(id: str, request: Request, courseId: CourseFilter = None,
                 user: Identity = Depends(me)) -> TutorStudent:
    """只展开此学员当前授权的课程，失去分配后旧链接不可读取。"""
    with _snapshot(request, user) as (store, connection):
        rows = [row for row in store.assignments(connection, user.id, id)
                if row.student_id == id and (courseId is None or row.id == courseId)]
        if not rows:
            raise HTTPException(404, '学员不在当前负责范围')
        rows.sort(key=lambda row: row.id)
        return TutorStudent(
            tutorId=user.id,
            courseId=courseId,
            student=_student(rows),
            courses=[_course(row, store.chapters(connection, user.id, id, row.id)) for row in rows],
        )
