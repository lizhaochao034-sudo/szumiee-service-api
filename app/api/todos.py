"""管理本人待办；只有显式勾选关联安排时才写入学习进度。"""

from contextlib import contextmanager
from datetime import date as CalendarDate, datetime, timedelta, timezone
from fractions import Fraction
import re
from typing import Annotated, Literal, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, check_origin, me, unavailable
from app.api.learning import CompletionBody, _lock_progress, _locked_courses, change_learning_tasks, round_half_up
from app.api.learning_models import ProgressError

router = APIRouter(
    prefix='/api/v1/me/todos', tags=['todos'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 422, 503)},
)
TodoScope = Literal['week', 'today', 'all', 'date']
WRITE_ERRORS = {code: {'model': ProgressError} for code in (403, 404, 409)}


class TaskReference(BaseModel):
    """用完整引用区分不同课程中的同名章节和任务。"""

    model_config = ConfigDict(extra='forbid', str_min_length=1, str_strip_whitespace=True)
    courseId: str = Field(pattern=r'^[^\x00]+$')
    chapterId: str = Field(pattern=r'^[^\x00]+$')
    taskId: str = Field(pattern=r'^[^\x00]+$')


class TodoTask(TaskReference):
    chapterVersion: int = Field(ge=0)
    required: bool
    locked: bool | None = Field(description='必做锁定来源缺失时为 null，不可视为可修改')


class TodoItem(BaseModel):
    id: str
    date: CalendarDate
    content: str
    version: int = Field(ge=1)
    done: bool = Field(description='普通待办独立完成位；关联项实时取本人学习进度')
    task: TodoTask | None


class DeletedTodo(BaseModel):
    id: str
    version: int = Field(ge=1)


class MyTodos(BaseModel):
    accountId: str
    today: CalendarDate
    total: int
    completed: int
    percent: int | None = Field(description='整个筛选范围内的完成百分比，无安排时为空')
    items: list[TodoItem]
    lastDeleted: DeletedTodo | None = Field(description='本人最近一次尚未撤销的删除，与筛选及分页无关')


class TodoOwner(BaseModel):
    model_config = ConfigDict(extra='forbid')
    accountId: str = Field(min_length=1, description='仅用于核对填写时的本人账号')


class TodoFields(TodoOwner):
    date: CalendarDate
    content: str | None = None

    @field_validator('date', mode='before')
    @classmethod
    def calendar_only(cls, value):
        if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
            raise ValueError('请填写有效日期')
        return value

    @field_validator('content')
    @classmethod
    def clean_text(cls, value):
        if value is not None and (not value.strip() or '\x00' in value):
            raise ValueError('请填写待办名称')
        return value.strip() if value is not None else None


class CreateTodo(TodoFields):
    requestKey: UUID
    task: TaskReference | None = None

    @model_validator(mode='after')
    def one_source(self):
        if (self.task is None) == (self.content is None):
            raise ValueError('请提供普通名称或一个学习任务')
        return self


class TodoVersion(TodoOwner):
    expectedVersion: int = Field(ge=1, strict=True)


class EditTodo(TodoFields, TodoVersion):
    """只改日期或普通待办的名称，不能以编辑代替任务勾选。"""


class CompleteTodo(TodoVersion):
    completed: bool = Field(strict=True)
    chapterVersion: int | None = Field(default=None, ge=0, strict=True)


class TodoStore(Protocol):
    """按本人、闭区间和原顺序读取未删除项；关联任务必须核实本人选课。"""

    def read(self, connection, account: str, start: CalendarDate | None, end: CalendarDate | None,
             locked: set[str] | None, identifier: str | None = None) -> list[TodoItem]: ...
    def latest(self, connection, account: str) -> DeletedTodo | None: ...
    def create(self, connection, account: str, body: CreateTodo) -> str: ...
    def change(self, connection, account: str, identifier: str, version: int,
               body: EditTodo | CompleteTodo | None) -> None: ...
    def restore(self, connection, account: str, receipt: DeletedTodo) -> None: ...


def _bounds(scope: TodoScope, selected: str | None, today: CalendarDate):
    """限定日期只能与指定日期筛选同时使用。"""
    if (scope == 'date') != (selected is not None):
        raise HTTPException(422, '日期与筛选范围不匹配')
    if selected is not None:
        try:
            target = CalendarDate.fromisoformat(selected)
        except ValueError:
            raise HTTPException(422, '日期无效') from None
        return target, target
    if scope == 'week':
        monday = today - timedelta(days=today.weekday())
        return monday, monday + timedelta(days=6)
    return (today, today) if scope == 'today' else (None, None)


def _summary(account: str, today: CalendarDate, items: list[TodoItem], page: int | None, size: int | None,
             deleted: DeletedTodo | None = None) -> MyTodos:
    """先统计筛选全集再截取当前页，首页仅取四条时也能显示全天剩余数。"""
    total = len(items)
    completed = sum(item.done for item in items)
    percent = round_half_up(Fraction(completed * 100, total)) if total else None
    if size is not None:
        start = ((page or 1) - 1) * size
        items = items[start:start + size]
    return MyTodos(accountId=account, today=today, items=items, completed=completed, total=total,
                   percent=percent, lastDeleted=deleted)


@router.get('', operation_id='readMyTodos')
def read_todos(request: Request, scope: TodoScope = 'week',
               date: Annotated[str | None, Query(pattern=r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')] = None,
               page: Annotated[int | None, Query(ge=1)] = None,
               pageSize: Annotated[int | None, Query(ge=1)] = None,
               user: Identity = Depends(me)) -> MyTodos:
    """在同一只读快照内核对本人安排、任务完成状态和等级申请的锁定范围。"""
    query = request.query_params
    if set(query) - {'scope', 'date', 'page', 'pageSize'} or any(len(query.getlist(key)) != 1 for key in query):
        raise HTTPException(422, '待办查询参数无效')
    if page is not None and pageSize is None:
        raise HTTPException(422, '请指定每页数量')
    today = datetime.now(timezone(timedelta(hours=8))).date()
    start, end = _bounds(scope, date, today)
    store: TodoStore | None = getattr(request.app.state, 'todo_store', None)
    if store is None:
        raise HTTPException(503, '待办服务暂不可用')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            locked = _locked_courses(request, connection, user.id)
            items = store.read(connection, user.id, start, end, locked)
            deleted = store.latest(connection, user.id)
    except SQLAlchemyError:
        raise unavailable() from None
    return _summary(user.id, today, items, page, pageSize, deleted)


@contextmanager
def _write(request: Request, user: Identity, body: TodoOwner | None = None):
    """与学习和等级申请按相同顺序加本人事务锁，冲突时全部回滚。"""
    check_origin(request)
    query = request.query_params
    if query and (body is not None or set(query) != {'expectedVersion'} or len(query.getlist('expectedVersion')) != 1):
        raise HTTPException(422, '待办参数无效')
    if body is not None and body.accountId != user.id:
        raise HTTPException(409, '登录账号已变化，请重新读取')
    store: TodoStore | None = getattr(request.app.state, 'todo_store', None)
    if store is None:
        raise HTTPException(503, '待办服务暂不可用')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            _lock_progress(connection, user.id)
            yield store, connection
    except SQLAlchemyError:
        raise unavailable() from None


def _item(store: TodoStore, connection, request: Request, account: str, identifier: str) -> TodoItem:
    items = store.read(connection, account, None, None, _locked_courses(request, connection, account), identifier)
    if not items:
        raise HTTPException(404, '待办不存在')
    return items[0]


@router.post('', operation_id='createMyTodo', responses=WRITE_ERRORS)
def create_todo(request: Request, body: CreateTodo, user: Identity = Depends(me)) -> TodoItem:
    """只添加本人明确确认的安排，关联任务不产生新的完成位。"""
    with _write(request, user, body) as (store, connection):
        identifier = store.create(connection, user.id, body)
        return _item(store, connection, request, user.id, identifier)


@router.put('/{id}', operation_id='updateMyTodo', responses=WRITE_ERRORS)
def edit_todo(id: str, request: Request, body: EditTodo, user: Identity = Depends(me)) -> TodoItem:
    """按安排版本更新日期或普通名称，保留顺序和完成状态。"""
    with _write(request, user, body) as (store, connection):
        store.change(connection, user.id, id, body.expectedVersion, body)
        return _item(store, connection, request, user.id, id)


@router.post('/{id}/completion', operation_id='completeMyTodo', responses=WRITE_ERRORS)
def complete_todo(id: str, request: Request, body: CompleteTodo, user: Identity = Depends(me)) -> TodoItem:
    """从本人安排解析目标，关联项复用学习页的版本、归属与锁定检查。"""
    with _write(request, user, body) as (store, connection):
        item = _item(store, connection, request, user.id, id)
        if item.version != body.expectedVersion:
            raise HTTPException(409, '待办已变化，请重新读取')
        task = item.task
        if (task is None) != (body.chapterVersion is None):
            raise HTTPException(422, '章节版本与待办类型不符')
        if task is not None:
            target = CompletionBody(completed=body.completed, expectedVersion=body.chapterVersion)
            change_learning_tasks(connection, request, user.id, task.courseId, task.chapterId, task.taskId, target)
        elif item.done != body.completed:
            store.change(connection, user.id, id, body.expectedVersion, body)
        return _item(store, connection, request, user.id, id)


@router.delete('/{id}', operation_id='deleteMyTodo', responses=WRITE_ERRORS)
def delete_todo(id: str, request: Request, expectedVersion: int = Query(ge=1),
                user: Identity = Depends(me)) -> DeletedTodo:
    """只移除本人安排，保留学习进度和可撤销的版本。"""
    with _write(request, user) as (store, connection):
        store.change(connection, user.id, id, expectedVersion, None)
        return DeletedTodo(id=id, version=expectedVersion + 1)


@router.post('/{id}/restore', operation_id='restoreMyTodo', responses=WRITE_ERRORS)
def restore_todo(id: str, request: Request, body: TodoVersion, user: Identity = Depends(me)) -> TodoItem:
    """恢复本人最近删除的安排，返回最新的关联状态。"""
    with _write(request, user, body) as (store, connection):
        store.restore(connection, user.id, DeletedTodo(id=id, version=body.expectedVersion))
        return _item(store, connection, request, user.id, id)
