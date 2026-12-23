"""助教给日常负责的学员发送站内学习提醒，保留首次回执和同日防重记录。"""

from datetime import datetime, timedelta, timezone
from time import time_ns
from typing import Protocol
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, check_origin, me
from app.api.learning_models import ProgressError
from app.api.students import Label

router = APIRouter(
    prefix='/api/v1/ta/students', tags=['students'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 404, 409, 422, 503)},
)


class ReminderRequest(BaseModel):
    """页面提供核对身份、当前课程与一次确认对应的请求键，不允许指定其他发件人。"""

    model_config = ConfigDict(extra='forbid')
    tutorId: Label
    courseId: Label | None = None
    requestKey: UUID
    content: Label

    @field_validator('content')
    @classmethod
    def clean_content(cls, value: str) -> str:
        """实际发送和重试核对使用相同的纯文本。"""
        if not value.strip() or '\x00' in value:
            raise ValueError('提醒内容无效')
        return value.strip()


class ReminderReceipt(BaseModel):
    """回执与收件箱对应同一消息；删除收件副本不改变回执。"""

    tutorId: Label
    studentId: Label
    courseId: Label | None
    requestKey: UUID
    messageId: Label
    sentAtMs: int = Field(ge=0)

    @property
    def sent_day(self):
        """按上海自然日防重，不依赖浏览器或数据库的本地时区。"""
        return datetime.fromtimestamp(self.sentAtMs // 1000, tz=timezone(timedelta(hours=8))).date()


class ReminderStore(Protocol):
    """所有读写须共用事务；占位须同时保证发件人请求键和收件人日期唯一。"""

    def lock_recipient(self, connection, tutor: str, student: str, course: str | None) -> bool: ...

    def reserve(self, connection, receipt: ReminderReceipt) -> bool: ...

    def previous(self, connection, tutor: str, key: UUID) -> tuple[ReminderReceipt, str] | None: ...

    def deliver(self, connection, receipt: ReminderReceipt, content: str) -> None: ...


def _send(connection, store: ReminderStore, tutor: str, student: str, body: ReminderRequest) -> ReminderReceipt:
    """先重新锁定当前职责和日常分配，再投递或回读首个成功结果。"""
    if not store.lock_recipient(connection, tutor, student, body.courseId):
        raise HTTPException(404, '学员不在当前负责范围')
    receipt = ReminderReceipt(
        tutorId=tutor, studentId=student, courseId=body.courseId, requestKey=body.requestKey,
        messageId=str(uuid4()), sentAtMs=time_ns() // 1_000_000,
    )
    if store.reserve(connection, receipt):
        store.deliver(connection, receipt, body.content)
        return receipt

    previous = store.previous(connection, tutor, body.requestKey)
    if previous is None:
        raise HTTPException(409, '该学员今日已收到学习提醒，请勿重复发送')
    saved, text = previous
    if (saved.tutorId, saved.requestKey, saved.studentId, saved.courseId, text) != (
        tutor, body.requestKey, student, body.courseId, body.content,
    ):
        raise HTTPException(409, '请求键已用于其他提醒，请重新核对')
    return saved


@router.post('/{id}/reminders', operation_id='sendTutorReminder')
def send_reminder(id: str, request: Request, body: ReminderRequest, user: Identity = Depends(me)) -> ReminderReceipt:
    """向一名学员发送站内提醒；消息、收件副本和发送记录同时提交或回滚。"""
    check_origin(request)
    if 'ta' not in user.menu_scopes:
        raise HTTPException(403, '没有此项职务权限')
    if body.tutorId != user.id:
        raise HTTPException(409, '登录账号已变化，请重新读取')
    if request.query_params:
        raise HTTPException(422, '提醒不接受查询参数')
    store: ReminderStore | None = getattr(request.app.state, 'reminder_store', None)
    if store is None:
        raise HTTPException(503, '提醒服务暂不可用')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            return _send(connection, store, user.id, id, body)
    except (ValidationError, SQLAlchemyError):
        raise HTTPException(503, '提醒服务暂不可用') from None
