"""创建培养服务平台的 FastAPI 应用并注册路由。

供 Uvicorn 通过 app.main:app 加载；业务处理由各路由模块负责。
"""

from fastapi import FastAPI

from app.api.auth import router as auth_router
from app.api.health import router as health_router
from app.api.learning import router as learning_router
from app.core.config import Settings

# 加载一次运行配置，并通过应用状态交给请求处理函数。
settings = Settings()
app = FastAPI(title=settings.app_title, version="0.1.0")
app.include_router(health_router)
app.state.settings = settings
app.include_router(auth_router)
app.include_router(learning_router)
