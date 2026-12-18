"""部长对当前关注名单中的单名学员发送站内学习提醒。"""

from datetime import date, datetime, timedelta, timezone
from time import time_ns
from typing import Protocol
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, check_origin, me, unavailable
from app.api.learning_models import ProgressError
from app.api.mgmt_students import ManagementAttentionSource, ordered_management_attention
from app.api.students import Label

router = APIRouter(
    prefix='/api/v1/mgmt/students', tags=['management-students'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 404, 409, 422, 503)},
)


class ManagementReminderRequest(BaseModel):
    """页面提交当前部长、一次确认对应的请求键与单条提醒正文。"""

    model_config = ConfigDict(extra='forbid')
    managerId: Label
    requestKey: UUID
    content: Label

    @field_validator('content')
    @classmethod
    def clean_content(cls, value: str) -> str:
        """保存首尾空白已清理且无空内容的纯文本。"""
        if not value.strip() or '\x00' in value:
            raise ValueError('提醒内容无效')
        return value.strip()


class ManagementReminderReceipt(BaseModel):
    """记录部长发送给单名学员的站内提醒首个成功结果。"""

    managerId: Label
    studentId: Label
    requestKey: UUID
    messageId: Label
    sentAtMs: int = Field(ge=0)

    @property
    def sent_day(self) -> date:
        """按上海自然日执行同日防重。"""
        return datetime.fromtimestamp(self.sentAtMs // 1000,
                                      tz=timezone(timedelta(hours=8))).date()


class ManagementReminderStore(Protocol):
    """在单个事务内重核目标范围、防重、写消息并保留首回执。"""

    def lock_recipient(self, connection, manager: str, student: str) -> bool: ...

    def reserve(self, connection, receipt: ManagementReminderReceipt) -> bool: ...

    def previous(self, connection, manager: str, key: UUID) -> tuple[ManagementReminderReceipt, str] | None: ...

    def deliver(self, connection, receipt: ManagementReminderReceipt, content: str) -> None: ...


def _send(connection, store: ManagementReminderStore, manager: str, student: str,
          body: ManagementReminderRequest) -> ManagementReminderReceipt:
    """重核当前部长名册与风险状态，再创建或回读同一请求结果。"""
    if not store.lock_recipient(connection, manager, student):
        raise HTTPException(404, '学员不在当前关注名单')
    receipt = ManagementReminderReceipt(
        managerId=manager, studentId=student, requestKey=body.requestKey,
        messageId=str(uuid4()), sentAtMs=time_ns() // 1_000_000,
    )
    if store.reserve(connection, receipt):
        store.deliver(connection, receipt, body.content)
        return receipt

    previous = store.previous(connection, manager, body.requestKey)
    if previous is None:
        raise HTTPException(409, '该学员今日已收到学习提醒，请勿重复发送')
    saved, text = previous
    if (saved.managerId, saved.requestKey, saved.studentId, text) != (
        manager, body.requestKey, student, body.content,
    ):
        raise HTTPException(409, '请求键已用于其他提醒，请重新核对')
    return saved


@router.post('/{id}/reminders', operation_id='sendManagementReminder')
def send_management_reminder(
        id: str, request: Request, body: ManagementReminderRequest,
        user: Identity = Depends(me)) -> ManagementReminderReceipt:
    """向部长当前展示的单名关注学员发送站内提醒。"""
    check_origin(request)
    if 'department_head' not in user.menu_scopes:
        raise HTTPException(403, '没有此项职务权限')
    if body.managerId != user.id:
        raise HTTPException(409, '登录账号已变化，请重新读取')
    if request.query_params:
        raise HTTPException(422, '提醒不接受查询参数')

    state = request.app.state
    student_store = getattr(state, 'management_student_store', None)
    attention_reader = getattr(student_store, 'attention', None) if student_store is not None else None
    reminder_store: ManagementReminderStore | None = getattr(state, 'management_reminder_store', None)
    if not callable(attention_reader) or reminder_store is None:
        raise unavailable()

    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql('set transaction isolation level repeatable read')
            source = [ManagementAttentionSource.model_validate(row)
                      for row in attention_reader(connection, user.id)]
            student_ids = [item.studentId for item in source]
            if len(student_ids) != len(set(student_ids)):
                raise unavailable()
            visible_ids = {item.studentId for item in ordered_management_attention(source)[:6]}
            if id not in visible_ids:
                raise HTTPException(404, '学员不在当前关注名单')
            return _send(connection, reminder_store, user.id, id, body)
    except HTTPException:
        raise
    except (SQLAlchemyError, ValidationError, TypeError, ValueError):
        raise unavailable() from None
