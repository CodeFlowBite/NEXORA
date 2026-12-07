"""Motor de capacidad de NEXORA.

Python puro: no importa SQLAlchemy ni FastAPI. Recibe datos ya cargados
(técnicos, franjas, reservas existentes) y decide qué hay disponible.
Así se prueba con pytest sin base de datos y es determinista.

Regla central (Capacity-to-Execution): un hueco (técnico, fecha, franja)
está ocupado si tiene una reserva CONFIRMED, o una HOLD que aún no vence.
Una HOLD vencida cuenta como libre aunque nadie la haya marcado EXPIRED
todavía (la tarea de expiración puede ir con retraso).
"""
from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

Id = Hashable  # int en las pruebas, uuid.UUID en la base de datos

HOLD = "HOLD"
CONFIRMED = "CONFIRMED"
ACTIVE_STATUSES = (HOLD, CONFIRMED)


@dataclass(frozen=True)
class Technician:
    id: Id
    active: bool = True


@dataclass(frozen=True)
class Slot:
    id: Id
    start: time
    end: time
    active: bool = True


@dataclass(frozen=True)
class Booking:
    """Reserva existente (equivale a una fila de `reservations`)."""
    technician_id: Id
    slot_id: Id
    day: date
    status: str
    hold_expires_at: datetime | None = None  # aware (con zona horaria)


@dataclass(frozen=True)
class Option:
    """Un hueco asignable: este técnico, esta franja, esta fecha."""
    technician_id: Id
    slot_id: Id
    day: date


def as_aware(dt: datetime | None) -> datetime | None:
    """PostgreSQL devuelve fechas con zona; una fecha sin zona se trata como UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _is_blocking(b: Booking, now: datetime) -> bool:
    """¿Esta reserva ocupa el hueco ahora mismo?"""
    if b.status == CONFIRMED:
        return True
    if b.status == HOLD:
        # HOLD sin fecha de vencimiento: por seguridad se considera vigente.
        return b.hold_expires_at is None or b.hold_expires_at > now
    return False  # EXPIRED, CANCELLED, etc.


def _slot_is_bookable(
    slot: Slot, day: date, now: datetime, tz: ZoneInfo, min_lead: timedelta
) -> bool:
    """La franja debe estar activa y empezar con al menos `min_lead` de anticipación."""
    if not slot.active:
        return False
    slot_start = datetime.combine(day, slot.start, tzinfo=tz)
    return slot_start >= now.astimezone(tz) + min_lead


def available_options(
    *,
    day: date,
    technicians: list[Technician],
    slots: list[Slot],
    bookings: list[Booking],
    now: datetime,
    tz: str = "America/Mexico_City",
    min_lead_minutes: int = 60,
    slot_id: Id | None = None,
) -> list[Option]:
    """Todos los huecos libres de `day`, ordenados por franja y técnico.

    - `slot_id`: si se da, solo considera esa franja.
    - `now` debe ser aware (con tzinfo); se inyecta para poder probar.
    - Solo mira reservas de ese día.
    """
    if now.tzinfo is None:
        raise ValueError("`now` debe tener zona horaria")
    zone = ZoneInfo(tz)
    min_lead = timedelta(minutes=min_lead_minutes)

    busy = {
        (b.technician_id, b.slot_id)
        for b in bookings
        if b.day == day and _is_blocking(b, now)
    }

    options: list[Option] = []
    for slot in sorted(slots, key=lambda s: (s.start, s.id)):
        if slot_id is not None and slot.id != slot_id:
            continue
        if not _slot_is_bookable(slot, day, now, zone, min_lead):
            continue
        for tech in sorted(technicians, key=lambda t: t.id):
            if tech.active and (tech.id, slot.id) not in busy:
                options.append(Option(tech.id, slot.id, day))
    return options


def pick_option(
    options: list[Option],
    *,
    day: date,
    bookings: list[Booking],
    now: datetime,
    slot_id: Id | None = None,
) -> Option | None:
    """Elige UN hueco de forma determinista.

    Estrategia: el técnico con menos carga ese día (reservas vigentes);
    empate → menor id de técnico. Si `slot_id` es None, entre franjas
    se prefiere la más temprana.
    """
    candidates = [o for o in options if slot_id is None or o.slot_id == slot_id]
    if not candidates:
        return None

    load: dict[Id, int] = {}
    for b in bookings:
        if b.day == day and _is_blocking(b, now):
            load[b.technician_id] = load.get(b.technician_id, 0) + 1

    # `options` ya viene ordenado por franja (hora) y técnico; min() es estable
    # respecto a ese orden, así que el desempate por franja temprana se conserva.
    first_slot_id = candidates[0].slot_id
    pool = candidates if slot_id is not None else [
        o for o in candidates if o.slot_id == first_slot_id
    ]
    return min(pool, key=lambda o: (load.get(o.technician_id, 0), o.technician_id))


def find_capacity(
    *,
    day: date,
    technicians: list[Technician],
    slots: list[Slot],
    bookings: list[Booking],
    now: datetime,
    tz: str = "America/Mexico_City",
    min_lead_minutes: int = 60,
    slot_id: Id | None = None,
) -> Option | None:
    """Atajo: ¿hay capacidad para esta solicitud? Devuelve el hueco o None."""
    options = available_options(
        day=day, technicians=technicians, slots=slots, bookings=bookings,
        now=now, tz=tz, min_lead_minutes=min_lead_minutes, slot_id=slot_id,
    )
    return pick_option(options, day=day, bookings=bookings, now=now, slot_id=slot_id)