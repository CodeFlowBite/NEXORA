import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.init_db import init_db
from app.routers import health, pages, panel, reservar, solicitar, test_payments, test_reservas, webhooks
from app.services.capacity_db import expire_stale_holds

logger = logging.getLogger(__name__)

settings = get_settings()

# Cada cuántos segundos se revisan las reservas HOLD vencidas.
EXPIRE_INTERVAL_SECONDS = 60


def _expire_holds_once() -> int:
    """Marca como vencidas las HOLD cuyo tiempo se acabó (todos los negocios)."""
    with SessionLocal() as db:
        expired = expire_stale_holds(db, None)
        db.commit()
        return expired


async def _expire_holds_loop() -> None:
    """Tarea periódica: libera huecos y marca EXPIRADA la solicitud que no pagó a tiempo.

    No es indispensable para evitar doble reserva (cada solicitud nueva ya expira las HOLD
    vencidas), pero mantiene correctos los estados que ve el negocio.
    """
    while True:
        try:
            expired = await asyncio.to_thread(_expire_holds_once)
            if expired:
                logger.info("Reservas HOLD vencidas: %s", expired)
        except Exception:
            # Un fallo (por ejemplo, la base de datos no disponible) no debe tumbar el servicio.
            logger.exception("Error al expirar reservas vencidas")
        await asyncio.sleep(EXPIRE_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.enable_payment_simulation:
        logger.warning("MODO SIMULACIÓN DE PAGOS ACTIVO: los cobros no usan CoDi real.")
    if settings.auto_create_tables:
        init_db()
        from scripts.seed import seed  # idempotente: crea el negocio de demo si no existe

        seed()
    expire_task = asyncio.create_task(_expire_holds_loop())
    try:
        yield
    finally:
        expire_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await expire_task


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.include_router(health.router)
app.include_router(webhooks.router)
app.include_router(pages.router)
app.include_router(panel.router)
app.include_router(reservar.router)
app.include_router(solicitar.router)

if settings.enable_test_routes:
    app.include_router(test_payments.router)
    app.include_router(test_reservas.router)