"""写入触发账号集合刷新后，保持无职务学员当前已认证的会话。"""

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import auth_settings
from app.core import accounts
from app.core.accounts import AUTH_MODE
from app.core.security import COOKIE_NAME, read_token


WRITE_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})


def should_restore_after_write(method: str, path: str, status_code: int) -> bool:
    """只检查成功的业务写入，不介入登录、退出或失败请求。"""
    return (
        method.upper() in WRITE_METHODS
        and 200 <= status_code < 400
        and not path.startswith('/api/auth/')
    )


def restore_session_after_write(request) -> bool:
    """在业务写入提交后恢复被真实集合触发器清空的本人会话。

    业务账号表会在无 active 职务的账号刷新集合时把 session_id 置空，
    导致刚成功的写入之后一次读取就 401。这里沿用本次请求已经验签的
    令牌，把同一个会话写回；不延长令牌期限，也不处理退出或登录请求。

    Args:
        request: 刚完成写入的请求，携带原始会话 Cookie。

    Returns:
        确实恢复了该会话时为 True；非业务账号模式、令牌无效、会话已被
        其他登录替换或账号有有效职务时返回 False。
    """
    if AUTH_MODE != 'account':
        return False
    token = request.cookies.get(COOKIE_NAME, '')
    if not token:
        return False
    try:
        _, engine, table, secret = auth_settings(request)
    except HTTPException:
        return False
    claims = read_token(token, secret)
    if claims is None:
        return False
    account_id, session_id = claims
    try:
        with engine.begin() as connection:
            return accounts.restore_cleared_session(connection, table, account_id, session_id)
    except SQLAlchemyError:
        return False
