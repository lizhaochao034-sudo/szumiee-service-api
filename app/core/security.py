"""校验账号密码，并签发、解析培养服务平台的会话 JWT。

本模块不查询数据库。令牌校验通过后，调用方仍需核对服务端会话记录，
以判断该会话是否仍然有效。
"""

import os
import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from argon2.low_level import Type

# 会话 Cookie 的路径需覆盖部署后的认证和学习进度接口。
COOKIE_NAME = "service_session"
COOKIE_PATH = os.environ.get("COOKIE_PATH", "/api")
SESSION_SECONDS = 1800
ISSUER = "szumiee-service-api"
AUDIENCE = "szumiee-service-web"

# 预先生成占位哈希，供缺少可用哈希的账号走同类校验流程。
password_hasher = PasswordHasher(type=Type.ID)
_dummy_hash = password_hasher.hash(secrets.token_urlsafe(32))


def verify_password(password: str, stored_hash: str | None) -> bool:
    """校验登录密码是否与账号保存的 Argon2id 哈希匹配。

    Args:
        password: 用户本次输入的原始密码。
        stored_hash: 账号保存的哈希；账号不存在时传入 None。

    Returns:
        哈希有效且密码匹配时返回 True；密码不匹配、哈希缺失、
        无效或格式不受支持时返回 False。

    Raises:
        argon2.exceptions.VerificationError: 底层校验发生本函数未处理的错误。
    """
    is_supported = stored_hash is not None and stored_hash.startswith("$argon2id$")
    try:
        # 即使没有可用哈希也执行校验，减少直接返回造成的耗时差异。
        password_hasher.verify(stored_hash if is_supported else _dummy_hash, password)
    except (InvalidHashError, VerifyMismatchError):
        return False
    return is_supported


def create_token(account_id: str, session_id: UUID, secret: str) -> str:
    """签发绑定账号和会话的短期 JWT。

    Args:
        account_id: 登录账号的唯一标识。
        session_id: 本次登录对应的服务端会话标识。
        secret: 会话签名密钥。

    Returns:
        签名后的 JWT 字符串；由调用方设置会话 Cookie。
    """
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": str(account_id),
            "jti": str(session_id),
            "iat": now,
            "exp": now + timedelta(seconds=SESSION_SECONDS),
        },
        secret,
        algorithm="HS256",
    )


def read_token(token: str, secret: str) -> tuple[str, UUID] | None:
    """校验 JWT 并提取账号和会话标识。

    Args:
        token: 待校验的 JWT 字符串，通常来自会话 Cookie。
        secret: 与签发该令牌时一致的会话密钥。

    Returns:
        校验成功时返回（账号 ID、会话 UUID）；令牌无效或会话 UUID
        格式不合法时返回 None。
    """
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            issuer=ISSUER,
            audience=AUDIENCE,
            options={
                "require": ["iss", "aud", "sub", "jti", "iat", "exp"],
                "strict_aud": True,
            },
        )
        return str(claims["sub"]), UUID(claims["jti"])
    except (jwt.InvalidTokenError, ValueError):
        return None
