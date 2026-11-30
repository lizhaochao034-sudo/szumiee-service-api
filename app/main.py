from fastapi import FastAPI

from app.api.auth import router as auth_router
from app.api.health import router as health_router
from app.api.learning import router as learning_router
from app.core.config import Settings

settings = Settings()
app = FastAPI(title=settings.app_title, version="0.1.0")
app.include_router(health_router)
app.state.settings = settings
app.include_router(auth_router)
app.include_router(learning_router)
