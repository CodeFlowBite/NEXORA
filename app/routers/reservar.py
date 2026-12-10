"""Pantalla pública del cliente: /reservar.

Flujo: elegir servicio, fecha y franja -> datos de contacto -> reserva temporal (HOLD)
-> QR CoDi con cuenta regresiva -> estado cada 3 s -> reserva confirmada.

Reutiliza la lógica ya probada de booking.py (create_request_with_hold) y el catálogo
de pricing.py (precio total y anticipo por porcentaje). Esta ruta solo valida datos,
llama a esos servicios y traduce el resultado a mensajes para el cliente.
"""
import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.templates import templates
from app.models import (
    Payment,
    PaymentStatus,
    RequestStatus,
    Reservation,
    ReservationStatus,
    ServiceRequest,
    Technician,
    Tenant,
    TimeSlot,
)
from app.services.booking import NoCapacityError, create_request_with_hold
from app.services.capacity import as_aware
from app.services.capacity_db import find_capacity_for_day
from app.services.codi import CodiError
from app.services.pricing import SERVICES, UnknownServiceError, get_service, quote
from app.services.simulation import SimulationError, simulate_payment, simulation_enabled
from app.services.work_orders import get_work_order

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/reservar", tags=["cliente"])

DEMO_SLUG = "demo-mantenimiento"
MAX_DAYS_AHEAD = 30
MAX_ACTIVE_HOLDS_PER_PHONE = 2  # reservas esperando pago al mismo tiempo, por teléfono
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
FINAL_STATUSES = (
    RequestStatus.CONFIRMADA,
    RequestStatus.PAGO_SIN_RESERVA,
    RequestStatus.EXPIRADA,
    RequestStatus.CANCELADA,
)

# Si el formulario falla, el error se muestra bajo el botón sin perder lo escrito.
_FORM_ERRORS = "#errores"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _get_tenant(db: Session) -> Tenant | None:
    return db.scalar(select(Tenant).where(Tenant.slug == DEMO_SLUG, Tenant.is_active.is_(True)))


def _demo_cap() -> Decimal | None:
    """Tope opcional del anticipo (DEMO_MAX_DEPOSIT). Valor vacío o inválido = sin tope."""
    raw = (getattr(get_settings(), "demo_max_deposit", "") or "").strip()
    try:
        cap = Decimal(raw).quantize(Decimal("0.01")) if raw else None
    except InvalidOperation:
        return None
    return cap if cap is not None and cap > 0 else None


def _effective_deposit(deposit: Decimal) -> Decimal:
    cap = _demo_cap()
    return min(deposit, cap) if cap is not None else deposit


def _fail(
    request: Request,
    messages: list[str],
    status_code: int = 422,
    extra_headers: dict | None = None,
    target: str = _FORM_ERRORS,
):
    return templates.TemplateResponse(
        request,
        "_reservar_error.html",
        {"messages": messages},
        status_code=status_code,
        headers={"HX-Retarget": target, "HX-Reswap": "innerHTML", **(extra_headers or {})},
    )


def _clean_phone(raw: str) -> str | None:
    """Teléfono mexicano de 10 dígitos (acepta +52, espacios, guiones y paréntesis)."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 13 and digits.startswith("521"):
        digits = digits[3:]
    elif len(digits) == 12 and digits.startswith("52"):
        digits = digits[2:]
    return digits if len(digits) == 10 else None


def _date_problem(day: date, today: date) -> str | None:
    if day < today:
        return "Esa fecha ya pasó. Elige otra."
    if day > today + timedelta(days=MAX_DAYS_AHEAD):
        return f"Solo se puede reservar con hasta {MAX_DAYS_AHEAD} días de anticipación."
    return None


def _active_holds_for_phone(db: Session, tenant_id, phone: str, now: datetime) -> int:
    """Reservas de este teléfono que siguen esperando pago (HOLD vigente)."""
    return db.scalar(
        select(func.count())
        .select_from(Reservation)
        .join(ServiceRequest, Reservation.service_request_id == ServiceRequest.id)
        .where(
            Reservation.tenant_id == tenant_id,
            ServiceRequest.customer_phone == phone,
            Reservation.status == ReservationStatus.HOLD,
            or_(Reservation.expires_at.is_(None), Reservation.expires_at > now),
        )
    ) or 0


def _free_slots(db: Session, tenant: Tenant, day: date, now: datetime) -> list[TimeSlot]:
    """Franjas activas con al menos un técnico libre ese día (usa el motor ya probado)."""
    slots = db.scalars(
        select(TimeSlot)
        .where(TimeSlot.tenant_id == tenant.id, TimeSlot.is_active.is_(True))
        .order_by(TimeSlot.start_time)
    ).all()
    return [s for s in slots if find_capacity_for_day(db, tenant.id, day, s.id, now) is not None]


# ---------------------------------------------------------------- formulario

@router.get("", response_class=HTMLResponse)
def formulario(request: Request, db: Session = Depends(get_db)):
    tenant = _get_tenant(db)
    if tenant is None:
        return _fail(request, ["El servicio de reservas no está disponible por ahora."], status_code=503)
    today = _now().astimezone(ZoneInfo(tenant.timezone)).date()
    services = []
    for s in SERVICES:
        q = quote(s.code)
        services.append(
            {"code": s.code, "name": s.name, "total": q.amount_total, "deposit": _effective_deposit(q.deposit_amount)}
        )
    return templates.TemplateResponse(
        request,
        "reservar.html",
        {
            "tenant_name": tenant.name,
            "services": services,
            "min_date": today.isoformat(),
            "max_date": (today + timedelta(days=MAX_DAYS_AHEAD)).isoformat(),
            "default_date": (today + timedelta(days=1)).isoformat(),
            "demo_cap": _demo_cap(),
            "simulation": simulation_enabled(),
        },
    )


@router.get("/franjas", response_class=HTMLResponse)
def franjas(request: Request, requested_date: str = "", db: Session = Depends(get_db)):
    tenant = _get_tenant(db)
    if tenant is None:
        return templates.TemplateResponse(request, "_reservar_franjas.html", {"message": "Reservas no disponibles."})
    now = _now()
    today = now.astimezone(ZoneInfo(tenant.timezone)).date()
    try:
        day = date.fromisoformat(requested_date)
    except ValueError:
        return templates.TemplateResponse(request, "_reservar_franjas.html", {"message": "Elige una fecha válida."})
    problem = _date_problem(day, today)
    if problem:
        return templates.TemplateResponse(request, "_reservar_franjas.html", {"message": problem})
    return templates.TemplateResponse(
        request, "_reservar_franjas.html", {"slots": _free_slots(db, tenant, day, now), "message": None}
    )


# ---------------------------------------------------------------- crear reserva

@router.post("/crear", response_class=HTMLResponse)
def crear(
    request: Request,
    service: str = Form(""),
    requested_date: str = Form(""),
    slot_id: str = Form(""),
    customer_name: str = Form(""),
    customer_phone: str = Form(""),
    customer_email: str = Form(""),
    address: str = Form(""),
    description: str = Form(""),
    db: Session = Depends(get_db),
):
    tenant = _get_tenant(db)
    if tenant is None:
        return _fail(request, ["El servicio de reservas no está disponible por ahora."], status_code=503)

    errors: list[str] = []
    now = _now()
    today = now.astimezone(ZoneInfo(tenant.timezone)).date()

    try:
        q = quote(service)
    except UnknownServiceError:
        q = None
        errors.append("Elige un servicio.")

    day = None
    try:
        day = date.fromisoformat(requested_date)
        problem = _date_problem(day, today)
        if problem:
            errors.append(problem)
    except ValueError:
        errors.append("Elige una fecha válida.")

    slot = None
    try:
        slot_uuid = uuid.UUID(slot_id)
        slot = db.get(TimeSlot, slot_uuid)
        if slot is None or slot.tenant_id != tenant.id or not slot.is_active:
            slot = None
            errors.append("El horario elegido no es válido.")
    except ValueError:
        errors.append("Elige un horario disponible.")

    name = customer_name.strip()
    if len(name) < 2 or len(name) > 100:
        errors.append("Escribe tu nombre.")
    phone = _clean_phone(customer_phone)
    if phone is None:
        errors.append("Escribe un teléfono de 10 dígitos.")
    email = customer_email.strip()
    if email and (len(email) > 200 or not EMAIL_RE.match(email)):
        errors.append("El correo no parece válido.")
    address_clean = address.strip()
    if len(address_clean) < 5 or len(address_clean) > 300:
        errors.append("Escribe la dirección donde se hará el servicio.")
    notes = description.strip()
    if len(notes) > 500:
        errors.append("Las notas son demasiado largas (máximo 500 caracteres).")

    if errors:
        return _fail(request, errors)

    if _active_holds_for_phone(db, tenant.id, phone, now) >= MAX_ACTIVE_HOLDS_PER_PHONE:
        return _fail(
            request,
            [
                f"Ya tienes {MAX_ACTIVE_HOLDS_PER_PHONE} reservas esperando pago. "
                "Págalas o espera unos minutos a que venzan para apartar otro horario."
            ],
            status_code=429,
        )

    try:
        result = create_request_with_hold(
            db,
            tenant_id=tenant.id,
            customer_name=name,
            customer_phone=phone,
            customer_email=email or None,
            address=address_clean,
            description=notes or None,
            service_type=q.service.code,
            requested_date=day,
            requested_slot_id=slot.id,
            deposit_amount=_effective_deposit(q.deposit_amount),
            amount_total=q.amount_total,
            concept=q.service.concept,
        )
    except NoCapacityError:
        return _fail(
            request,
            ["Ese horario ya no está disponible. Elige otro; actualizamos la lista."],
            status_code=409,
            extra_headers={"HX-Trigger": "refresh-slots"},
        )
    except CodiError as exc:
        # Detalle técnico solo en el registro; el cliente no necesita verlo.
        logger.error("pey rechazó el QR: status=%s tipo=%s requestId=%s", exc.status_code, exc.error_type, exc.request_id)
        return _fail(
            request,
            ["No pudimos generar el cobro en este momento. Tu horario no quedó apartado; intenta de nuevo en unos minutos."],
            status_code=502,
        )
    except Exception:
        logger.exception("Error inesperado al crear la reserva")
        db.rollback()
        return _fail(request, ["Ocurrió un error inesperado. Intenta de nuevo."], status_code=500)

    reservation = result.reservation
    technician = db.get(Technician, reservation.technician_id)
    qr = result.qr_image or ""
    if qr and not qr.startswith("data:"):
        qr = "data:image/png;base64," + qr
    return templates.TemplateResponse(
        request,
        "_reservar_hold.html",
        {
            "request_id": result.service_request.id,
            "qr_src": qr,
            "deposit": result.payment.amount,
            "total": q.amount_total,
            "service_name": q.service.name,
            "technician": technician.name if technician else "Por asignar",
            "slot": slot,
            "day": day,
            "expires_iso": as_aware(reservation.expires_at).isoformat(),
            "demo_cap": _demo_cap(),
            "simulation": simulation_enabled(),
        },
    )


# ---------------------------------------------------------------- estado

def _estado_response(request: Request, db: Session, rid: uuid.UUID):
    sr = db.get(ServiceRequest, rid)
    if sr is None:
        return _fail(request, ["Solicitud no encontrada."], status_code=404)
    reservation = db.scalar(
        select(Reservation).where(Reservation.service_request_id == rid).order_by(Reservation.created_at.desc())
    )
    now = _now()
    deadline = as_aware(reservation.expires_at) if reservation and reservation.expires_at else None
    timed_out = sr.status == RequestStatus.EN_ESPERA_PAGO and deadline is not None and deadline <= now
    technician = db.get(Technician, reservation.technician_id) if reservation else None
    slot = db.get(TimeSlot, reservation.slot_id) if reservation else None
    try:
        service_name = get_service(sr.service_type).name
    except UnknownServiceError:
        service_name = sr.service_type
    response = templates.TemplateResponse(
        request,
        "_reservar_estado.html",
        {
            "request_id": rid,
            "status": sr.status,
            "timed_out": timed_out,
            "final": sr.status in FINAL_STATUSES or timed_out,
            "technician": technician.name if technician else None,
            "slot": slot,
            "day": reservation.slot_date if reservation else None,
            "service_name": service_name,
        },
    )
    # Reserva confirmada: se añade la hoja de trabajo y el aviso al cliente tras el estado.
    work_order = get_work_order(db, rid) if sr.status == RequestStatus.CONFIRMADA else None
    if work_order is None:
        return response
    extra = templates.get_template("_reservar_hoja.html").render(
        {
            "folio": work_order.folio,
            "service_name": service_name,
            "day": work_order.scheduled_date,
            "slot": slot,
            "technician": technician.name if technician else None,
            "address": work_order.address,
        }
    )
    headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "content-type")}
    return HTMLResponse(response.body.decode("utf-8") + extra, status_code=response.status_code, headers=headers)


@router.get("/{request_id}/estado", response_class=HTMLResponse)
def estado(request: Request, request_id: str, db: Session = Depends(get_db)):
    try:
        rid = uuid.UUID(request_id)
    except ValueError:
        return _fail(request, ["Solicitud no encontrada."], status_code=404)
    return _estado_response(request, db, rid)


# ---------------------------------------------------------------- simulación de pago (solo demos)

@router.post("/{request_id}/simular-pago", response_class=HTMLResponse)
def simular_pago(request: Request, request_id: str, db: Session = Depends(get_db)):
    """Botón 'Simular pago': entra por el mismo camino que el webhook real (ver services/simulation.py)."""
    target = "#sim-error"
    if not simulation_enabled():
        return _fail(request, ["No disponible."], status_code=404, target=target)
    try:
        rid = uuid.UUID(request_id)
    except ValueError:
        return _fail(request, ["Solicitud no encontrada."], status_code=404, target=target)
    payment = db.scalar(
        select(Payment)
        .where(
            Payment.service_request_id == rid,
            Payment.status.in_([PaymentStatus.PENDING, PaymentStatus.CONFIRMED]),
        )
        .order_by(Payment.created_at.desc())
    )
    if payment is None:
        return _fail(request, ["No hay un pago pendiente para esta solicitud."], status_code=404, target=target)
    try:
        simulate_payment(db, payment.id)
    except SimulationError as exc:
        return _fail(request, [str(exc)], status_code=409, target=target)
    except Exception:
        logger.exception("Error al simular el pago")
        return _fail(request, ["No se pudo simular el pago."], status_code=500, target=target)
    return _estado_response(request, db, rid)