from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import get_settings
from app.init_db import init_db
from app.routers import health, pages, test_payments, webhooks

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.auto_create_tables:
        init_db()
        from scripts.seed import seed  # idempotente: crea el negocio de demo si no existe

        seed()
    yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.include_router(health.router)
app.include_router(webhooks.router)
app.include_router(pages.router)

if settings.enable_test_routes:
    app.include_router(test_payments.router)