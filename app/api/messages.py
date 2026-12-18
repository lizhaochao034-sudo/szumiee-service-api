"""本人收件箱。收件状态与原消息分开维护，角色不扩大访问范围。"""

from contextlib import contextmanager
from typing import Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, check_origin, me, unavailable
from app.api.learning_models import ProgressError

router = APIRouter(
    prefix='/api/v1/me/messages', tags=['messages'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 422, 503)},
)
WRITE_ERRORS = {code: {'model': ProgressError} for code in (403, 409)}
NOT_FOUND = {404: {'model': ProgressError}}


class InboxOwner(BaseModel):
    """仅核对页面身份；存储访问始终使用登录会话中的账号。"""

    model_config = ConfigDict(extra='forbid')
    accountId: str = Field(min_length=1)


class InboxCount(InboxOwner):
    count: int = Field(ge=0, description='本人全部未删除收件中的未读数')
    total: int = Field(ge=0, description='本人未删除收件总数，不受时间和分页影响')


class InboxItem(BaseModel):
    id: str
    title: str
    summary: str
    sentAtMs: int = Field(description='送达时间，Unix 毫秒')
    unread: bool


class InboxPage(InboxCount):
    items: list[InboxItem]


class InboxDetail(InboxOwner):
    item: InboxItem
    content: str


class InboxStore(Protocol):
    """所有方法只操作本人的未删除收件，禁止调整发送历史及其他收件人。"""

    def counts(self, connection, account: str) -> InboxCount: ...
    def list_items(self, connection, account: str, start: int | None, end: int | None,
                   limit: int | None, offset: int) -> list[InboxItem]: ...
    def detail(self, connection, account: str, identifier: str) -> InboxDetail: ...
    def mark_read(self, connection, account: str, identifier: str | None) -> None: ...
    def remove(self, connection, account: str, identifier: str) -> None: ...


@contextmanager
def _access(request: Request, user: Identity, allowed: tuple[str, ...] = (), owner: str | None = None):
    """读请求使用一致快照；写请求核对来源和旧页账号并在同一事务内回读。"""
    query = request.query_params
    if any(key not in allowed or len(query.getlist(key)) != 1 for key in query):
        raise HTTPException(422, '消息参数无效')
    if request.method != 'GET':
        check_origin(request)
        if owner != user.id:
            raise HTTPException(409, '登录账号已变化，请重新读取')
    store: InboxStore | None = getattr(request.app.state, 'inbox_store', None)
    if store is None:
        raise HTTPException(503, '消息服务暂不可用')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            if request.method == 'GET':
                connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            yield store, connection
    except SQLAlchemyError:
        raise unavailable() from None


@router.get('', operation_id='readMyMessages')
def read_messages(request: Request, startMs: int | None = None, endMs: int | None = None,
                  page: int | None = Query(default=None, ge=1), pageSize: int | None = Query(default=None, ge=1),
                  user: Identity = Depends(me)) -> InboxPage:
    """按浏览器本地日历换算的左闭右开时间段读取，计数始终覆盖整个收件箱。"""
    if (startMs is None) != (endMs is None) or (startMs is not None and startMs >= endMs):
        raise HTTPException(422, '请提供完整且顺序正确的消息时间范围')
    if page is not None and pageSize is None:
        raise HTTPException(422, '请指定每页数量')
    offset = ((page or 1) - 1) * (pageSize or 0)
    with _access(request, user, ('startMs', 'endMs', 'page', 'pageSize')) as (store, connection):
        counts = store.counts(connection, user.id)
        items = [] if offset >= counts.total else store.list_items(
            connection, user.id, startMs, endMs, min(pageSize or counts.total, counts.total), offset,
        )
        return InboxPage(**counts.model_dump(), items=items)


@router.get('/unread-count', operation_id='readMyMessageCount')
def read_count(request: Request, user: Identity = Depends(me)) -> InboxCount:
    """读取首页和侧栏使用的全局计数，不取消息正文。"""
    with _access(request, user) as (store, connection):
        return store.counts(connection, user.id)


@router.get('/{id}', operation_id='readMyMessage', responses=NOT_FOUND)
def read_detail(id: str, request: Request, user: Identity = Depends(me)) -> InboxDetail:
    """只读本人详情，预取或刷新 GET 不代表打开未读消息。"""
    with _access(request, user) as (store, connection):
        return store.detail(connection, user.id, id)


@router.post('/{id}/read', operation_id='markMyMessageRead', responses=WRITE_ERRORS | NOT_FOUND)
def mark_read(id: str, request: Request, body: InboxOwner, user: Identity = Depends(me)) -> InboxDetail:
    """显式打开未读消息时标记本人收件并返回详情，读取失败则回滚。"""
    with _access(request, user, owner=body.accountId) as (store, connection):
        store.mark_read(connection, user.id, id)
        return store.detail(connection, user.id, id)


@router.post('/read-all', operation_id='markAllMyMessagesRead', responses=WRITE_ERRORS)
def mark_all(request: Request, body: InboxOwner, user: Identity = Depends(me)) -> InboxCount:
    """一次更新覆盖当时全部有效收件；不能把并发到达的未读数写死为零。"""
    with _access(request, user, owner=body.accountId) as (store, connection):
        store.mark_read(connection, user.id, None)
        return store.counts(connection, user.id)


@router.delete('/{id}', operation_id='deleteMyMessage', responses=WRITE_ERRORS | NOT_FOUND)
def remove_message(id: str, request: Request, accountId: str = Query(min_length=1),
                   user: Identity = Depends(me)) -> InboxCount:
    """同一消息可送达多个人，删除前还需核对当前页面账号。"""
    with _access(request, user, ('accountId',), accountId) as (store, connection):
        store.remove(connection, user.id, id)
        return store.counts(connection, user.id)
