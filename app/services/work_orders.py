"""Hoja de trabajo: se genera cuando el anticipo queda confirmado.

Se invoca desde payments.handle_codi_qr_payment, así que cubre por igual el pago real
(webhook de pey) y el simulado. No hace commit: va en la misma transacción del pago.

Notificación al cliente: por ahora no se envía nada. Se deja un evento `customer.notification`
en el outbox (canal "pantalla") y la pantalla de estado muestra la hoja y el folio. Cuando
exista un procesador del outbox, ese evento es el que enviará correo o WhatsApp.
"""
from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    OutboxEvent,
    Payment,
    Reservation,
    ReservationStatus,
    ServiceRequest,
    WorkOrder,
)

logger = logging.getLogger(__name__)


def _folio(order_id: uuid.UUID) -> str:
    return f"OT-{order_id.hex[:8].upper()}"


def get_work_order(db: Session, service_request_id: uuid.UUID) -> WorkOrder | None:
    return db.scalar(select(WorkOrder).where(WorkOrder.service_request_id == service_request_id))


def create_work_order_for_payment(db: Session, payment: Payment) -> WorkOrder | None:
    """Crea la hoja de trabajo de un pago confirmado. Idempotente y a prueba de fallos.

    Devuelve None si no corresponde (pago sin solicitud, reserva no confirmada) o si falló
    la creación: un error aquí nunca debe perder ni revertir el pago ya confirmado.
    """
    if payment.service_request_id is None or payment.reservation_id is None:
        return None

    existing = get_work_order(db, payment.service_request_id)
    if existing is not None:
        return existing

    request = db.get(ServiceRequest, payment.service_request_id)
    reservation = db.get(Reservation, payment.reservation_id)
    if request is None or reservation is None or reservation.status != ReservationStatus.CONFIRMED:
        return None

    order_id = uuid.uuid4()
    order = WorkOrder(
        id=order_id,
        tenant_id=payment.tenant_id,
        folio=_folio(order_id),
        service_request_id=request.id,
        reservation_id=reservation.id,
        payment_id=payment.id,
        technician_id=reservation.technician_id,
        slot_id=reservation.slot_id,
        scheduled_date=reservation.slot_date,
        service_type=request.service_type,
        customer_name=request.customer_name,
        customer_phone=request.customer_phone,
        address=request.address,
        description=request.description,
    )
    try:
        with db.begin_nested():  # savepoint: si falla, el pago confirmado se conserva
            db.add(order)
            db.flush()
            db.add(
                OutboxEvent(
                    tenant_id=payment.tenant_id,
                    aggregate_type="work_order",
                    aggregate_id=str(order.id),
                    event_type="work_order.created",
                    payload={"folio": order.folio, "service_request_id": str(request.id)},
                )
            )
            db.add(
                OutboxEvent(
                    tenant_id=payment.tenant_id,
                    aggregate_type="work_order",
                    aggregate_id=str(order.id),
                    event_type="customer.notification",
                    payload={
                        "channel": "pantalla",
                        "kind": "work_order_created",
                        "folio": order.folio,
                        "service_request_id": str(request.id),
                        "customer_phone": request.customer_phone,
                        "customer_email": request.customer_email,
                    },
                )
            )
    except Exception:
        logger.exception("No se pudo crear la hoja de trabajo del pago %s", payment.id)
        return None
    return order
