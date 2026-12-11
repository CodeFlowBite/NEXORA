"""Solicitud en lenguaje natural: /solicitar.

Flujo: el cliente escribe su petición -> la IA extrae los datos (solo extrae) -> el SISTEMA
revisa qué falta y lo pregunta, un dato a la vez, con preguntas y validaciones fijas
(app/services/solicitar_flujo.py) -> con todo completo se entrega a la MISMA ruta que usa
el formulario (`reservar.crear`: validaciones, límite por teléfono, motor de capacidad,
HOLD y cobro). La IA nunca toca la base de datos ni decide disponibilidad ni pregunta.

Si el horario pedido ya no tiene espacio, el sistema ofrece los horarios que sí quedan ese
día (según el motor de capacidad); si el día está lleno, pide otra fecha.
"""
import logging
import time
from collections import defaultdict, deque
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.templates import templates
from app.models import TimeSlot
from app.routers import reservar
from app.services import solicitar_flujo as flujo
from app.services.ai_intake import AIError, SlotInfo, ai_configured, interpret_request
from app.services.pricing import SERVICES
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


def _unavailable(request: Request):
    return reservar._fail(request, ["El servicio de reservas no está disponible por ahora."], status_code=503)


# ---------------------------------------------------------------- conversación

_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def _fecha_legible(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{_DIAS[d.weekday()]} {d.day:02d}/{d.month:02d}/{d.year}"



def _render_pregunta(request, tenant, state, campo, today, free_slots, aviso, error):
    service_names = {s.code: s.name for s in SERVICES}
    slot_labels = {str(s.id): s.label for s in free_slots}
    resumen = []
    for key in flujo.ORDER:
        value = state.get(key)
        if not value or key == campo:
            continue
        if key == "service":
            value = service_names.get(value, value)
        elif key == "requested_date":
            value = _fecha_legible(value)
        elif key == "slot_id":
            value = slot_labels.get(value, value)
        resumen.append((flujo.LABELS[key], value))
    return templates.TemplateResponse(
        request,
        "_solicitar_pregunta.html",
        {
            "campo": campo,
            "pregunta": flujo.QUESTIONS[campo],
            "state": state,
            "resumen": resumen,
            "aviso": aviso,
            "error": error,
            "services": [{"code": s.code, "name": s.name} for s in SERVICES],
            "slots": [{"id": str(s.id), "label": s.label} for s in free_slots],
            "min_date": today.isoformat(),
            "max_date": (today + timedelta(days=reservar.MAX_DAYS_AHEAD)).isoformat(),
            "default_date": (today + timedelta(days=1)).isoformat(),
        },
    )


def _continuar(request, db, tenant, state, aviso=None, error=None, _reintento=False):
    """Decide el siguiente paso: preguntar lo que falta, ofrecer otro horario o crear la reserva."""
    now = reservar._now()
    today = now.astimezone(ZoneInfo(tenant.timezone)).date()
    state, aviso_fecha = flujo.clean_state(state, today)
    aviso = aviso or aviso_fecha

    free = []
    if state["requested_date"]:
        free = reservar._free_slots(db, tenant, date.fromisoformat(state["requested_date"]), now)
        if not free:
            state["requested_date"] = state["slot_id"] = ""
            aviso = aviso or "Ese día ya no tiene horarios libres. Elige otra fecha."
        elif state["slot_id"] and state["slot_id"] not in {str(s.id) for s in free}:
            state["slot_id"] = ""
            aviso = aviso or "Ese horario ya no está disponible. Estos son los que quedan ese día."

    campo = flujo.next_field(state)
    if campo is not None:
        return _render_pregunta(request, tenant, state, campo, today, free, aviso, error)

    # Todo completo: misma ruta que el formulario (validaciones, límite por teléfono, motor, HOLD, cobro).
    response = reservar.crear(
        request,
        service=state["service"],
        requested_date=state["requested_date"],
        slot_id=state["slot_id"],
        customer_name=state["customer_name"],
        customer_phone=state["customer_phone"],
        customer_email=state["customer_email"],
        address=state["address"],
        description=state["description"],
        db=db,
    )
    if response.status_code == 409 and not _reintento:
        # Otro cliente tomó el horario justo ahora: se ofrecen los que quedan.
        state["slot_id"] = ""
        return _continuar(
            request, db, tenant, state,
            aviso="Ese horario se acaba de ocupar. Elige otro de los que quedan.", _reintento=True,
        )
    return response


def _slot_infos(db: Session, tenant) -> list[SlotInfo]:
    """Franjas activas del negocio, para que la IA ubique la hora que pidió el cliente."""
    return [
        SlotInfo(id=s.id, label=s.label, start=s.start_time)
        for s in db.scalars(
            select(TimeSlot)
            .where(TimeSlot.tenant_id == tenant.id, TimeSlot.is_active.is_(True))
            .order_by(TimeSlot.start_time)
        ).all()
    ]


@router.get("", response_class=HTMLResponse)
def pagina(request: Request, db: Session = Depends(get_db)):
    tenant = reservar._get_tenant(db)
    if tenant is None:
        return _unavailable(request)
    return templates.TemplateResponse(
        request,
        "solicitar.html",
        {"tenant_name": tenant.name, "ai_ready": ai_configured(), "simulation": simulation_enabled()},
    )


@router.post("/interpretar", response_class=HTMLResponse)
def interpretar(request: Request, mensaje: str = Form(""), db: Session = Depends(get_db)):
    tenant = reservar._get_tenant(db)
    if tenant is None:
        return _unavailable(request)
    if not ai_configured():
        return reservar._fail(
            request, ["El asistente no está disponible por ahora. Puedes usar el formulario de reserva."], status_code=503
        )
    if _rate_limited(_client_ip(request)):
        return reservar._fail(request, ["Demasiados intentos. Espera unos minutos."], status_code=429)

    now = reservar._now()
    today = now.astimezone(ZoneInfo(tenant.timezone)).date()
    slots = _slot_infos(db, tenant)

    try:
        intake = interpret_request(mensaje, today=today, slots=slots)
    except AIError as exc:
        return reservar._fail(request, [str(exc)], status_code=422)

    # Lo que falte lo pregunta el sistema, un dato a la vez (ya no se vuelve a llamar a la IA).
    return _continuar(request, db, tenant, flujo.state_from_intake(intake))


@router.post("/responder", response_class=HTMLResponse)
def responder(
    request: Request,
    service: str = Form(""),
    requested_date: str = Form(""),
    slot_id: str = Form(""),
    customer_name: str = Form(""),
    customer_phone: str = Form(""),
    customer_email: str = Form(""),
    address: str = Form(""),
    description: str = Form(""),
    valor: str = Form(""),
    db: Session = Depends(get_db),
):
    """Respuesta del cliente a la pregunta pendiente. No usa la IA."""
    tenant = reservar._get_tenant(db)
    if tenant is None:
        return _unavailable(request)

    now = reservar._now()
    today = now.astimezone(ZoneInfo(tenant.timezone)).date()
    state, aviso = flujo.clean_state(
        {
            "service": service, "requested_date": requested_date, "slot_id": slot_id,
            "customer_name": customer_name, "customer_phone": customer_phone,
            "customer_email": customer_email, "address": address, "description": description,
        },
        today,
    )

    # El servidor decide qué dato se está respondiendo; el cliente no puede saltarse el orden.
    campo = flujo.next_field(state)
    if campo is None:
        return _continuar(request, db, tenant, state, aviso=aviso)

    valid_slot_ids: set[str] = set()
    if campo == "slot_id":
        free = reservar._free_slots(db, tenant, date.fromisoformat(state["requested_date"]), now)
        valid_slot_ids = {str(s.id) for s in free}

    value, error = flujo.check_answer(campo, valor, today=today, valid_slot_ids=valid_slot_ids)
    if error:
        return _continuar(request, db, tenant, state, aviso=aviso, error=error)
    state[campo] = value
    return _continuar(request, db, tenant, state, aviso=aviso)