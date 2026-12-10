"""Flujo central del MVP: solicitud -> validar capacidad -> HOLD -> QR de cobro.

La confirmación (webhook -> CONFIRMED) vive en reservations.py y se invoca desde
payments.handle_codi_qr_payment.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import (
    Payment,
    RequestStatus,
    Reservation,
    ReservationStatus,
    ServiceRequest,
)
from app.services.capacity_db import expire_stale_holds, find_capacity_for_day
from app.services.codi import CodiError
from app.services.payments import create_codi_qr_payment

MAX_HOLD_ATTEMPTS = 3


class NoCapacityError(Exception):
    """No hay técnico disponible para la fecha/franja pedida."""


@dataclass
class HoldResult:
    service_request: ServiceRequest
    reservation: Reservation
    payment: Payment
    qr_image: str | None  # imagen base64 del QR


def create_request_with_hold(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    customer_name: str,
    customer_phone: str,
    service_type: str,
    requested_date: date,
    deposit_amount: Decimal,
    customer_email: str | None = None,
    description: str | None = None,
    address: str | None = None,
    requested_slot_id: uuid.UUID | None = None,
    amount_total: Decimal | None = None,
    concept: str | None = None,
    now: datetime | None = None,
) -> HoldResult:
    """Crea la solicitud, aparta un técnico 10 minutos y genera el QR del anticipo.

    - `concept`: texto del cobro que ve el cliente en su app bancaria (máx. 40 caracteres).
      Si no se da, se usa "Anticipo <service_type>" como antes.
    - Sin capacidad: hace rollback de la sesión y lanza NoCapacityError.
    - Si el QR falla (CodiError): libera el hueco (reserva CANCELLED, solicitud CANCELADA)
      y vuelve a lanzar el error.
    - Todo lo demás termina en un solo commit (lo hace create_codi_qr_payment).
    """
    deposit_amount = Decimal(deposit_amount)
    if deposit_amount <= 0:
        raise ValueError("El anticipo debe ser mayor a cero")

    now = now or datetime.now(timezone.utc)
    hold_minutes = get_settings().reservation_hold_minutes

    request = ServiceRequest(
        tenant_id=tenant_id,
        customer_name=customer_name,
        customer_phone=customer_phone,
        customer_email=customer_email,
        service_type=service_type,
        description=description,
        address=address,
        requested_date=requested_date,
        requested_slot_id=requested_slot_id,
        status=RequestStatus.RECIBIDA,
        amount_total=amount_total,
        deposit_amount=deposit_amount,
    )
    db.add(request)
    db.flush()

    reservation: Reservation | None = None
    for _ in range(MAX_HOLD_ATTEMPTS):
        expire_stale_holds(db, tenant_id, now)
        option = find_capacity_for_day(db, tenant_id, requested_date, requested_slot_id, now)
        if option is None:
            break
        candidate = Reservation(
            tenant_id=tenant_id,
            service_request_id=request.id,
            technician_id=option.technician_id,
            slot_id=option.slot_id,
            slot_date=option.day,
            status=ReservationStatus.HOLD,
            expires_at=now + timedelta(minutes=hold_minutes),
        )
        try:
            # Savepoint: si otro cliente tomó el hueco entre la consulta y el insert,
            # el índice único falla y solo se deshace este intento.
            with db.begin_nested():
                db.add(candidate)
                db.flush()
        except IntegrityError:
            continue
        reservation = candidate
        break

    if reservation is None:
        db.rollback()
        raise NoCapacityError("No hay capacidad para la fecha y franja solicitadas")

    request.status = RequestStatus.EN_ESPERA_PAGO

    try:
        payment, qr_image = create_codi_qr_payment(
            db,
            tenant_id=tenant_id,
            amount=deposit_amount,
            concept=(concept or f"Anticipo {service_type}")[:40],
            service_request_id=request.id,
            reservation_id=reservation.id,
        )
    except CodiError:
        # create_codi_qr_payment ya dejó el pago FAILED y confirmó la transacción
        # (con la HOLD adentro): se libera para no bloquear el hueco 10 minutos.
        reservation.status = ReservationStatus.CANCELLED
        request.status = RequestStatus.CANCELADA
        db.commit()
        raise

    return HoldResult(request, reservation, payment, qr_image)