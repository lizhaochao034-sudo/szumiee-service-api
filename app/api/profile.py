"""本人档案只读接口。资料中的身份和培训状态均不参与授权。"""

from typing import Protocol, get_args

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import AuthRoute, Identity, auth_settings, identity, me
from app.core.accounts import BUSINESS_SCHEMA
from app.api.certification import ApplicationReader, CurrentApplication, LevelKey
from app.api.learning_models import ProgressError

router = APIRouter(
    prefix='/api/v1/me', tags=['profile'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 422, 503)},
)


class ProfileFields(BaseModel):
    """档案来源提供的八项资料，允许缺失，身份仅供展示。"""

    name: str | None
    school: str | None
    major: str | None
    grade: str | None
    studentNumber: str | None
    department: str | None
    identity: str | None
    trainingStatus: str | None


class MyProfile(ProfileFields):
    """账号只供页面核对，等级为空数组表示尚未认定，空值表示待核对。"""

    accountId: str
    engineerLevels: list[LevelKey] | None


class ProfileStore(Protocol):
    """在调用方的只读事务内读取指定会话账号的档案。"""

    def read(self, connection, account_id: str) -> ProfileFields: ...


class AccountProfileStore:
    """读取业务库复合资料，不选择登录、会话或其他账号字段。"""

    def read(self, connection, account_id: str) -> ProfileFields:
        """按当前会话账号读取本人档案，缺失字段不从其他成员补齐。"""
        schema = connection.dialect.identifier_preparer.quote_schema(BUSINESS_SCHEMA)
        row = connection.execute(text(f'''
            SELECT account_id, (personal).name AS name,
                   COALESCE(ARRAY(
                       SELECT DISTINCT active_duty.kind::text
                       FROM unnest(("职务").active) AS active_duty
                   ), ARRAY[]::text[]) AS active_duty_kinds,
                   to_jsonb(personal)->>'school' AS school,
                   to_jsonb(personal)->>'major' AS major,
                   to_jsonb(personal)->>'grade' AS grade,
                   to_jsonb(personal)->>'student_number' AS "studentNumber",
                   COALESCE(("职务").department, to_jsonb(personal)->>'department') AS department,
                   to_jsonb(personal)->>'training_status' AS "trainingStatus"
            FROM {schema}.account WHERE account_id = :account_id
        '''), {'account_id': account_id}).mappings().one()
        scopes = identity({**row, 'name': row['name'] or ''}).menu_scopes
        labels = {'student': '学员', 'ta': '助教', 'department_head': '部长'}
        return ProfileFields(**row, identity=' · '.join(labels[scope] for scope in scopes))


def granted_levels(records: list[CurrentApplication]) -> list[LevelKey] | None:
    """按认定顺序返回已生效的等级；同级多条或未知结论不能视为未认定。"""
    if any(record.level is None for record in records):
        return None
    statuses = {record.level: record.status for record in records}
    if len(statuses) != len(records) or 'unknown' in statuses.values():
        return None
    return [level for level in get_args(LevelKey) if statuses.get(level) == 'granted']


@router.get('/profile', operation_id='readMyProfile')
def read_profile(request: Request, user: Identity = Depends(me)) -> MyProfile:
    """从同一只读快照取得本人资料和认定结果，不接受指定他人查询。"""
    if request.query_params:
        raise HTTPException(422, '个人资料不接受查询参数')
    store: ProfileStore | None = getattr(request.app.state, 'profile_store', None)
    applications: ApplicationReader | None = getattr(request.app.state, 'application_reader', None)
    if store is None:
        raise HTTPException(503, '个人资料暂不可用')
    _, engine, _, _ = auth_settings(request)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            fields = store.read(connection, user.id)
            levels = granted_levels(applications.current(connection, user.id)) if applications is not None else None
            return MyProfile(**fields.model_dump(), accountId=user.id, engineerLevels=levels)
    except (SQLAlchemyError, ValidationError):
        raise HTTPException(503, '个人资料暂不可用') from None
