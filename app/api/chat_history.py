"""只读本人历史会话，按来源明确给出的截止时间校验，不从显示时间推测期限。"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal, Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, me
from app.api.learning_models import ProgressError

router = APIRouter(
    prefix='/api/v1/me/chat-sessions', tags=['history'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 422, 503)},
)
Label = Annotated[str, StringConstraints(min_length=1)]
Count = Annotated[int, Field(strict=True, ge=0)]
PageNumber = Annotated[int | None, Query(ge=1)]


class ChatCounts(BaseModel):
    """全量统计与筛选后的总量分别计算，不受分页影响。"""

    total: Count
    continuable: Count
    matched: Count


class ChatItem(BaseModel):
    """列表只展示标题和统计，不夹带任何消息正文。"""

    id: Label
    title: Label
    updatedAt: AwareDatetime
    messageCount: Count
    expired: bool


class ChatPage(ChatCounts):
    """本人会话列表及当前页结果。"""

    accountId: str
    items: list[ChatItem]


class ChatHeader(BaseModel):
    """读取正文前必须能确认的标题和可继续截止时刻。"""

    title: Label
    through: AwareDatetime


class ChatMessage(BaseModel):
    """仅展示可见的消息，不包含系统指令或内部状态。"""

    role: Literal['user', 'assistant']
    text: str


class ChatDetail(BaseModel):
    """本次读取的一份会话上下文；剩余时间不作为续期凭据。"""

    accountId: str
    id: str
    title: str
    remainingMs: Count
    messages: list[ChatMessage]


class ChatStore(Protocol):
    """所有查询都必须按账号限定；列表和统计使用同一时刻。"""

    def counts(self, connection, account: str, keyword: str, now: datetime) -> ChatCounts: ...

    def summaries(self, connection, account: str, keyword: str, now: datetime,
                  limit: int, offset: int) -> list[ChatItem]: ...

    def header(self, connection, account: str, identifier: str) -> ChatHeader | None: ...

    def messages(self, connection, account: str, identifier: str) -> list[ChatMessage]: ...


@contextmanager
def _snapshot(request: Request, allowed: tuple[str, ...] = ()):
    """拒绝外部指定账号或重复参数，无法确认来源时不显示空历史。"""
    params = request.query_params
    if any(key not in allowed or len(params.getlist(key)) != 1 for key in params):
        raise HTTPException(422, '历史会话查询参数无效')
    store: ChatStore | None = getattr(request.app.state, 'chat_store', None)
    if store is None:
        raise HTTPException(503, '历史会话暂不可用')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            yield store, connection
    except (SQLAlchemyError, ValidationError):
        raise HTTPException(503, '历史会话暂不可用') from None


@router.get('', operation_id='readMyChats')
def read_chats(request: Request, q: str | None = None, page: PageNumber = None, pageSize: PageNumber = None,
               user: Identity = Depends(me)) -> ChatPage:
    """只按本人会话标题字面匹配，按显示时间倒序、同刻标识升序返回。"""
    if page is not None and pageSize is None:
        raise HTTPException(422, '请指定每页数量')
    keyword = (q or '').strip()
    offset = ((page or 1) - 1) * (pageSize or 0)
    with _snapshot(request, ('q', 'page', 'pageSize')) as (store, connection):
        now = datetime.now(timezone.utc)
        counts = store.counts(connection, user.id, keyword, now)
        items = [] if offset >= counts.matched else store.summaries(
            connection, user.id, keyword, now, min(pageSize or counts.matched, counts.matched), offset,
        )
        return ChatPage(accountId=user.id, **counts.model_dump(), items=items)


@router.get('/{id}', operation_id='readMyChat', responses={code: {'model': ProgressError} for code in (404, 410)})
def read_chat(id: str, request: Request, user: Identity = Depends(me)) -> ChatDetail:
    """按本人和会话标识重新核对截止时刻；超期时不读取任何消息。"""
    with _snapshot(request) as (store, connection):
        header = store.header(connection, user.id, id)
        if header is None:
            raise HTTPException(404, '会话不存在')
        remaining = header.through - datetime.now(timezone.utc)
        if remaining < timedelta(0):
            raise HTTPException(410, '该对话已超过 7 天，无法继续；请新建对话')
        return ChatDetail(accountId=user.id, id=id, title=header.title,
                          remainingMs=remaining // timedelta(milliseconds=1),
                          messages=store.messages(connection, user.id, id))
