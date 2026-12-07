from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.services.capacity import (
    CONFIRMED, HOLD, Booking, Slot, Technician,
    available_options, find_capacity,
)

TZ = ZoneInfo("America/Mexico_City")
DAY = date(2026, 12, 10)
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=TZ)  # dos días antes: sin problema de anticipación

TECHS = [Technician(1), Technician(2), Technician(3)]
SLOTS = [
    Slot(1, time(9), time(11)),
    Slot(2, time(11), time(13)),
    Slot(3, time(14), time(16)),
    Slot(4, time(16), time(18)),
]


def booking(tech, slot, status=CONFIRMED, expires=None, day=DAY):
    return Booking(tech, slot, day, status, expires)


def run(bookings=(), **kw):
    args = dict(day=DAY, technicians=TECHS, slots=SLOTS, bookings=list(bookings), now=NOW)
    args.update(kw)
    return find_capacity(**args)


def options(bookings=(), **kw):
    args = dict(day=DAY, technicians=TECHS, slots=SLOTS, bookings=list(bookings), now=NOW)
    args.update(kw)
    return available_options(**args)


def test_sin_reservas_todo_disponible():
    assert len(options()) == 3 * 4


def test_confirmed_bloquea_el_hueco():
    ops = options([booking(1, 1)], slot_id=1)
    assert {o.technician_id for o in ops} == {2, 3}


def test_hold_vigente_bloquea():
    exp = NOW + timedelta(minutes=5)
    ops = options([booking(1, 1, HOLD, exp)], slot_id=1)
    assert 1 not in {o.technician_id for o in ops}


def test_hold_vencido_libera_aunque_siga_como_hold():
    exp = NOW - timedelta(minutes=1)
    ops = options([booking(1, 1, HOLD, exp)], slot_id=1)
    assert 1 in {o.technician_id for o in ops}


@pytest.mark.parametrize("status", ["EXPIRED", "CANCELLED"])
def test_reservas_inactivas_no_bloquean(status):
    assert len(options([booking(1, 1, status)], slot_id=1)) == 3


def test_reserva_de_otro_dia_no_bloquea():
    other = booking(1, 1, day=DAY + timedelta(days=1))
    assert len(options([other], slot_id=1)) == 3


def test_tecnico_inactivo_no_se_asigna():
    techs = [Technician(1, active=False), Technician(2)]
    ops = options(technicians=techs, slot_id=1)
    assert [o.technician_id for o in ops] == [2]


def test_franja_inactiva_no_se_ofrece():
    slots = [Slot(1, time(9), time(11), active=False), Slot(2, time(11), time(13))]
    assert {o.slot_id for o in options(slots=slots)} == {2}


def test_sin_capacidad_devuelve_none():
    full = [booking(t.id, 1) for t in TECHS]
    assert run(full, slot_id=1) is None


def test_franja_inexistente_devuelve_none():
    assert run(slot_id=99) is None


def test_balancea_carga_entre_tecnicos():
    # El técnico 1 ya tiene 2 trabajos ese día; el 2, uno; el 3, ninguno.
    bookings = [booking(1, 2), booking(1, 3), booking(2, 4)]
    assert run(bookings, slot_id=1).technician_id == 3


def test_empate_de_carga_gana_menor_id():
    assert run(slot_id=1).technician_id == 1


def test_sin_franja_pedida_elige_la_mas_temprana_libre():
    full_first = [booking(t.id, 1) for t in TECHS]
    assert run(full_first).slot_id == 2


def test_anticipacion_minima_el_mismo_dia():
    now = datetime(2026, 12, 10, 8, 30, tzinfo=TZ)
    # Con 60 min de anticipación, la franja de las 9:00 ya no se puede reservar.
    ops = options(now=now, min_lead_minutes=60)
    assert 1 not in {o.slot_id for o in ops}
    assert 2 in {o.slot_id for o in ops}


def test_anticipacion_respeta_zona_horaria_del_negocio():
    # 15:30 UTC = 09:30 en CDMX (UTC-6): la franja de las 9:00 ya pasó.
    now_utc = datetime(2026, 12, 10, 15, 30, tzinfo=ZoneInfo("UTC"))
    ops = options(now=now_utc, min_lead_minutes=0)
    assert 1 not in {o.slot_id for o in ops}


def test_now_sin_zona_horaria_falla():
    with pytest.raises(ValueError):
        options(now=datetime(2026, 12, 8, 12, 0))


def test_dos_solicitudes_seguidas_no_se_asignan_el_mismo_hueco():
    first = run(slot_id=1)
    second = run([booking(first.technician_id, first.slot_id)], slot_id=1)
    assert second.technician_id != first.technician_id