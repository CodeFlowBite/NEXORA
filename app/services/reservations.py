"""Confirmación de reservas cuando llega un pago.

Regla (acordada): si el pago llega y la reserva sigue vigente, pasa a CONFIRMED
y la solicitud a CONFIRMADA. Si ya no se puede confirmar, la solicitud queda en
PAGO_SIN_RESERVA y se emite un evento para alertar al negocio, que decide qué hacer
(reasignar, devolver, etc.). El pago se queda CONFIRMED: el dinero sí llegó.

"A tiempo" se mide con la hora real del pago (`payment.paid_at`, que viene de
`datePaid` de pey), no con la hora a la que llegó el webhook. Así un webhook
retrasado no le quita la reserva a quien pagó dentro de los 10 minutos.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    OutboxEvent,
    Payment,
    RequestStatus,
    Reservation,
    ReservationStatus,
    ServiceRequest,
)
from app.services.capacity import as_aware

# Resultados posibles de confirm_reservation_for_payment
RESERVATION_CONFIRMED = "reservation_confirmed"
PAID_WITHOUT_RESERVATION = "paid_without_reservation"
NO_RESERVATION = "no_reservation"  # pagos de prueba, sin reserva ligada


def _emit(db: Session, tenant_id: uuid.UUID, aggregate_type: str, aggregate_id, event_type: str, payload: dict):
    db.add(
        OutboxEvent(
            tenant_id=tenant_id,
            aggregate_type=aggregate_type,
            aggregate_id=str(aggregate_id),
            event_type=event_type,
            payload=payload,
        )
    )


def confirm_reservation_for_payment(
    db: Session, payment: Payment, now: datetime | None = None
) -> str:
    """Confirma la reserva ligada al pago, o marca PAGO_SIN_RESERVA. No hace commit.

    Idempotente: si la reserva ya estaba CONFIRMED, no cambia nada.
    """
    now = now or datetime.now(timezone.utc)

    if payment.reservation_id is None:
        return NO_RESERVATION

    # Bloquea la fila para serializar contra la expiración de HOLD (en PostgreSQL).
    reservation = db.scalar(
        select(Reservation).where(Reservation.id == payment.reservation_id).with_for_update()
    )
    if reservation is None:
        return NO_RESERVATION
    request = db.get(ServiceRequest, reservation.service_request_id)

    if reservation.status == ReservationStatus.CONFIRMED:
        return RESERVATION_CONFIRMED

    paid_at = as_aware(payment.paid_at) or now
    deadline = as_aware(reservation.expires_at)
    in_time = deadline is None or paid_at <= deadline

    if in_time and reservation.status in (ReservationStatus.HOLD, ReservationStatus.EXPIRED):
        # Si estaba EXPIRED (la tarea la marcó antes de que llegara el webhook),
        # se intenta revivirla; el índice único falla si otro cliente ya tomó el hueco.
        try:
            with db.begin_nested():
                reservation.status = ReservationStatus.CONFIRMED
                reservation.expires_at = None
                db.flush()
        except IntegrityError:
            db.refresh(reservation)
        else:
            request.status = RequestStatus.CONFIRMADA
            _emit(
                db, reservation.tenant_id, "reservation", reservation.id, "reservation.confirmed",
                {
                    "reservation_id": str(reservation.id),
                    "service_request_id": str(request.id),
                    "payment_id": str(payment.id),
                },
            )
            return RESERVATION_CONFIRMED

    # No se pudo confirmar: pago tardío, reserva cancelada o hueco ya tomado.
    if reservation.status == ReservationStatus.HOLD:
        reservation.status = ReservationStatus.EXPIRED  # libera el hueco
    request.status = RequestStatus.PAGO_SIN_RESERVA
    _emit(
        db, reservation.tenant_id, "payment", payment.id, "payment.without_reservation",
        {
            "payment_id": str(payment.id),
            "service_request_id": str(request.id),
            "reservation_id": str(reservation.id),
            "reservation_status": reservation.status,
            "paid_at": paid_at.isoformat(),
            "reservation_expired_at": deadline.isoformat() if deadline else None,
        },
    )
    return PAID_WITHOUT_RESERVATION