"""Rutas de prueba del flujo completo: solicitud -> HOLD -> QR -> pago -> reserva confirmada.

Solo deben registrarse con ENABLE_TEST_ROUTES=true (igual que /test/pago).
El anticipo se limita a $0.01-$1.00 MXN porque se prueba con dinero real
(pey no tiene entorno de pruebas).

Es autocontenida: no depende de base.html ni de app/core/templates.py.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.models import (
    Payment, RequestStatus, Reservation, ServiceRequest, Technician, Tenant, TimeSlot,
)
from app.services.booking import NoCapacityError, create_request_with_hold
from app.services.capacity import as_aware
from app.services.codi import CodiError

router = APIRouter(prefix="/test/reserva")
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))

DEMO_SLUG = "demo-mantenimiento"
MIN_DEPOSIT = Decimal("0.01")
MAX_DEPOSIT = Decimal("1.00")
FINAL_STATUSES = (
    RequestStatus.CONFIRMADA,
    RequestStatus.PAGO_SIN_RESERVA,
    RequestStatus.EXPIRADA,
    RequestStatus.CANCELADA,
)


def _error(request: Request, message: str):
    return templates.TemplateResponse(request, "_test_reserva_error.html", {"message": message})


@router.get("")
def formulario(request: Request, db: Session = Depends(get_db)):
    tenant = db.scalar(select(Tenant).where(Tenant.slug == DEMO_SLUG))
    if tenant is None:
        return _error(request, f"No existe el negocio de demo '{DEMO_SLUG}'. Revisa AUTO_CREATE_TABLES y el seed.")
    slots = db.scalars(
        select(TimeSlot)
        .where(TimeSlot.tenant_id == tenant.id, TimeSlot.is_active.is_(True))
        .order_by(TimeSlot.start_time)
    ).all()
    tomorrow = (datetime.now(ZoneInfo(tenant.timezone)) + timedelta(days=1)).date()
    return templates.TemplateResponse(
        request,
        "test_reserva.html",
        {"slots": slots, "default_date": tomorrow.isoformat(), "max_deposit": MAX_DEPOSIT},
    )


@router.post("/crear")
def crear(
    request: Request,
    customer_name: str = Form(...),
    customer_phone: str = Form(...),
    service_type: str = Form("Mantenimiento"),
    requested_date: str = Form(...),
    slot_id: str = Form(""),
    deposit: str = Form("1.00"),
    db: Session = Depends(get_db),
):
    tenant = db.scalar(select(Tenant).where(Tenant.slug == DEMO_SLUG))
    if tenant is None:
        return _error(request, f"No existe el negocio de demo '{DEMO_SLUG}'.")
    try:
        amount = Decimal(deposit).quantize(Decimal("0.01"))
        day = datetime.strptime(requested_date, "%Y-%m-%d").date()
        slot = uuid.UUID(slot_id) if slot_id else None
    except (InvalidOperation, ValueError):
        return _error(request, "Revisa los datos: fecha, franja o monto no son válidos.")
    if not (MIN_DEPOSIT <= amount <= MAX_DEPOSIT):
        return _error(request, f"En pruebas el anticipo debe estar entre ${MIN_DEPOSIT} y ${MAX_DEPOSIT} MXN.")

    try:
        result = create_request_with_hold(
            db,
            tenant_id=tenant.id,
            customer_name=customer_name.strip(),
            customer_phone=customer_phone.strip(),
            service_type=service_type.strip() or "Mantenimiento",
            requested_date=day,
            requested_slot_id=slot,
            deposit_amount=amount,
            amount_total=amount,
        )
    except NoCapacityError:
        return _error(request, "Sin disponibilidad: no hay técnico libre para esa fecha y franja.")
    except CodiError as exc:
        return _error(request, f"pey rechazó la creación del QR: {exc}")

    reservation = result.reservation
    technician = db.get(Technician, reservation.technician_id)
    slot_row = db.get(TimeSlot, reservation.slot_id)
    qr = result.qr_image or ""
    if qr and not qr.startswith("data:"):
        qr = "data:image/png;base64," + qr
    return templates.TemplateResponse(
        request,
        "_test_reserva_hold.html",
        {
            "request_id": result.service_request.id,
            "qr_src": qr,
            "amount": result.payment.amount,
            "technician": technician.name if technician else "?",
            "slot_label": slot_row.label if slot_row else "?",
            "day": day,
            "expires_iso": as_aware(reservation.expires_at).isoformat(),
        },
    )


@router.get("/{request_id}/estado")
def estado(request: Request, request_id: str, db: Session = Depends(get_db)):
    try:
        rid = uuid.UUID(request_id)
    except ValueError:
        return _error(request, "Identificador de solicitud inválido.")
    sr = db.get(ServiceRequest, rid)
    if sr is None:
        return _error(request, "Solicitud no encontrada.")
    reservation = db.scalar(select(Reservation).where(Reservation.service_request_id == rid))
    payment = db.scalar(
        select(Payment).where(Payment.service_request_id == rid).order_by(Payment.created_at.desc())
    )
    now = datetime.now(timezone.utc)
    deadline = as_aware(reservation.expires_at) if reservation else None
    timed_out = (
        sr.status == RequestStatus.EN_ESPERA_PAGO and deadline is not None and deadline <= now
    )
    technician = db.get(Technician, reservation.technician_id) if reservation else None
    return templates.TemplateResponse(
        request,
        "_test_reserva_estado.html",
        {
            "request_id": rid,
            "sr": sr,
            "reservation": reservation,
            "payment": payment,
            "technician": technician.name if technician else None,
            "timed_out": timed_out,
            "final": sr.status in FINAL_STATUSES or timed_out,
        },
    )
