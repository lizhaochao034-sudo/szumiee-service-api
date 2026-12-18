"""处理登录、当前用户查询和退出。

账号表由 app.core.accounts 选择，默认使用业务账号表 zg.account，
也可配置为独立认证表（AUTH_MODE=table）。已签名的会话 Cookie 仍须与库内会话匹配。
"""

from collections.abc import Callable
from functools import lru_cache
from threading import BoundedSemaphore
from uuid import UUID, uuid4

import sqlalchemy as sa
from argon2.exceptions import VerificationError
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse

from app.core import accounts
from app.core.config import Settings
from app.core.database import database_engine
from app.core.roles import ROLE_TAGS
from app.core.security import (
    COOKIE_NAME,
    COOKIE_PATH,
    SESSION_SECONDS,
    create_token,
    read_token,
    verify_password,
)


class AuthRoute(APIRoute):
    """统一禁止缓存认证响应，并避免回显验证失败的凭据。"""

    def get_route_handler(self) -> Callable:
        """包装认证路由的请求处理器。

        Returns:
            异步请求处理器，将请求校验错误和 HTTP 异常转为禁止缓存的响应。
        """
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                response = await handler(request)
            except RequestValidationError:
                # 不沿用默认的校验错误响应，避免回显请求中的凭据。
                response = JSONResponse({"detail": "请求格式无效"}, status_code=422)
            except HTTPException as error:
                response = JSONResponse(
                    {"detail": error.detail}, status_code=error.status_code, headers=error.headers
                )

            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


router = APIRouter(prefix="/api/auth", tags=["auth"], route_class=AuthRoute)

# 限制同时执行的 Argon2 校验次数，控制每个进程的内存开销。
_password_slots = BoundedSemaphore(4)


class LoginBody(BaseModel):
    """接受登录名和原始密码。"""

    username: str = Field(max_length=128)
    password: SecretStr = Field(max_length=1024)


class Identity(BaseModel):
    """返回页面需要的最小账号信息。"""

    id: str
    name: str
    role: str
    menu_scopes: list[str]


def unavailable() -> HTTPException:
    """构造统一的服务不可用异常，由调用方抛出。"""
    return HTTPException(status_code=503, detail="服务暂不可用")


@lru_cache(maxsize=1)
def auth_engine(database_url: str) -> Engine:
    """复用本进程中最近使用的数据库引擎。

    Args:
        database_url: PostgreSQL 连接地址。

    Returns:
        延迟建立数据库连接的 SQLAlchemy 引擎。

    Raises:
        ValueError: 连接地址指定了不支持的数据库或驱动。
        SQLAlchemyError: SQLAlchemy 无法解析连接地址或创建引擎。
    """
    return database_engine(database_url)


def auth_settings(request: Request) -> tuple[Settings, Engine, sa.Table, str]:
    """准备认证所需的配置与数据库访问对象。

    Args:
        request: 携带应用运行配置的当前请求。

    Returns:
        依次包含运行配置、数据库引擎、账号表和会话签名密钥的元组。

    Raises:
        HTTPException: 未配置数据库、签名密钥缺失或过短，或无法准备数据库引擎时返回 503。
    """
    settings: Settings = request.app.state.settings
    secret = settings.jwt_secret.get_secret_value() if settings.jwt_secret else ""
    if settings.database_url is None or len(secret.encode("utf-8")) < 32:
        raise unavailable()

    try:
        engine = auth_engine(settings.database_url.get_secret_value())
    except (ValueError, SQLAlchemyError):
        raise unavailable() from None
    return settings, engine, accounts.table(), secret


def check_origin(request: Request) -> None:
    """要求改变会话的请求来自配置允许的浏览器 Origin。

    Args:
        request: 登录或退出请求；代理应保留浏览器发送的 Origin 头。

    Raises:
        HTTPException: Origin 缺失、重复、为 null 或不在允许名单中时返回 403。
    """
    settings: Settings = request.app.state.settings
    allowed = {origin.strip() for origin in settings.auth_origins.split(",") if origin.strip()}
    origins = request.headers.getlist("origin")
    if len(origins) != 1 or origins[0] == "null" or origins[0] not in allowed:
        raise HTTPException(status_code=403, detail="请求来源不受信任")


def identity(row) -> Identity:
    """从账号记录构造对外身份信息。

    Args:
        row: 含账号 ID、展示名及当前任命或独立角色的数据库记录。

    Returns:
        学员入口始终保留；业务账号仅按当前有效任命追加岗位入口。
    """
    if "active_duty_kinds" in row:
        active_duties = {
            duty.strip().casefold()
            for duty in (row["active_duty_kinds"] or [])
            if isinstance(duty, str)
        }
        has_ta = "ta" in active_duties
        has_department_head = "department_head" in active_duties
        normalized_roles = [
            role for role, active in (("ta", has_ta), ("department_head", has_department_head)) if active
        ]
    else:
        roles = row["roles"] or []
        normalized_roles = [
            ROLE_TAGS.get(tag.strip().casefold())
            for tag in roles
            if isinstance(tag, str)
        ]
    menu_scopes = ["student"]
    if "ta" in normalized_roles:
        menu_scopes.append("ta")
    if "department_head" in normalized_roles or "mgmt" in normalized_roles:
        menu_scopes.append("department_head")
    role = next(
        (tag for tag in normalized_roles if tag in menu_scopes or tag == "mgmt"),
        "student",
    )
    return Identity(
        id=str(row["account_id"]),
        name=row["name"],
        role=role,
        menu_scopes=menu_scopes,
    )


@router.post("/login")
def login(body: LoginBody, request: Request, response: Response) -> Identity:
    """验证账号密码，写入新会话，并设置本端 Cookie。"""
    check_origin(request)
    settings, engine, table, secret = auth_settings(request)
    login_name, password = body.username.strip(), body.password.get_secret_value()
    invalid = HTTPException(status_code=401, detail="账号或密码错误")
    if not login_name or "\x00" in login_name or not password:
        raise invalid

    try:
        # 先归还数据库连接，再做耗时的密码校验。
        with engine.connect() as connection:
            stored_hash = accounts.password_hash_of(connection, table, login_name)

        if not _password_slots.acquire(blocking=False):
            raise unavailable()
        try:
            valid = verify_password(password, stored_hash)
        finally:
            _password_slots.release()
        if not valid:
            raise invalid

        # 写会话时再次匹配读到的哈希，避免密码已变更仍签发新会话。
        session_id = uuid4()
        with engine.begin() as connection:
            row = accounts.claim_session(connection, table, login_name, stored_hash, session_id)
            if row is None:
                raise invalid
            user = identity(row)
            token = create_token(user.id, session_id, secret)
    except (SQLAlchemyError, VerificationError):
        raise unavailable() from None

    # 会话成功提交后才把令牌发给浏览器。
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_SECONDS,
        path=COOKIE_PATH,
        secure=settings.cookie_secure,
        httponly=True,
        samesite="lax",
    )
    return user


@router.get("/me")
def me(request: Request) -> Identity:
    """检查令牌和服务器会话，并返回当前账号信息。"""
    _, engine, table, secret = auth_settings(request)
    claims = read_token(request.cookies.get(COOKIE_NAME, ""), secret)

    # 签名有效不代表会话仍有效；新登录或退出都可能使旧会话失效。
    if claims is not None:
        account_id, session_id = claims
        try:
            with engine.connect() as connection:
                row = accounts.identity_by_session(connection, table, account_id, session_id)
        except SQLAlchemyError:
            raise unavailable() from None
        if row is not None:
            return identity(row)
    raise HTTPException(status_code=401, detail="请先登录")


@router.post("/logout", status_code=204)
def logout(request: Request) -> Response:
    """撤销匹配的会话并清理本端 Cookie，允许重复退出。"""
    check_origin(request)
    settings, engine, table, secret = auth_settings(request)
    claims = read_token(request.cookies.get(COOKIE_NAME, ""), secret)

    # 只撤销匹配的会话，避免旧 Cookie 误清除新会话。
    if claims is not None:
        account_id, session_id = claims
        try:
            with engine.begin() as connection:
                accounts.clear_session(connection, table, account_id, session_id)
        except SQLAlchemyError:
            raise unavailable() from None

    # 即使 Cookie 已无效，也通知浏览器删除它，便于重复退出。
    response = Response(status_code=204)
    response.delete_cookie(
        COOKIE_NAME, path=COOKIE_PATH, secure=settings.cookie_secure, httponly=True, samesite="lax"
    )
    return response
