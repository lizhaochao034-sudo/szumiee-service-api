"""按当前培养职责读取学员名单。"""

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from app.api.auth import AuthRoute, Identity, auth_settings, me, unavailable
from app.api.learning_models import ProgressError
from app.core.accounts import BUSINESS_SCHEMA

router = APIRouter(
    prefix="/api/v1/me/learning-progress/staff",
    tags=["learning-progress-staff"],
    route_class=AuthRoute,
    responses={code: {"model": ProgressError} for code in (401, 403, 422, 503)},
)


class RosterMember(BaseModel):
    """名单条目只公开成员标识与姓名。"""

    id: str = Field(pattern=r"\S")
    name: str = Field(pattern=r"\S")


class Roster(BaseModel):
    """当前职责可见的去重名单。"""

    items: list[RosterMember]


@router.get("/{scope}/roster", operation_id="readStaffRoster")
def roster(scope: str, request: Request, user: Identity = Depends(me)) -> Roster:
    """核对当前职责后读取名单，助教只匹配本人分配的同一门课。"""
    if scope not in ("ta", "department_head") or scope not in user.menu_scopes:
        raise HTTPException(status_code=403, detail="没有此项职务权限")
    if request.query_params:
        raise HTTPException(status_code=422, detail="基础名单不接受查询参数")

    query = f"""
        select a.account_id as id, a.name
        from {BUSINESS_SCHEMA}.account a
        where exists (
            select 1 from {BUSINESS_SCHEMA}.enrollment e
            where e.account_id = a.account_id
    """
    params = {}
    if scope == "ta":
        query += f"""
            and exists (
                select 1 from {BUSINESS_SCHEMA}.current_tutors ct
                where ct.student_account_id = e.account_id
                  and ct.course_id = e.course_id
                  and ct.tutor_account_id = :tutor_id
            )
        """
        params["tutor_id"] = user.id
    query += ") order by a.account_id"

    _, engine, _, _ = auth_settings(request)
    try:
        with engine.connect() as connection:
            rows = connection.execute(sa.text(query), params).mappings()
            return Roster(items=[RosterMember(**row) for row in rows])
    except (sa.exc.SQLAlchemyError, ValidationError):
        raise unavailable() from None
