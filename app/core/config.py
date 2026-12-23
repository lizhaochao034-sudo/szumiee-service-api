"""读取服务运行与管理命令所需的环境配置。

运行时连接和迁移连接分别配置；后者也供部分联调数据初始化命令使用。
"""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class LocalSettings(BaseSettings):
    """接受环境变量及本地 .env，忽略属于其他命令的设置。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


class Settings(LocalSettings):
    """保存 API 服务的运行配置。

    数据库连接和签名密钥可以为空，使进程存活检查不依赖登录配置。

    Attributes:
        app_title: FastAPI 应用及接口文档显示的名称。
        database_url: 服务读写数据时使用的连接地址。
        jwt_secret: 用于签发和验证会话令牌的密钥。
        auth_origins: 允许发起登录和退出请求的来源，多个值用逗号分隔。
        cookie_secure: 是否要求浏览器只通过 HTTPS 发送会话 Cookie。
    """

    app_title: str = "卓工协会服务平台 API"
    database_url: SecretStr | None = None
    jwt_secret: SecretStr | None = None
    auth_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    cookie_secure: bool = False
    material_storage_enabled: bool = False


class MigrationSettings(LocalSettings):
    """保存迁移和联调数据初始化使用的连接配置。

    Attributes:
        migration_database_url: 执行管理命令时使用的数据库连接地址。
    """

    migration_database_url: SecretStr | None = None
