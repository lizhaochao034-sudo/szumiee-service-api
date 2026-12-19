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


def _account_name(account_alias: str) -> str:
    """读取业务账号 personal 复合字段中的展示姓名。"""
    return f"({account_alias}.personal).name"


@router.get("/{scope}/roster", operation_id="readStaffRoster")
def roster(scope: str, request: Request, user: Identity = Depends(me)) -> Roster:
    """按登录人的当前助教或部长职责读取有选课的学员名单。"""
    if scope not in ("ta", "department_head") or scope not in user.menu_scopes:
        raise HTTPException(status_code=403, detail="没有此项职务权限")
    if request.query_params:
        raise HTTPException(status_code=422, detail="基础名单不接受查询参数")

    params = {}
    if scope == "ta":
        assignment_filter = f"""
            exists (
                select 1
                from {BUSINESS_SCHEMA}.current_tutors ct
                join {BUSINESS_SCHEMA}.enrollment e
                  on e.account_id = ct.student_account_id
                 and e.course_id = ct.course_id
                where ct.student_account_id = a.account_id
                  and ct.tutor_account_id = :staff_id
            )
        """
        params["staff_id"] = user.id
    else:
        assignment_filter = f"""
            exists (
                select 1
                from {BUSINESS_SCHEMA}.current_staff_scope css
                join {BUSINESS_SCHEMA}.enrollment e
                  on e.account_id = css.member_account_id
                where css.member_account_id = a.account_id
                  and css.staff_account_id = :staff_id
                  and css.scope = 'department_head'
            )
        """
        params["staff_id"] = user.id

    query = f"""
        select distinct a.account_id as id, {_account_name('a')} as name
        from {BUSINESS_SCHEMA}.account a
        where {assignment_filter}
        order by a.account_id
    """

    _, engine, _, _ = auth_settings(request)
    try:
        with engine.connect() as connection:
            rows = connection.execute(sa.text(query), params).mappings()
            return Roster(items=[RosterMember(**row) for row in rows])
    except (sa.exc.SQLAlchemyError, ValidationError):
        raise unavailable() from None
