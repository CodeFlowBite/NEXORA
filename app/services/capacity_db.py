"""Adaptador: lee la base de datos y alimenta al motor de capacidad.

El motor (capacity.py) no sabe de SQLAlchemy; este módulo es el único puente.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import (
    RequestStatus,
    Reservation,
    ReservationStatus,
    ServiceRequest,
    Technician as TechnicianRow,
    Tenant,
    TimeSlot,
)
from app.services import capacity
from app.services.capacity import Booking, Option, Slot, Technician, as_aware


def expire_stale_holds(
    db: Session, tenant_id: uuid.UUID | None = None, now: datetime | None = None
) -> int:
    """Marca EXPIRED las HOLD vencidas y EXPIRADA su solicitud (si seguía esperando pago).

    Devuelve cuántas reservas expiró. Con tenant_id=None revisa todos los negocios
    (útil para una tarea periódica). No hace commit.

    Hay que llamarlo antes de insertar una HOLD nueva: el índice único parcial
    sigue viendo como activa una HOLD vencida que nadie ha marcado, y bloquearía
    el insert aunque el motor ya la considere libre.
    """
    now = now or datetime.now(timezone.utc)
    stmt = select(Reservation.id, Reservation.service_request_id).where(
        Reservation.status == ReservationStatus.HOLD,
        Reservation.expires_at.is_not(None),
        Reservation.expires_at <= now,
    )
    if tenant_id is not None:
        stmt = stmt.where(Reservation.tenant_id == tenant_id)
    rows = db.execute(stmt).all()
    if not rows:
        return 0
    db.execute(
        update(Reservation)
        .where(Reservation.id.in_([r.id for r in rows]))
        .values(status=ReservationStatus.EXPIRED)
    )
    db.execute(
        update(ServiceRequest)
        .where(
            ServiceRequest.id.in_([r.service_request_id for r in rows]),
            ServiceRequest.status == RequestStatus.EN_ESPERA_PAGO,
        )
        .values(status=RequestStatus.EXPIRADA)
    )
    return len(rows)


def find_capacity_for_day(
    db: Session,
    tenant_id: uuid.UUID,
    day: date,
    slot_id: uuid.UUID | None = None,
    now: datetime | None = None,
    min_lead_minutes: int = 60,
) -> Option | None:
    """¿Hay capacidad ese día (y franja, si se pidió)? Devuelve el hueco o None.

    Solo lectura: no reserva nada. Quien crea la HOLD debe manejar el choque
    con el índice único (otra solicitud pudo tomar el hueco entre la consulta
    y el insert) volviendo a llamar a esta función.
    """
    now = now or datetime.now(timezone.utc)

    tz = db.scalar(select(Tenant.timezone).where(Tenant.id == tenant_id))
    if tz is None:
        raise ValueError(f"Negocio inexistente: {tenant_id}")

    technicians = [
        Technician(id=t.id, active=t.is_active)
        for t in db.scalars(select(TechnicianRow).where(TechnicianRow.tenant_id == tenant_id))
    ]
    slots = [
        Slot(id=s.id, start=s.start_time, end=s.end_time, active=s.is_active)
        for s in db.scalars(select(TimeSlot).where(TimeSlot.tenant_id == tenant_id))
    ]
    bookings = [
        Booking(
            technician_id=r.technician_id,
            slot_id=r.slot_id,
            day=r.slot_date,
            status=r.status,
            hold_expires_at=as_aware(r.expires_at),
        )
        for r in db.scalars(
            select(Reservation).where(
                Reservation.tenant_id == tenant_id,
                Reservation.slot_date == day,
                Reservation.status.in_(capacity.ACTIVE_STATUSES),
            )
        )
    ]

    return capacity.find_capacity(
        day=day,
        technicians=technicians,
        slots=slots,
        bookings=bookings,
        now=now,
        tz=tz,
        min_lead_minutes=min_lead_minutes,
        slot_id=slot_id,
    )