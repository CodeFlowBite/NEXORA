"""Hoja de trabajo: se crea al confirmarse el pago, una sola vez, sin romper el pago."""
import uuid
from datetime import date, time
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.db import Base
from app.models import (
    OutboxEvent,
    Payment,
    PaymentStatus,
    RequestStatus,
    Reservation,
    ReservationStatus,
    ServiceRequest,
    Technician,
    Tenant,
    TimeSlot,
    WorkOrder,
)
from app.services.work_orders import create_work_order_for_payment, get_work_order


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)() as session:
        yield session


def _setup(db, reservation_status=ReservationStatus.CONFIRMED, slug="n"):
    t = Tenant(name="N", slug=slug)
    db.add(t)
    db.flush()
    tech = Technician(tenant_id=t.id, name="Técnico 1")
    slot = TimeSlot(tenant_id=t.id, label="09:00-11:00", start_time=time(9), end_time=time(11))
    db.add_all([tech, slot])
    db.flush()
    sr = ServiceRequest(
        tenant_id=t.id, customer_name="Ana", customer_phone="4491234567", customer_email="a@b.co",
        service_type="mant_aire", description="gotea", address="Calle 1 #23",
        requested_date=date(2026, 12, 11), status=RequestStatus.CONFIRMADA,
    )
    db.add(sr)
    db.flush()
    res = Reservation(
        tenant_id=t.id, service_request_id=sr.id, technician_id=tech.id, slot_id=slot.id,
        slot_date=date(2026, 12, 11), status=reservation_status,
    )
    db.add(res)
    db.flush()
    pay = Payment(
        tenant_id=t.id, service_request_id=sr.id, reservation_id=res.id,
        amount=Decimal("255.00"), status=PaymentStatus.CONFIRMED,
    )
    db.add(pay)
    db.flush()
    return t, sr, res, pay


def _count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_crea_hoja_con_datos_y_eventos(db):
    t, sr, res, pay = _setup(db)
    wo = create_work_order_for_payment(db, pay)
    assert wo is not None and wo.folio.startswith("OT-") and len(wo.folio) == 11
    assert (wo.customer_name, wo.customer_phone, wo.address) == ("Ana", "4491234567", "Calle 1 #23")
    assert wo.technician_id == res.technician_id and wo.scheduled_date == date(2026, 12, 11)
    assert wo.service_type == "mant_aire" and wo.status == "PROGRAMADA" and wo.payment_id == pay.id
    types = sorted(e.event_type for e in db.scalars(select(OutboxEvent)))
    assert types == ["customer.notification", "work_order.created"]
    note = next(e for e in db.scalars(select(OutboxEvent)) if e.event_type == "customer.notification")
    assert note.payload["channel"] == "pantalla" and note.payload["folio"] == wo.folio


def test_es_idempotente(db):
    _, sr, _, pay = _setup(db)
    a = create_work_order_for_payment(db, pay)
    b = create_work_order_for_payment(db, pay)
    assert a.id == b.id and _count(db, WorkOrder) == 1 and _count(db, OutboxEvent) == 2
    assert get_work_order(db, sr.id).id == a.id


def test_no_crea_si_la_reserva_no_esta_confirmada(db):
    _, _, _, pay = _setup(db, reservation_status=ReservationStatus.EXPIRED)
    assert create_work_order_for_payment(db, pay) is None
    assert _count(db, WorkOrder) == 0 and _count(db, OutboxEvent) == 0


def test_pago_sin_solicitud_no_crea_nada(db):
    t, _, _, _ = _setup(db)
    loose = Payment(tenant_id=t.id, amount=Decimal("1.00"), status=PaymentStatus.CONFIRMED)
    db.add(loose)
    db.flush()
    assert create_work_order_for_payment(db, loose) is None


def test_un_fallo_no_pierde_el_pago(db, monkeypatch):
    _, _, _, pay = _setup(db)
    first = create_work_order_for_payment(db, pay)
    _, _, _, other_pay = _setup(db, slug="m")
    # Fuerza un fallo real al insertar: folio duplicado (columna única).
    monkeypatch.setattr("app.services.work_orders._folio", lambda _id: first.folio)
    assert create_work_order_for_payment(db, other_pay) is None
    assert db.get(Payment, other_pay.id).status == PaymentStatus.CONFIRMED  # el pago sigue intacto
    assert _count(db, WorkOrder) == 1
