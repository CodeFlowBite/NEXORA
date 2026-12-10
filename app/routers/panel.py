"""Panel del negocio: alertas pendientes y reservas del día.

Protegido con una clave simple (ADMIN_KEY). Si la clave no está configurada,
el panel queda deshabilitado (503) en lugar de quedar abierto.
"""
import hashlib
import hmac
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.templates import templates
from app.models import (
    OutboxEvent,
    Payment,
    PaymentStatus,
    Reservation,
    ReservationStatus,
    ServiceRequest,
    Technician,
    Tenant,
    TimeSlot,
)
from app.services.simulation import (
    SIM_PREFIX,
    SimulationError,
    on_time_paid_at,
    simulate_payment,
    simulation_enabled,
)

router = APIRouter(prefix="/panel", tags=["panel"])

COOKIE_NAME = "nexora_panel"
COOKIE_MAX_AGE = 12 * 3600
FAILED_LOGIN_DELAY_SECONDS = 1.0  # freno simple contra adivinar la clave
MAX_ALERTS = 50

# Eventos del outbox que el negocio debe atender (los demás son informativos).
ALERT_TYPES = {
    "payment.without_reservation": {
        "title": "Pago sin reserva",
        "help": "El cliente pagó, pero la reserva ya venció o el hueco lo ocupó otro cliente. Decide si reagendar o devolver.",
        "level": "red",
    },
    "payment.extra_received": {
        "title": "Pago extra",
        "help": "Se recibió otro pago sobre un QR que ya estaba pagado. Requiere devolución manual.",
        "level": "amber",
    },
    "payment.amount_mismatch": {
        "title": "Monto distinto",
        "help": "El monto pagado es menor al anticipo esperado.",
        "level": "amber",
    },
    "payment.unmatched": {
        "title": "Pago sin QR conocido",
        "help": "Llegó un pago que no corresponde a ningún cobro registrado.",
        "level": "amber",
    },
}


# ---------------------------------------------------------------- autenticación

def _admin_key() -> str:
    return (getattr(get_settings(), "admin_key", "") or os.getenv("ADMIN_KEY", "")).strip()


def _token(key: str) -> str:
    return hmac.new(key.encode(), b"nexora-panel-v1", hashlib.sha256).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def require_admin(request: Request) -> None:
    key = _admin_key()
    if not key:
        raise HTTPException(status_code=503, detail="Panel deshabilitado: falta configurar ADMIN_KEY.")
    if _same(request.cookies.get(COOKIE_NAME, ""), _token(key)):
        return
    if request.headers.get("HX-Request"):
        # Una petición HTMX no debe cargar el login dentro de un fragmento.
        raise HTTPException(status_code=401, detail="Sesión expirada", headers={"HX-Redirect": "/panel/login"})
    raise HTTPException(status_code=303, headers={"Location": "/panel/login"})


# ---------------------------------------------------------------- utilidades

def _tenant_tz(tenant: Tenant) -> tzinfo:
    try:
        return ZoneInfo(tenant.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        # Sin tzdata (p. ej. Windows). Ciudad de México no tiene horario de verano desde 2022.
        return timezone(timedelta(hours=-6))


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _fmt(dt: datetime | None, tz: tzinfo) -> str:
    return _as_utc(dt).astimezone(tz).strftime("%d/%m %H:%M") if dt else ""


def _current_tenant(db: Session) -> Tenant | None:
    return db.scalars(
        select(Tenant).where(Tenant.is_active.is_(True)).order_by(Tenant.created_at, Tenant.slug)
    ).first()


def _service_name(code: str) -> str:
    try:
        from app.services.pricing import get_service

        return get_service(code).name
    except Exception:
        return code


# ---------------------------------------------------------------- alertas

def _customer_for(db: Session, ev: OutboxEvent) -> ServiceRequest | None:
    """Intenta ligar el evento con la solicitud del cliente. Nunca lanza errores."""
    payload = ev.payload if isinstance(ev.payload, dict) else {}
    candidates = [(str(ev.aggregate_type).lower(), ev.aggregate_id)]
    for key, kind in (
        ("service_request_id", "service_request"),
        ("payment_id", "payment"),
        ("reservation_id", "reservation"),
    ):
        if payload.get(key):
            candidates.append((kind, payload[key]))
    for kind, raw in candidates:
        try:
            uid = uuid.UUID(str(raw))
            request_id = None
            if kind == "service_request":
                request_id = uid
            elif kind == "payment":
                pay = db.get(Payment, uid)
                request_id = pay.service_request_id if pay else None
            elif kind == "reservation":
                res = db.get(Reservation, uid)
                request_id = res.service_request_id if res else None
            sr = db.get(ServiceRequest, request_id) if request_id else None
            if sr:
                return sr
        except Exception:
            continue
    return None


def _alerts_context(db: Session) -> dict:
    tenant = _current_tenant(db)
    tz = _tenant_tz(tenant) if tenant else timezone(timedelta(hours=-6))
    events = db.scalars(
        select(OutboxEvent)
        .where(OutboxEvent.processed_at.is_(None), OutboxEvent.event_type.in_(list(ALERT_TYPES)))
        .order_by(OutboxEvent.created_at.desc())
        .limit(MAX_ALERTS)
    ).all()
    alerts = []
    for ev in events:
        meta = ALERT_TYPES[ev.event_type]
        sr = _customer_for(db, ev)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        alerts.append(
            {
                "id": ev.id,
                "title": meta["title"],
                "help": meta["help"],
                "level": meta["level"],
                "created": _fmt(ev.created_at, tz),
                "customer": (
                    {"name": sr.customer_name, "phone": sr.customer_phone, "service": _service_name(sr.service_type)}
                    if sr
                    else None
                ),
                "details": [(str(k), str(v)[:80]) for k, v in list(payload.items())[:8]],
            }
        )
    return {"alerts": alerts}


# ---------------------------------------------------------------- reservas del día

def _parse_day(raw: str | None, default: date) -> date:
    try:
        return date.fromisoformat(raw) if raw else default
    except ValueError:
        return default


def _reservations_context(db: Session, fecha: str | None) -> dict:
    tenant = _current_tenant(db)
    if tenant is None:
        return {"tenant": None}
    tz = _tenant_tz(tenant)
    now = datetime.now(timezone.utc)
    today = now.astimezone(tz).date()
    day = _parse_day(fecha, today)

    rows = db.execute(
        select(Reservation, ServiceRequest)
        .join(ServiceRequest, Reservation.service_request_id == ServiceRequest.id)
        .where(
            Reservation.tenant_id == tenant.id,
            Reservation.slot_date == day,
            Reservation.status.in_([ReservationStatus.HOLD, ReservationStatus.CONFIRMED]),
        )
    ).all()

    cells: dict[tuple, dict] = {}
    for res, sr in rows:
        if (
            res.status == ReservationStatus.HOLD
            and res.expires_at is not None
            and _as_utc(res.expires_at) <= now
        ):
            continue  # HOLD vencida cuenta como libre (misma regla que el motor de capacidad)
        cells[(res.technician_id, res.slot_id)] = {
            "status": res.status,
            "customer": sr.customer_name,
            "phone": sr.customer_phone,
            "service": _service_name(sr.service_type),
            "expires": _fmt(res.expires_at, tz) if res.status == ReservationStatus.HOLD else "",
        }

    used_techs = {k[0] for k in cells}
    used_slots = {k[1] for k in cells}
    technicians = [
        t
        for t in db.scalars(select(Technician).where(Technician.tenant_id == tenant.id).order_by(Technician.name))
        if t.is_active or t.id in used_techs
    ]
    slots = [
        s
        for s in db.scalars(select(TimeSlot).where(TimeSlot.tenant_id == tenant.id).order_by(TimeSlot.start_time))
        if s.is_active or s.id in used_slots
    ]
    return {
        "tenant": tenant,
        "day": day,
        "day_label": day.strftime("%d/%m/%Y"),
        "prev_day": day - timedelta(days=1),
        "next_day": day + timedelta(days=1),
        "is_today": day == today,
        "today": today,
        "technicians": technicians,
        "slots": slots,
        "cells": cells,
        "confirmed_count": sum(1 for c in cells.values() if c["status"] == ReservationStatus.CONFIRMED),
        "hold_count": sum(1 for c in cells.values() if c["status"] == ReservationStatus.HOLD),
    }


# ---------------------------------------------------------------- simulación de pagos (solo demos)

def _reservation_label(res: Reservation | None, now: datetime, tz: tzinfo) -> tuple[str, str]:
    """(texto, tono) del estado de la reserva ligada a un pago pendiente."""
    if res is None:
        return "Sin reserva", "gray"
    if res.status == ReservationStatus.HOLD:
        if res.expires_at is not None and _as_utc(res.expires_at) <= now:
            return "Reserva vencida", "red"
        return f"Reserva vigente (vence {_fmt(res.expires_at, tz)[-5:]})", "green"
    if res.status == ReservationStatus.EXPIRED:
        return "Reserva expirada", "red"
    if res.status == ReservationStatus.CANCELLED:
        return "Reserva cancelada", "gray"
    return res.status, "gray"


def _simulation_context(db: Session) -> dict:
    if not simulation_enabled():
        return {"simulation": False, "sim_rows": []}
    tenant = _current_tenant(db)
    tz = _tenant_tz(tenant) if tenant else timezone(timedelta(hours=-6))
    now = datetime.now(timezone.utc)
    rows = db.execute(
        select(Payment, ServiceRequest, Reservation)
        .join(ServiceRequest, Payment.service_request_id == ServiceRequest.id)
        .outerjoin(Reservation, Payment.reservation_id == Reservation.id)
        .where(Payment.status == PaymentStatus.PENDING, Payment.codi_reference.startswith(SIM_PREFIX))
        .order_by(Payment.created_at.desc())
        .limit(10)
    ).all()
    sim_rows = []
    for payment, sr, res in rows:
        label, tone = _reservation_label(res, now, tz)
        sim_rows.append(
            {
                "payment_id": payment.id,
                "customer": sr.customer_name,
                "phone": sr.customer_phone,
                "service": _service_name(sr.service_type),
                "amount": payment.amount,
                "reservation_label": label,
                "tone": tone,
                "can_pay_on_time": res is not None and res.expires_at is not None,
            }
        )
    return {"simulation": True, "sim_rows": sim_rows}


# ---------------------------------------------------------------- rutas: sesión

@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if not _admin_key():
        raise HTTPException(status_code=503, detail="Panel deshabilitado: falta configurar ADMIN_KEY.")
    return templates.TemplateResponse(request, "panel_login.html", {"error": None})


@router.post("/login")
def login(request: Request, key: str = Form("")):
    admin_key = _admin_key()
    if not admin_key:
        raise HTTPException(status_code=503, detail="Panel deshabilitado: falta configurar ADMIN_KEY.")
    if not _same(key.strip(), admin_key):
        time.sleep(FAILED_LOGIN_DELAY_SECONDS)
        return templates.TemplateResponse(request, "panel_login.html", {"error": "Clave incorrecta."}, status_code=401)
    response = RedirectResponse("/panel", status_code=303)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        COOKIE_NAME, _token(admin_key), max_age=COOKIE_MAX_AGE, httponly=True, samesite="lax", secure=secure
    )
    return response


@router.post("/salir")
def logout():
    response = RedirectResponse("/panel/login", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response


# ---------------------------------------------------------------- rutas: panel

@router.get("", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def panel(request: Request, fecha: str | None = None, db: Session = Depends(get_db)):
    context = {**_alerts_context(db), **_reservations_context(db, fecha), **_simulation_context(db)}
    return templates.TemplateResponse(request, "panel.html", context)


@router.get("/alertas", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def alerts_partial(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "_panel_alertas.html", _alerts_context(db))


@router.post("/alertas/{event_id}/atender", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def mark_attended(event_id: uuid.UUID, request: Request, db: Session = Depends(get_db)):
    ev = db.get(OutboxEvent, event_id)
    if ev is None or ev.event_type not in ALERT_TYPES:
        raise HTTPException(status_code=404, detail="Alerta no encontrada")
    if ev.processed_at is None:
        ev.processed_at = datetime.now(timezone.utc)
        db.commit()
    return templates.TemplateResponse(request, "_panel_alertas.html", _alerts_context(db))


@router.get("/reservas", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def reservations_partial(request: Request, fecha: str | None = None, db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "_panel_reservas.html", _reservations_context(db, fecha))


@router.get("/simulacion", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def simulation_partial(request: Request, db: Session = Depends(get_db)):
    # Con la simulación apagada devuelve la sección vacía (no un error) para que el refresco no ensucie la pantalla.
    return templates.TemplateResponse(request, "_panel_simulacion.html", _simulation_context(db))


@router.post("/simulacion/{payment_id}/pagar", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def simulate_payment_route(
    payment_id: uuid.UUID, request: Request, modo: str = Form("ahora"), db: Session = Depends(get_db)
):
    """'ahora': el pago ocurre con la hora actual (si la reserva ya venció, es un pago tardío).
    'a_tiempo': el cliente pagó dentro del plazo pero el aviso de pey llegó tarde."""
    if not simulation_enabled():
        raise HTTPException(status_code=404, detail="No disponible")
    try:
        payment = db.get(Payment, payment_id)
        paid_at = on_time_paid_at(db, payment) if modo == "a_tiempo" and payment else None
        simulate_payment(db, payment_id, paid_at=paid_at)
    except SimulationError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    # El evento avisa a las alertas y a las reservas para que se refresquen al instante.
    return templates.TemplateResponse(
        request, "_panel_simulacion.html", _simulation_context(db), headers={"HX-Trigger": "refresh-panel"}
    )