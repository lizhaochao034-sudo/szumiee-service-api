"""本人奖章和项目的只读查询，认定与签发证书不产生奖章。"""

from contextlib import contextmanager
from typing import Annotated, Literal, Protocol

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints, ValidationError, computed_field, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, me
from app.api.learning_models import ProgressError

router = APIRouter(
    prefix='/api/v1/me', tags=['achievements'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 422, 503)},
)
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class BadgeDetail(BaseModel):
    """本人获章明细，不按名称合并不同原因的记录。"""

    id: Label
    name: Label
    reason: Label | None
    count: int = Field(strict=True, gt=0)


class MemberProject(BaseModel):
    """仅显示本人项目，无法映射的结项状态保留为未知。"""

    id: Label
    name: Label
    status: Literal['active', 'completed', 'unknown']


class MyBadges(BaseModel):
    """有效明细为空才表示没有奖章，标识重复时不猜测来源是否重复颁发。"""

    accountId: str
    badges: list[BadgeDetail]

    @field_validator('badges', 'projects', check_fields=False)
    @classmethod
    def unique_ids(cls, items):
        """两类明细的标识各自唯一，项目来源未接入时保留空值。"""
        if items is not None and len({item.id for item in items}) != len(items):
            raise ValueError('明细标识重复')
        return items

    @computed_field
    @property
    def total(self) -> int:
        """奖章枚数，不是明细行数或项目数。"""
        return sum(item.count for item in self.badges)


class MyAchievements(MyBadges):
    """奖章及本人项目；项目来源未接入与本人尚无项目分开。"""

    projects: list[MemberProject] | None


class AchievementStore(Protocol):
    """在同一只读事务内按登录账号读取已核定的展示记录。"""

    def badges(self, connection, account_id: str) -> list[BadgeDetail]: ...

    def projects(self, connection, account_id: str) -> list[MemberProject] | None: ...


@contextmanager
def _snapshot(request: Request):
    """拒绝指定其他账号，读取或数据校验失败时不返回空成就。"""
    if request.query_params:
        raise HTTPException(422, '成就不接受查询参数')
    store: AchievementStore | None = getattr(request.app.state, 'achievement_store', None)
    if store is None:
        raise HTTPException(503, '成就暂不可用')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            yield store, connection
    except (SQLAlchemyError, ValidationError):
        raise HTTPException(503, '成就暂不可用') from None


@router.get('/achievements', operation_id='readMyAchievements')
def read_achievements(request: Request, user: Identity = Depends(me)) -> MyAchievements:
    """一次读取本人奖章、总数和项目，管理角色不能扩大范围。"""
    with _snapshot(request) as (store, connection):
        return MyAchievements(
            accountId=user.id,
            badges=store.badges(connection, user.id),
            projects=store.projects(connection, user.id),
        )


@router.get('/badges', operation_id='readMyBadges')
def read_badges(request: Request, user: Identity = Depends(me)) -> MyBadges:
    """独立读取本人徽章，不依赖项目服务。"""
    with _snapshot(request) as (store, connection):
        return MyBadges(accountId=user.id, badges=store.badges(connection, user.id))
