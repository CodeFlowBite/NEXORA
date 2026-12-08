"""Autoprueba del flujo solicitud -> HOLD -> QR -> webhook -> reserva confirmada.

Ejecutar desde la raíz del proyecto (con tu .env cargado):

    python -m scripts.selftest_booking

Usa SQLite en memoria (fuerza DATABASE_URL=sqlite://, ignora tu .env) y un cliente de
pey falso: NO toca Supabase ni pey.
El índice único parcial se recrea con la sintaxis de SQLite para que el
anti doble reserva se pruebe de verdad.
"""
import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

# Nunca tocar la base real: se fuerza SQLite antes de importar la app.
os.environ["DATABASE_URL"] = "sqlite://"

from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.orm import Session

from app.core.db import Base
from app.models import (
    OutboxEvent, Payment, PaymentStatus, RequestStatus, Reservation,
    ReservationStatus, ServiceRequest, Technician, Tenant, TimeSlot,
)
from app.services import booking, payments
from app.services.booking import NoCapacityError, create_request_with_hold
from app.services.capacity import Option
from app.services.capacity_db import expire_stale_holds
from app.services.codi import CodiError

DAY = date(2026, 12, 10)
NOW = datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc)  # 12:00 en CDMX, dos días antes
MIN = timedelta(minutes=1)
FAILS = []


def check(cond, msg):
    print(("  ✔ " if cond else "  ✘ ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeCodi:
    def create_qr(self, **kw):
        return {"id": f"qr-{uuid4().hex}", "qrString": "000201...", "qrImage": "img-base64"}


class BrokenCodi:
    def create_qr(self, **kw):
        raise CodiError(502, "TEST", "falla simulada de pey", "req-test")


def make_engine():
    engine = create_engine("sqlite://")

    # Recomendación de SQLAlchemy para que SAVEPOINT funcione bien con pysqlite.
    @event.listens_for(engine, "connect")
    def _no_autobegin(dbapi_conn, _):
        dbapi_conn.isolation_level = None

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN")

    Base.metadata.create_all(engine)
    with engine.begin() as c:
        c.execute(text("DROP INDEX uq_active_reservation"))
        c.execute(text(
            "CREATE UNIQUE INDEX uq_active_reservation ON reservations "
            "(technician_id, slot_id, slot_date) WHERE status IN ('HOLD', 'CONFIRMED')"
        ))
    return engine


def reservation_of(db, result):
    return db.scalar(select(Reservation).where(Reservation.service_request_id == result.service_request.id))


def pay(db, result, tx, paid_at):
    """Simula el webhook de pey para el QR de esta solicitud."""
    db.refresh(result.payment)
    outcome = payments.handle_codi_qr_payment(db, {
        "codiQrId": result.payment.codi_reference,
        "transactionId": tx,
        "amount": str(result.payment.amount),
        "datePaid": int(paid_at.timestamp()),
    })
    db.commit()
    return outcome


def events(db, event_type):
    return db.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.event_type == event_type))


def new_request(db, tenant, slot, now, name="Cliente"):
    return create_request_with_hold(
        db, tenant_id=tenant.id, customer_name=name, customer_phone="4491234567",
        service_type="Mantenimiento", requested_date=DAY, requested_slot_id=slot.id,
        deposit_amount=Decimal("50.00"), now=now,
    )


def main():
    settings = SimpleNamespace(reservation_hold_minutes=10)
    payments.get_settings = lambda: settings
    booking.get_settings = lambda: settings
    payments.CodiClient = FakeCodi

    # Mismos parámetros que SessionLocal en app/core/db.py
    with Session(make_engine(), autoflush=False, expire_on_commit=False) as db:
        tenant = Tenant(name="Demo", slug="demo")
        db.add(tenant)
        db.flush()
        techs = [Technician(tenant_id=tenant.id, name=n) for n in ("A", "B", "C")]
        slot_a = TimeSlot(tenant_id=tenant.id, label="9-11", start_time=time(9), end_time=time(11))
        slot_b = TimeSlot(tenant_id=tenant.id, label="11-13", start_time=time(11), end_time=time(13))
        db.add_all(techs + [slot_a, slot_b])
        db.commit()

        print("1) Solicitud con HOLD y QR")
        r1 = new_request(db, tenant, slot_a, NOW, "Ana")
        res1 = reservation_of(db, r1)
        check(res1.status == ReservationStatus.HOLD, "reserva en HOLD")
        check(r1.service_request.status == RequestStatus.EN_ESPERA_PAGO, "solicitud EN_ESPERA_PAGO")
        check(r1.payment.status == PaymentStatus.PENDING and r1.payment.reservation_id == res1.id,
              "pago PENDING ligado a la reserva")
        check(r1.qr_image == "img-base64", "devuelve la imagen del QR")

        print("2) Pago dentro de los 10 minutos confirma la reserva")
        check(pay(db, r1, "tx-1", NOW + 3 * MIN) == "confirmed", "webhook procesado")
        db.refresh(res1)
        db.refresh(r1.service_request)
        check(res1.status == ReservationStatus.CONFIRMED, "reserva CONFIRMED")
        check(r1.service_request.status == RequestStatus.CONFIRMADA, "solicitud CONFIRMADA")
        check(events(db, "reservation.confirmed") == 1 and events(db, "payment.confirmed") == 1,
              "eventos en el outbox")

        print("3) Mismo webhook reenviado")
        check(pay(db, r1, "tx-1", NOW + 3 * MIN) == "duplicate", "se ignora (mismo transactionId)")
        check(events(db, "reservation.confirmed") == 1, "no se duplican eventos")

        print("4) Anti doble reserva: 3 técnicos, una franja")
        r2 = new_request(db, tenant, slot_a, NOW, "Beto")
        r3 = new_request(db, tenant, slot_a, NOW, "Carla")
        used = {reservation_of(db, r).technician_id for r in (r1, r2, r3)}
        check(len(used) == 3, "tres solicitudes, tres técnicos distintos")
        try:
            new_request(db, tenant, slot_a, NOW, "Dani")
            check(False, "la cuarta debe fallar")
        except NoCapacityError:
            check(True, "la cuarta lanza NoCapacityError")
        check(db.scalar(select(func.count()).select_from(ServiceRequest)) == 3,
              "la solicitud rechazada no queda guardada")

        print("5) Una HOLD vencida libera el hueco")
        t1 = NOW + 11 * MIN
        r5 = new_request(db, tenant, slot_a, t1, "Eva")
        db.refresh(r2.service_request)
        db.refresh(r3.service_request)
        check(r2.service_request.status == RequestStatus.EXPIRADA
              and r3.service_request.status == RequestStatus.EXPIRADA, "solicitudes vencidas -> EXPIRADA")
        check(reservation_of(db, r5).status == ReservationStatus.HOLD, "Eva consigue el hueco")

        print("6) Pago tardío (después de vencer la reserva)")
        out = pay(db, r5, "tx-5", t1 + 12 * MIN)
        db.refresh(r5.service_request)
        db.refresh(r5.payment)
        check(out == "paid_without_reservation", "resultado paid_without_reservation")
        check(r5.service_request.status == RequestStatus.PAGO_SIN_RESERVA, "solicitud PAGO_SIN_RESERVA")
        check(r5.payment.status == PaymentStatus.CONFIRMED, "el pago queda CONFIRMED (el dinero llegó)")
        check(events(db, "payment.without_reservation") == 1, "alerta en el outbox")
        check(reservation_of(db, r5).status == ReservationStatus.EXPIRED, "el hueco queda libre")

        print("7) Pagó a tiempo, pero el webhook llegó tarde y la reserva ya estaba EXPIRED")
        t2 = NOW + 40 * MIN
        r7 = new_request(db, tenant, slot_a, t2, "Fer")
        check(expire_stale_holds(db, tenant.id, t2 + 11 * MIN) == 1, "la tarea expira la HOLD")
        db.commit()
        out = pay(db, r7, "tx-7", t2 + 5 * MIN)
        db.refresh(r7.service_request)
        check(out == "confirmed" and r7.service_request.status == RequestStatus.CONFIRMADA,
              "se revive y se confirma (pagó a tiempo)")

        print("8) Reintento cuando otro cliente gana la carrera por el hueco")
        t3 = NOW + 70 * MIN
        real = booking.find_capacity_for_day
        calls = []

        def stale_then_real(db_, tenant_id, day, slot_id, now_):
            calls.append(1)
            if len(calls) == 1:  # primera consulta: devuelve un hueco que ya está tomado
                return Option(reservation_of(db, r1).technician_id, slot_a.id, DAY)
            return real(db_, tenant_id, day, slot_id, now_)

        booking.find_capacity_for_day = stale_then_real
        try:
            r8 = new_request(db, tenant, slot_a, t3, "Gus")
        finally:
            booking.find_capacity_for_day = real
        check(len(calls) == 2, "el índice único rechazó el primer intento y reintentó")
        check(reservation_of(db, r8).technician_id != reservation_of(db, r1).technician_id,
              "terminó con otro técnico")

        print("9) Falla pey: se libera el hueco")
        payments.CodiClient = BrokenCodi
        t4 = NOW + 90 * MIN
        try:
            new_request(db, tenant, slot_a, t4, "Hugo")
            check(False, "debe propagar CodiError")
        except CodiError:
            check(True, "propaga CodiError")
        payments.CodiClient = FakeCodi
        hugo = db.scalar(select(ServiceRequest).where(ServiceRequest.customer_name == "Hugo"))
        check(hugo.status == RequestStatus.CANCELADA, "solicitud CANCELADA")
        check(reservation_of(db, SimpleNamespace(service_request=hugo)).status == ReservationStatus.CANCELLED,
              "reserva CANCELLED")
        check(db.scalar(select(Payment.status).where(Payment.service_request_id == hugo.id)) == PaymentStatus.FAILED,
              "pago FAILED")
        r9 = new_request(db, tenant, slot_a, t4, "Ines")
        check(reservation_of(db, r9).status == ReservationStatus.HOLD, "el hueco quedó libre para otro cliente")

        print("10) Pagó a tiempo, pero otro cliente ya tomó el hueco (franja B, un solo técnico)")
        for t in techs[1:]:
            t.is_active = False
        db.commit()
        t5 = NOW + 120 * MIN
        r10 = new_request(db, tenant, slot_b, t5, "Jaime")
        expire_stale_holds(db, tenant.id, t5 + 11 * MIN)
        db.commit()
        r11 = new_request(db, tenant, slot_b, t5 + 11 * MIN, "Karla")
        check(reservation_of(db, r11).status == ReservationStatus.HOLD, "Karla toma el hueco liberado")
        out = pay(db, r10, "tx-10", t5 + 5 * MIN)
        db.refresh(r10.service_request)
        check(out == "paid_without_reservation"
              and r10.service_request.status == RequestStatus.PAGO_SIN_RESERVA,
              "Jaime queda en PAGO_SIN_RESERVA (no se pisa la reserva de Karla)")
        check(reservation_of(db, r11).status == ReservationStatus.HOLD, "la reserva de Karla sigue intacta")
        db.expire_all()
        check(db.get(Payment, r10.payment.id).status == PaymentStatus.CONFIRMED
              and db.get(Payment, r10.payment.id).codi_transaction_id == "tx-10",
              "el pago de Jaime queda CONFIRMED en la base de datos")

    print()
    if FAILS:
        print(f"FALLARON {len(FAILS)} comprobaciones")
        sys.exit(1)
    print("Todo OK")


if __name__ == "__main__":
    main()
