"""提供本人四层规划；课程和待办均不读取或变更。"""

from contextlib import contextmanager
from datetime import date as CalendarDate
import re
from typing import Literal, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, check_origin, me, unavailable
from app.api.learning_models import ProgressError

router = APIRouter(
    prefix='/api/v1/me/plans', tags=['plans'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 404, 409, 422, 503)},
)
PlanScope = Literal['year', 'month', 'week', 'day']


class PlanText(BaseModel):
    """保留目标日的日历语义，不接受时间戳或带时间的字符串。"""

    model_config = ConfigDict(extra='forbid')
    accountId: str = Field(min_length=1, description='仅用于核对打开页面时的身份')
    content: str = Field(min_length=1)
    date: CalendarDate

    @field_validator('content')
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip() or '\x00' in value:
            raise ValueError('请填写规划内容')
        return value.strip()

    @field_validator('date', mode='before')
    @classmethod
    def calendar_only(cls, value):
        if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
            raise ValueError('请填写有效日期')
        return value


class CreatePlan(PlanText):
    scope: PlanScope
    requestKey: UUID


class EditPlan(PlanText):
    expectedVersion: int = Field(ge=1, strict=True)


class PlanItem(BaseModel):
    id: str
    scope: PlanScope
    content: str
    date: CalendarDate
    version: int = Field(ge=1)


class MyPlans(BaseModel):
    accountId: str
    items: list[PlanItem]


class PlanStore(Protocol):
    """适配器必须用会话账号限定全部读写，在同一事务中核对版本和请求键。"""

    def read(self, connection, account: str, scope: PlanScope | None) -> list[PlanItem]: ...
    def create(self, connection, account: str, body: CreatePlan) -> PlanItem: ...
    def change(self, connection, account: str, identifier: str, version: int, body: EditPlan | None) -> PlanItem | None:
        """仅修改当前版本，body 为空表示删除。"""
        ...


@contextmanager
def _access(request: Request, user: Identity, body: PlanText | None = None):
    """统一核对写入来源和页面身份，存储未接入时不模拟空列表。"""
    allowed = {'GET': {'scope'}, 'DELETE': {'expectedVersion'}}.get(request.method, set())
    query = request.query_params
    if set(query) - allowed or any(len(query.getlist(name)) != 1 for name in query):
        raise HTTPException(422, '规划查询参数无效')
    if request.method != 'GET':
        check_origin(request)
        if body is not None and body.accountId != user.id:
            raise HTTPException(409, '登录账号已变化，请重新读取')
    store: PlanStore | None = getattr(request.app.state, 'plan_store', None)
    if store is None:
        raise HTTPException(503, '规划服务暂不可用')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            yield store, connection
    except SQLAlchemyError:
        raise unavailable() from None


@router.get('', operation_id='readMyPlans')
def read_plans(request: Request, scope: PlanScope | None = None, user: Identity = Depends(me)) -> MyPlans:
    """读取本人全部或指定层级的规划，不按目标日期重新分层。"""
    with _access(request, user) as (store, connection):
        return MyPlans(accountId=user.id, items=store.read(connection, user.id, scope))


@router.post('', operation_id='createMyPlan')
def create_plan(request: Request, body: CreatePlan, user: Identity = Depends(me)) -> PlanItem:
    """以本人请求键防止重复添加。"""
    with _access(request, user, body) as (store, connection):
        return store.create(connection, user.id, body)


@router.put('/{id}', operation_id='updateMyPlan')
def edit_plan(id: str, request: Request, body: EditPlan, user: Identity = Depends(me)) -> PlanItem:
    """只改本人规划的内容与日期，保留层级和顺序。"""
    with _access(request, user, body) as (store, connection):
        return store.change(connection, user.id, id, body.expectedVersion, body)


@router.delete('/{id}', operation_id='deleteMyPlan', status_code=204)
def remove_plan(id: str, request: Request, expectedVersion: int = Query(ge=1),
                user: Identity = Depends(me)) -> Response:
    """删除本人核对过的版本，旧页不能误删新内容。"""
    with _access(request, user) as (store, connection):
        store.change(connection, user.id, id, expectedVersion, None)
    return Response(status_code=204)
