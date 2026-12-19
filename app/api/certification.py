"""按本人在读的路线要求核对课程条件，并在申请时保留逐课依据。"""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Annotated, Literal, Protocol

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_serializer
import sqlalchemy as sa

from app.api.auth import AuthRoute, check_origin
from app.api.learning import ACCOUNT_COMPLETIONS, LEVELS, LEVEL_ALIASES, SCHEMA, _lock_progress, current_account
from app.api.learning_models import InvalidProgress, ProgressError
from app.core import accounts
from app.core.roles import role_match_sql

LevelKey = Literal['basic', 'mid', 'high', 'top']
APPLICATION_LEVELS = ('basic', 'mid')
router = APIRouter(prefix='/api/v1/me', tags=['certification'], route_class=AuthRoute, responses={
    401: {'model': ProgressError}, 422: {'model': InvalidProgress}, 503: {'model': ProgressError},
})


@dataclass(frozen=True)
class RouteAssignment:
    """服务端提供的当前分配，无法确认适用版本时保留空值。"""

    account_id: str
    route_id: str
    release: str | None


GuideText = Annotated[str, Field(pattern=r'\S')]


class AcceptanceMetric(BaseModel):
    """按发布顺序显示的验收指标，不参与学员资格判定。"""

    name: GuideText
    description: GuideText


class LevelGuide(BaseModel):
    """同一发布版的成文要求和出处，暂定资料明确标注。"""

    requirements: list[GuideText] = Field(min_length=1)
    source: GuideText
    metrics: list[AcceptanceMetric]
    provisional: bool = Field(strict=True)

    @classmethod
    def from_snapshot(cls, data: object) -> 'LevelGuide | None':
        """资料缺失或格式不完整时保留课程条件，留待后台核对。"""
        try:
            return cls.model_validate(data)
        except ValidationError:
            return None


@dataclass(frozen=True)
class PublishedLevel:
    """某次发布中一个等级的完整课程顺序，包含仍在使用的历史版本。"""

    route_id: str
    release: str
    level: str
    course_ids: tuple[str, ...]
    guide: LevelGuide | None = None


@dataclass(frozen=True)
class RouteSnapshot:
    """服务端核实的本人当前分配、各级要求与同版课程名称。"""

    assignments: tuple[RouteAssignment, ...]
    published: tuple[PublishedLevel, ...]
    names: dict[str, str]


@dataclass(frozen=True)
class AssignedCourses:
    """服务端已核实归属、发布版本和阶段的要求课程，不接受浏览器自报。"""

    account_id: str
    level: str
    release: str
    course_ids: tuple[str, ...]
    guide: LevelGuide | None = None

    def matches(self, account_id: str, level: str) -> bool:
        """确认本人、等级、版本和有序课程清单均有效。"""
        return bool(account_id.strip() and self.account_id == account_id and level in dict(LEVELS)
                    and self.level == level and self.release.strip() and self.course_ids
                    and all(course_id.strip() for course_id in self.course_ids)
                    and len(set(self.course_ids)) == len(self.course_ids))


def resolve_courses(account_id: str, level: str, assignments: tuple[RouteAssignment, ...],
                    published: tuple[PublishedLevel, ...]) -> AssignedCourses | None:
    """用本人唯一的当前分配查找发布时的要求课程，后续发布不改变历史分配。

    Args:
        account_id: 来自登录态的本人账号。
        level: 待查看的等级键。
        assignments: 由后台确认的当前有效分配，排除历史记录。
        published: 来自同一快照的已发布等级清单。

    Returns:
        精确匹配的有序清单。归属、切版或目录不确定时返回空值。
    """
    current = [item for item in assignments if item.account_id == account_id]
    if len(current) != 1:
        return None
    assignment = current[0]
    if not assignment.route_id.strip() or not assignment.release or not assignment.release.strip():
        return None
    matches = [item for item in published if item.route_id == assignment.route_id
               and item.release == assignment.release and item.level == level]
    if len(matches) != 1:
        return None
    result = AssignedCourses(account_id, level, assignment.release, matches[0].course_ids, matches[0].guide)
    return result if result.matches(account_id, level) else None


@dataclass(frozen=True)
class CourseCondition:
    """单门要求课的账号结论，完成位为空表示需要核对。"""

    course_id: str
    completed: bool | None
    finished_at: datetime | None


@dataclass(frozen=True)
class LevelConditions:
    """课程资格与本期开放范围分别表示，两者都不代替申请状态检查。"""

    level: str
    courses: tuple[CourseCondition, ...]

    @property
    def application_scope(self) -> bool:
        """本期只办理初阶和中阶。"""
        return self.level in APPLICATION_LEVELS

    @property
    def qualified(self) -> bool | None:
        """有明确缺口时未达标，否则空目录或缺少可靠结论时待核对。"""
        if any(course.completed is False for course in self.courses):
            return False
        if not self.courses or any(course.completed is None for course in self.courses):
            return None
        return True


def course_conditions(connection, account_id: str, level: str, assigned: AssignedCourses | None) -> LevelConditions:
    """按服务端确认的要求清单逐门核对，不用已选课程替代目录。

    Args:
        connection: 解析本人适用版本时使用的同一事务连接。
        account_id: 来自登录态的本人账号。
        level: 统一的阶段键，尚未解锁的阶段也能查看条件。
        assigned: 已核实的有序清单。无法确认在读发布版本时传入空值。

    Returns:
        保留要求顺序的逐课结论。未能确认目录时不返回课程，也不判定为达标。
    """
    if not assigned or not assigned.matches(account_id, level):
        return LevelConditions(level, ())

    return _conditions(assigned, _completed_courses(connection, account_id))


def _completed_courses(connection, account_id: str) -> dict[str, CourseCondition]:
    """在同一次读取中取得各等级共用的本人课程结论。"""
    rows = connection.execute(sa.text(ACCOUNT_COMPLETIONS), {'aid': account_id}).mappings().all()
    return {row['course_id']: CourseCondition(row['course_id'], row['account_completed'], row['account_finished_at'])
            for row in rows}


def _conditions(assigned: AssignedCourses, recorded: dict[str, CourseCondition]) -> LevelConditions:
    """保留记录缺失的要求课及其原始顺序。"""
    return LevelConditions(assigned.level, tuple(recorded.get(course_id, CourseCondition(course_id, None, None))
                                                 for course_id in assigned.course_ids))


class RequiredCourse(BaseModel):
    """本人要求课在账号中的完成记录。"""

    id: str
    name: str | None
    completed: bool | None
    finishedAt: datetime | None


class EligibilityLevel(BaseModel):
    """逐级区分课程结论与本期申请范围。"""

    id: LevelKey
    name: str
    applicationScope: bool = Field(description='本期开放申请的等级范围，不代表已可提交')
    qualified: bool | None = Field(description='仅反映课程是否达标，缺少可靠依据时为空')
    courses: list[RequiredCourse]
    guide: LevelGuide | None = Field(description='该级在读版的成文要求、出处及验收指标，来源不明时为空')


class Eligibility(BaseModel):
    """提供当前账号标识以便页面丢弃换号前的读取结果。"""

    accountId: str = Field(min_length=1)
    levels: list[EligibilityLevel]


def eligibility_snapshot(connection, account_id: str, snapshot: RouteSnapshot, level: LevelKey | None) -> Eligibility:
    """按适用版本返回本人各等级的要求与达标结论。

    Args:
        connection: 读取在读版本时使用的同一事务连接。
        account_id: 当前登录学员。
        snapshot: 与账号对应的有效分配和发布清单。
        level: 可选单级过滤，省略时读取全部等级。

    Returns:
        依次排列的等级要求。没有可用版本时保留等级并标为待核对。
    """
    levels = []
    recorded = None
    for key, name in LEVELS:
        if level and level != key:
            continue
        assigned = resolve_courses(account_id, key, snapshot.assignments, snapshot.published)
        if assigned and recorded is None:
            recorded = _completed_courses(connection, account_id)
        result = _conditions(assigned, recorded) if assigned else LevelConditions(key, ())
        courses = [RequiredCourse(id=item.course_id, name=snapshot.names.get(item.course_id),
                                  completed=item.completed, finishedAt=item.finished_at) for item in result.courses]
        levels.append(EligibilityLevel(id=key, name=name, applicationScope=result.application_scope,
                                       qualified=result.qualified, courses=courses, guide=assigned.guide if assigned else None))
    return Eligibility(accountId=account_id, levels=levels)


@router.get('/certification/eligibility', operation_id='readEligibility', response_model=Eligibility)
def read_eligibility(request: Request, response: Response, level: LevelKey | None = None) -> Eligibility:
    """读取登录学员的课程资格，未接入在读版本来源时保留待核对状态。"""
    account_id = current_account(request)
    response.headers['Cache-Control'] = 'no-store'
    if set(request.query_params) - {'level'} or len(request.query_params.getlist('level')) > 1:
        raise HTTPException(status_code=422, detail='只能指定一个等级')
    provider = getattr(request.app.state, 'route_snapshot', None)
    if provider is None:
        return eligibility_snapshot(None, account_id, RouteSnapshot((), (), {}), level)
    try:
        with accounts.engine_for(request.app.state.settings).connect() as connection:
            connection.exec_driver_sql('set transaction isolation level repeatable read, read only')
            return eligibility_snapshot(connection, account_id, provider(connection, account_id), level)
    except sa.exc.SQLAlchemyError:
        raise HTTPException(status_code=503, detail='等级条件暂不可用') from None


class ApplyLevel(BaseModel):
    """只接收页面所属账号、等级和本次操作编号，资格只能从服务端核实。"""

    model_config = ConfigDict(extra='forbid')
    accountId: str = Field(pattern=r'\S')
    level: LevelKey
    requestKey: str = Field(pattern=r'\S', max_length=128)


class LevelReceipt(BaseModel):
    """同一次申请的首次回执，后续办理进度单独读取。"""

    id: str = Field(min_length=1)
    level: LevelKey
    submittedAt: AwareDatetime
    status: Literal['pendingMinister'] = 'pendingMinister'


class CurrentApplication(BaseModel):
    """当前办理进度，无法对应明确结论时保留记录并禁止重复申请。"""

    id: str
    level: LevelKey | None
    submittedAt: AwareDatetime | None
    status: Literal['pendingMinister', 'pendingAdmin', 'granted', 'rejected', 'unknown']
    rejectionReason: str | None = Field(default=None, description='真实驳回原因，未驳回或来源未提供时为空')

    @model_serializer(mode='wrap')
    def omit_empty_reason(self, handler):
        """未驳回的既有响应保持原字段集合，只对真实退回项附带原因。"""
        data = handler(self)
        if data.get('rejectionReason') is None:
            data.pop('rejectionReason', None)
        return data


class MyApplications(BaseModel):
    """本人当前认定列表，未提供办理存储与暂无记录需分开展示。"""

    accountId: str
    available: bool
    items: list[CurrentApplication]


@dataclass(frozen=True)
class PendingApplication:
    """已提交且仍待部长初审的记录，保留当时的分配和逐课依据。"""

    id: str
    assignment: RouteAssignment
    level: LevelKey
    submitted_at: datetime
    evidence: tuple[CourseCondition, ...]


class ApplicationStore(Protocol):
    """持有本人分配与认定记录的事务适配，须与完成位读取共用连接。"""

    def locked_courses(self, connection, account_id: str) -> set[str]:
        """返回本人成功申请时记录的课程，不依赖后续发布版或完成位。"""
        ...

    def find(self, connection, account_id: str, request_key: str) -> LevelReceipt | None: ...

    def has_record(self, connection, account_id: str, level: LevelKey) -> bool: ...

    def current(self, connection, account_id: str) -> list[CurrentApplication]: ...

    def pending(self, connection, identifier: str | None = None) -> list[PendingApplication]: ...

    def forward(self, connection, identifier: str, manager_id: str) -> datetime | None: ...

    def lock_snapshot(self, connection, account_id: str) -> RouteSnapshot: ...

    def create(self, connection, body: ApplyLevel, assignment: RouteAssignment,
               evidence: tuple[CourseCondition, ...]) -> LevelReceipt: ...


class ApplicationReader(Protocol):
    """在本人只读快照中提供当前认定状态与申请锁定范围。"""

    def current(self, connection, account_id: str) -> list[CurrentApplication]: ...

    def locked_courses(self, connection, account_id: str) -> set[str] | None: ...


class AccountApplicationReader:
    """只读本人申请状态；授予汇总仅用于确认已认证，不替代单份申请状态。"""

    def current(self, connection, account_id: str) -> list[CurrentApplication]:
        """按会话账号读取认定记录，不以不认识的状态推导通过或未申请。"""
        rows = connection.execute(sa.text(f"""
            select c.certification_id as id, c.level, c.submitted_at, c.reject_reason,
               c.status, c.minister_at, c.admin_at,
                   exists (
                       select 1 from {SCHEMA}.account_certifications granted
                       where granted.account_id = c.student_id
                         and granted.level = c.level
                         and granted.granted is true
                   ) as granted
            from {SCHEMA}.certification c
            where c.student_id = :aid
            order by c.submitted_at nulls last, c.certification_id
        """), {"aid": account_id}).mappings().all()
        return [_current_application(row) for row in rows]

    def locked_courses(self, connection, account_id: str) -> set[str] | None:
        """锁定待办理申请的逐课材料；证据缺失或表不存在时返回未知。"""
        pending = connection.execute(sa.text(f"""
            select certification_id
            from {SCHEMA}.certification
            where student_id = :aid and status = 'submitted'
            order by certification_id
        """), {"aid": account_id}).scalars().all()
        if not pending:
            return set()

        evidence_query = sa.text(f"""
            select certification_id, student_id, course_id
            from {SCHEMA}.certification_application_material
            where student_id = :aid and certification_id in :ids
            order by certification_id, course_id
        """).bindparams(sa.bindparam("ids", expanding=True))
        try:
            with connection.begin_nested():
                rows = connection.execute(evidence_query, {"aid": account_id, "ids": pending}).mappings().all()
        except sa.exc.ProgrammingError as error:
            if getattr(error.orig, "sqlstate", None) != "42P01":
                raise
            return None

        recorded = {str(row["certification_id"]) for row in rows}
        if not rows or recorded != {str(identifier) for identifier in pending}:
            return None
        course_ids = [row["course_id"] for row in rows]
        if any(not isinstance(course_id, str) or not course_id.strip() for course_id in course_ids):
            return None
        return set(course_ids)


def _current_application(row: sa.RowMapping) -> CurrentApplication:
    """将数据库时间戳及办理字段映射为对外状态，不补造缺失时间。"""
    source_level = str(row["level"])
    level = LEVEL_ALIASES.get(source_level)
    status = row["status"]
    # 真实库用 passed 表示终审通过；旧隔离样本的 granted 仍保留兼容。
    if status == "passed" and row["granted"] is True:
        result = "granted"
    elif status == "granted" and row["granted"] is True:
        result = "granted"
    elif status == "rejected":
        result = "rejected"
    elif status == "minister_approved" or status == "processing":
        result = "pendingAdmin"
    elif status == "submitted" and row["minister_at"] is None:
        result = "pendingMinister"
    elif (status == "submitted" and row["minister_at"] is not None
          and row["admin_at"] is None):
        result = "pendingAdmin"
    else:
        result = "unknown"

    submitted_at = row["submitted_at"]
    return CurrentApplication(
        id=str(row["id"]),
        level=level,
        submittedAt=(datetime.fromtimestamp(int(submitted_at) / 1000, tz=timezone.utc)
                     if submitted_at is not None else None),
        status=result,
        rejectionReason=(str(row["reject_reason"]).strip() or None
                         if result == "rejected" and row.get("reject_reason") is not None else None),
    )


def apply_level(connection, account_id: str, body: ApplyLevel, store: ApplicationStore | None) -> LevelReceipt:
    """在同一事务中复核申请人、在读版本及账号完成位，创建首份待部长初审申请。

    Args:
        connection: 已开启事务的服务端连接。
        account_id: 当前登录账号。
        body: 点击申请时的账号、等级及操作编号。
        store: 已验证的申请与分配适配，须锁定本人分配和账号直至事务结束。

    Returns:
        首次成功的待初审回执，重复操作不产生额外记录。

    Raises:
        HTTPException: 账号变化、范围未开放、重复申请、资格不满足或办理条件缺失。
    """
    if body.accountId != account_id:
        raise HTTPException(409, '登录账号已变化，请重新读取等级条件')
    if body.level not in APPLICATION_LEVELS:
        raise HTTPException(403, '该等级本期仅供查看')
    if store is None:
        raise HTTPException(503, '认定申请暂不可用')
    with connection.begin_nested():
        _lock_progress(connection, account_id)
        previous = store.find(connection, account_id, body.requestKey)
        if previous:
            if previous.level != body.level:
                raise HTTPException(409, '操作编号已用于其他等级')
            return previous
        snapshot = store.lock_snapshot(connection, account_id)
        if store.has_record(connection, account_id, body.level):
            raise HTTPException(409, '已有认定记录，请重新读取申请状态')
        assigned = resolve_courses(account_id, body.level, snapshot.assignments, snapshot.published)
        result = course_conditions(connection, account_id, body.level, assigned)
        if result.qualified is not True:
            raise HTTPException(409, '课程条件未达标或待核对，请重新读取')
        assignment = next(item for item in snapshot.assignments if item.account_id == account_id)
        return store.create(connection, body, assignment, result.courses)


def _require_minister(connection, manager_id: str, *, lock: bool) -> None:
    """核实当前任职，写入时保持任职记录直到事务结束。"""
    query = f"""select 1 from {SCHEMA}.account where account_id=:manager
        and {role_match_sql('roles', 'department_head')}"""
    if lock:
        query += ' for share'
    if not connection.execute(sa.text(query), {'manager': manager_id}).scalar():
        raise HTTPException(403, '没有当前部长职务')


def pending_applications(connection, manager_id: str, store: ApplicationStore) -> list[PendingApplication]:
    """读取本期已提交且待初审的申请，提交依据不完整时保留该项供核对。

    Args:
        connection: 同一只读快照的事务连接。
        manager_id: 当前登录的经办人。
        store: 已核实的申请存储适配。

    Returns:
        按申请时间排列的待初审记录。

    Raises:
        HTTPException: 当前没有部长职责。
    """
    _require_minister(connection, manager_id, lock=False)
    return [item for item in store.pending(connection) if item.level in APPLICATION_LEVELS]


def review_hold(item: PendingApplication, snapshot: RouteSnapshot, recorded: dict[str, CourseCondition]) -> str | None:
    """供初审列表和提交时共同复核版本、逐课依据与当前完成情况。

    Args:
        item: 已提交的待初审记录。
        snapshot: 当前本人分配及要求清单。
        recorded: 本人账号的唯一课程记录。

    Returns:
        需核对时返回提示，普通达标申请返回空值。
    """
    assigned = resolve_courses(item.assignment.account_id, item.level, snapshot.assignments, snapshot.published)
    if (not assigned or item.assignment not in snapshot.assignments
            or assigned.course_ids != tuple(course.course_id for course in item.evidence)
            or any(course.completed is not True for course in item.evidence)):
        return '在读版本或提交依据待核对'
    if any(course.completed is None for course in _conditions(assigned, recorded).courses):
        return '当前课程条件待核对，原申请已保留'
    return None


def confirm_application(connection, manager_id: str, identifier: str, store: ApplicationStore,
                        changed_course_ids: tuple[str, ...] = ()) -> datetime:
    """按申请时的逐课依据初审，当前明确未完成的课程须与经办人所见一致。

    Args:
        connection: 调用方已经开启的事务连接。
        manager_id: 当前登录的经办人。
        identifier: 从本人有权查看的队列取得的申请编号。
        store: 锁定待初审记录和当前分配的事务适配。
        changed_course_ids: 经办人打开申请时已提示的变化课程，按申请原顺序排列。

    Returns:
        记录部长初审通过的时间。

    Raises:
        HTTPException: 无当前权限、本人办理、申请已变或资格依据需要核对。
    """
    with connection.begin_nested():
        _require_minister(connection, manager_id, lock=True)
        pending = store.pending(connection, identifier)
        if len(pending) != 1 or pending[0].id != identifier or pending[0].level not in APPLICATION_LEVELS:
            raise HTTPException(409, '申请已变化，请重新读取初审队列')
        item = pending[0]
        student = item.assignment.account_id
        if student == manager_id:
            raise HTTPException(403, '本人申请的经办安排待核对')
        _lock_progress(connection, student)
        snapshot = store.lock_snapshot(connection, student)
        recorded = _completed_courses(connection, student)
        reason = review_hold(item, snapshot, recorded)
        if reason:
            raise HTTPException(409, reason)
        changed = tuple(course.course_id for course in item.evidence if recorded[course.course_id].completed is False)
        if changed != changed_course_ids:
            raise HTTPException(409, '课程状态已变化，请重新核对初审队列')
        reviewed_at = store.forward(connection, identifier, manager_id)
        if reviewed_at is None:
            raise HTTPException(409, '申请已办理，请重新读取初审队列')
        return reviewed_at


def _applicant(request: Request) -> str:
    """限定本人办理接口的参数范围，不接受 URL 代传账号或办理状态。"""
    account_id = current_account(request)
    if request.query_params:
        raise HTTPException(422, '申请接口不接收查询参数')
    return account_id


class Certificate(BaseModel):
    """仅用签发方确认的证面摘要，不根据认定时间或账号资料补造。"""

    applicationId: GuideText
    level: LevelKey
    title: GuideText
    holderName: GuideText
    issuedOn: date
    number: GuideText | None


class MyCertificates(BaseModel):
    """区分来源未启用和本人暂无签发记录。"""

    accountId: GuideText
    available: bool
    items: list[Certificate]


@router.get('/certificates', operation_id='readCertificates')
def read_certificates(request: Request) -> MyCertificates:
    """只读本人已生效认定对应的签发记录，不触发后台办理。"""
    account_id = current_account(request)
    if request.query_params:
        raise HTTPException(422, '证书查询不接收查询参数')
    provider = getattr(request.app.state, 'issued_certificates', None)
    if provider is None:
        return MyCertificates(accountId=account_id, available=False, items=[])
    try:
        with accounts.engine_for(request.app.state.settings).connect() as connection:
            connection.exec_driver_sql('set transaction read only')
            return MyCertificates(accountId=account_id, available=True, items=provider(connection, account_id))
    except (sa.exc.SQLAlchemyError, ValidationError):
        raise HTTPException(503, '证书暂不可用') from None


@router.get('/certification/applications', operation_id='readApplications')
def read_applications(request: Request) -> MyApplications:
    """读取本人申请和已认证记录，未启用适配时不能据空列表判断可申请。"""
    account_id = _applicant(request)
    reader = getattr(request.app.state, 'application_reader', None)
    if not reader:
        return MyApplications(accountId=account_id, available=False, items=[])
    try:
        with accounts.engine_for(request.app.state.settings).connect() as connection:
            connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            return MyApplications(accountId=account_id, available=True, items=reader.current(connection, account_id))
    except (sa.exc.SQLAlchemyError, ValidationError, ValueError, OverflowError):
        raise HTTPException(503, '申请状态暂不可用') from None


@router.post('/certification/applications', operation_id='applyCertification',
             responses={403: {'model': ProgressError}, 409: {'model': ProgressError}})
def apply_certification(request: Request, body: ApplyLevel) -> LevelReceipt:
    """按登录身份提交本期等级申请，回执不代替当前审批状态。"""
    check_origin(request)
    account_id = _applicant(request)
    store = getattr(request.app.state, 'application_store', None)
    if not store:
        raise HTTPException(503, '认定申请暂不可用')
    try:
        with accounts.engine_for(request.app.state.settings).begin() as connection:
            return apply_level(connection, account_id, body, store)
    except sa.exc.SQLAlchemyError:
        raise HTTPException(503, '暂时无法确认提交结果，请先核对申请状态') from None
