"""Solicitud en lenguaje natural: /solicitar.

Flujo (caso feliz): el cliente escribe su petición -> la IA extrae los datos -> se validan
contra el catálogo y las franjas reales -> se entregan a la MISMA ruta que usa el formulario
(`reservar.crear`: validaciones, límite por teléfono, motor de capacidad, HOLD y cobro).
La IA nunca toca la base de datos ni decide disponibilidad.

Fuera de alcance por ahora (siguiente etapa): conversación para pedir datos faltantes y
proponer otro horario cuando el motor no encuentra espacio.
"""
import logging
import time
from collections import defaultdict, deque
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.templates import templates
from app.models import TimeSlot
from app.routers import reservar
from app.services.ai_intake import LABELS, AIError, SlotInfo, ai_configured, interpret_request
from app.services.simulation import simulation_enabled

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/solicitar", tags=["cliente"])

# Límite sencillo por IP (en memoria) para que nadie gaste la cuota de la IA.
RATE_LIMIT = 10
RATE_WINDOW_SECONDS = 600
_hits: dict[str, deque] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")


def _rate_limited(ip: str) -> bool:
    now = time.monotonic()
    q = _hits[ip]
    while q and now - q[0] > RATE_WINDOW_SECONDS:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return True
    q.append(now)
    return False


@router.get("", response_class=HTMLResponse)
def pagina(request: Request, db: Session = Depends(get_db)):
    tenant = reservar._get_tenant(db)
    if tenant is None:
        return reservar._fail(request, ["El servicio de reservas no está disponible por ahora."], status_code=503)
    return templates.TemplateResponse(
        request,
        "solicitar.html",
        {"tenant_name": tenant.name, "ai_ready": ai_configured(), "simulation": simulation_enabled()},
    )


@router.post("/interpretar", response_class=HTMLResponse)
def interpretar(request: Request, mensaje: str = Form(""), db: Session = Depends(get_db)):
    tenant = reservar._get_tenant(db)
    if tenant is None:
        return reservar._fail(request, ["El servicio de reservas no está disponible por ahora."], status_code=503)
    if not ai_configured():
        return reservar._fail(
            request, ["El asistente no está disponible por ahora. Puedes usar el formulario de reserva."], status_code=503
        )
    if _rate_limited(_client_ip(request)):
        return reservar._fail(request, ["Demasiados intentos. Espera unos minutos."], status_code=429)

    now = reservar._now()
    today = now.astimezone(ZoneInfo(tenant.timezone)).date()
    slots = [
        SlotInfo(id=s.id, label=s.label, start=s.start_time)
        for s in db.scalars(
            select(TimeSlot)
            .where(TimeSlot.tenant_id == tenant.id, TimeSlot.is_active.is_(True))
            .order_by(TimeSlot.start_time)
        ).all()
    ]

    try:
        intake = interpret_request(mensaje, today=today, slots=slots)
    except AIError as exc:
        return reservar._fail(request, [str(exc)], status_code=422)

    if not intake.complete:
        faltan = ", ".join(LABELS[k] for k in intake.missing)
        return reservar._fail(
            request,
            [f"Me falta esto para reservar: {faltan}. Agrégalo a tu mensaje y vuelve a enviarlo."],
            status_code=422,
        )

    # Mismo camino que el formulario: validaciones, límite por teléfono, motor, HOLD y cobro.
    return reservar.crear(
        request,
        service=intake.service,
        requested_date=intake.requested_date,
        slot_id=intake.slot_id,
        customer_name=intake.customer_name,
        customer_phone=intake.customer_phone,
        customer_email=intake.customer_email or "",
        address=intake.address,
        description=intake.description or "",
        db=db,
    )
