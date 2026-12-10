"""Autoprueba del webhook de pey (POST /webhooks/codi) con firmas reales de Standard Webhooks.

Ejecutar desde la raíz del proyecto:

    python -m scripts.selftest_webhooks

Usa SQLite en memoria (fuerza DATABASE_URL=sqlite://, ignora tu .env) y un cliente de
pey falso: NO toca Supabase ni pey. Corre el router real (app/routers/webhooks.py),
payments.handle_codi_qr_payment real y reservations real.

Escenarios:
  1) Primer intento falla a mitad de camino -> 500, el evento queda sin procesar.
  2) Envío falsificado (firma inválida) con el mismo webhook-id -> 401 y NO modifica el
     evento original; se guarda aparte, sin webhook_id.
  3) Reintento legítimo con el mismo webhook-id -> se procesa y confirma el pago/reserva.
  4) Mismo webhook-id otra vez -> duplicado, sin cambios.
  5) Mismo transactionId con otro webhook-id -> duplicado, sin eventos extra.
"""
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

# Nunca tocar la base real: se fuerza SQLite antes de importar la app.
os.environ["DATABASE_URL"] = "sqlite://"

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from standardwebhooks.webhooks import Webhook

from app.core.db import Base, get_db
from app.models import (
    OutboxEvent, Payment, PaymentStatus, RequestStatus, Reservation,
    ReservationStatus, ServiceRequest, Technician, Tenant, TimeSlot, WebhookEvent,
)
from app.routers import webhooks as webhooks_router
from datetime import time

SECRET = "whsec_" + "dGVzdC1zZWNyZXQtZGUtbGEtYXV0b3BydWViYQ=="  # secreto de prueba (base64)
OTHER_SECRET = "whsec_" + "b3RybyBzZWNyZXRvIGRpc3RpbnRvIHBhcmEgZmFsc2lmaWNhcg=="
FAILS = []


def check(cond, msg):
    print(("  ✔ " if cond else "  ✘ ") + msg)
    if not cond:
        FAILS.append(msg)


def make_engine():
    # StaticPool + check_same_thread=False: el TestClient atiende en otro hilo.
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    # Mismos ajustes que selftest_booking para que SAVEPOINT funcione con pysqlite.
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


def sign_headers(body: str, msg_id: str, secret: str = SECRET) -> dict:
    """Cabeceras Standard Webhooks tal como las enviaría pey (timestamp = ahora)."""
    now = datetime.now(timezone.utc)
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(int(now.timestamp())),
        "webhook-signature": Webhook(secret).sign(msg_id, now, body),
        "content-type": "application/json",
    }


def count(engine, model, *where):
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


def main():
    engine = make_engine()

    # El router lee el secreto con su propio get_settings: se sustituye por uno de prueba.
    webhooks_router.get_settings = lambda: SimpleNamespace(codi_webhook_secret=SECRET)

    def override_get_db():
        db = Session(engine, autoflush=False, expire_on_commit=False)  # como SessionLocal
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(webhooks_router.router)
    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)

    # --- Datos: una solicitud en espera de pago, con HOLD vigente y pago PENDING ---
    now = datetime.now(timezone.utc)
    with Session(engine, autoflush=False, expire_on_commit=False) as db:
        tenant = Tenant(name="Demo", slug="demo")
        db.add(tenant)
        db.flush()
        tech = Technician(tenant_id=tenant.id, name="A")
        slot = TimeSlot(tenant_id=tenant.id, label="9-11", start_time=time(9), end_time=time(11))
        db.add_all([tech, slot])
        db.flush()
        req = ServiceRequest(
            tenant_id=tenant.id, customer_name="Ana", customer_phone="4491234567",
            service_type="mant_aire", requested_date=date.today() + timedelta(days=2),
            requested_slot_id=slot.id, status=RequestStatus.EN_ESPERA_PAGO,
            amount_total=Decimal("850.00"), deposit_amount=Decimal("50.00"),
        )
        db.add(req)
        db.flush()
        res = Reservation(
            tenant_id=tenant.id, service_request_id=req.id, technician_id=tech.id,
            slot_id=slot.id, slot_date=req.requested_date, status=ReservationStatus.HOLD,
            expires_at=now + timedelta(minutes=10),
        )
        db.add(res)
        db.flush()
        pay = Payment(
            tenant_id=tenant.id, service_request_id=req.id, reservation_id=res.id,
            amount=Decimal("50.00"), currency="MXN", status=PaymentStatus.PENDING,
            codi_reference="qr-selftest-1", expires_at=now + timedelta(minutes=10),
        )
        db.add(pay)
        db.commit()
        pay_id, res_id, req_id = pay.id, res.id, req.id

    # Cuerpo con los campos que payments.handle_codi_qr_payment espera.
    # OJO: es la forma que el código ASUME; el payload real de pey se verifica en la prueba 4.
    body = json.dumps({
        "type": "codi.qr.payment_received",
        "codiQrId": "qr-selftest-1",
        "transactionId": "tx-selftest-1",
        "amount": "50.00",
        "datePaid": int(now.timestamp()),
        "metadata": {"externalMetadata": {"payment_id": str(pay_id)}},
    })

    def state():
        with Session(engine) as s:
            return (
                s.get(Payment, pay_id).status,
                s.get(Reservation, res_id).status,
                s.get(ServiceRequest, req_id).status,
            )

    # ------------------------------------------------------------------
    print("1) El primer intento falla a mitad de camino")
    real_handler = webhooks_router.handle_codi_qr_payment

    def exploding_handler(db, payload):
        raise RuntimeError("falla simulada al procesar")

    webhooks_router.handle_codi_qr_payment = exploding_handler
    try:
        r = client.post("/webhooks/codi", content=body, headers=sign_headers(body, "msg-1"))
    finally:
        webhooks_router.handle_codi_qr_payment = real_handler
    check(r.status_code == 500, "responde 500 para que pey reintente")
    with Session(engine) as s:
        ev = s.scalar(select(WebhookEvent).where(WebhookEvent.webhook_id == "msg-1"))
        check(ev is not None and ev.signature_valid is True, "el evento queda guardado con firma válida")
        check(ev is not None and ev.processed_at is None, "el evento queda SIN procesar")
    check(state() == (PaymentStatus.PENDING, ReservationStatus.HOLD, RequestStatus.EN_ESPERA_PAGO),
          "pago, reserva y solicitud siguen intactos")

    # ------------------------------------------------------------------
    print("2) Envío falsificado con el mismo webhook-id")
    forged_body = json.dumps({
        "type": "codi.qr.payment_received", "codiQrId": "qr-selftest-1",
        "transactionId": "tx-falso", "amount": "50.00", "datePaid": int(now.timestamp()),
    })
    r = client.post("/webhooks/codi", content=forged_body,
                    headers=sign_headers(forged_body, "msg-1", secret=OTHER_SECRET))
    check(r.status_code == 401, "responde 401")
    with Session(engine) as s:
        original = s.scalar(select(WebhookEvent).where(WebhookEvent.webhook_id == "msg-1"))
        check(original.body == body and original.signature_valid is True and original.processed_at is None,
              "el evento original NO se modificó")
        forged = s.scalars(select(WebhookEvent).where(WebhookEvent.signature_valid.is_(False))).all()
        check(len(forged) == 1 and forged[0].webhook_id is None and forged[0].body == forged_body,
              "lo falsificado se guardó aparte, sin webhook_id")
    check(state()[0] == PaymentStatus.PENDING, "el pago sigue PENDING")

    # ------------------------------------------------------------------
    print("3) Reintento legítimo (mismo webhook-id, firma válida)")
    r = client.post("/webhooks/codi", content=body, headers=sign_headers(body, "msg-1"))
    check(r.status_code == 200 and r.json().get("result") == "confirmed", "se procesa: resultado 'confirmed'")
    check(state() == (PaymentStatus.CONFIRMED, ReservationStatus.CONFIRMED, RequestStatus.CONFIRMADA),
          "pago CONFIRMED, reserva CONFIRMED, solicitud CONFIRMADA")
    with Session(engine) as s:
        p = s.get(Payment, pay_id)
        check(p.codi_transaction_id == "tx-selftest-1" and p.paid_at is not None,
              "el pago guarda transactionId y paid_at")
        ev = s.scalar(select(WebhookEvent).where(WebhookEvent.webhook_id == "msg-1"))
        check(ev.processed_at is not None and ev.event_type == "codi.qr.payment_received",
              "el evento se marca procesado")
    check(count(engine, WebhookEvent) == 2, "el reintento reutilizó la fila (siguen 2 filas: original y falsificada)")
    confirmed_events = count(engine, OutboxEvent, OutboxEvent.event_type == "payment.confirmed")
    check(confirmed_events == 1, "un solo evento payment.confirmed en el outbox")

    # ------------------------------------------------------------------
    print("4) El mismo webhook-id otra vez")
    r = client.post("/webhooks/codi", content=body, headers=sign_headers(body, "msg-1"))
    check(r.status_code == 200 and r.json().get("duplicate") is True, "responde duplicate")
    check(count(engine, OutboxEvent) == confirmed_events + count(engine, OutboxEvent, OutboxEvent.event_type != "payment.confirmed"),
          "sin eventos nuevos")
    check(count(engine, OutboxEvent, OutboxEvent.event_type == "payment.confirmed") == 1,
          "sigue habiendo un solo payment.confirmed")

    # ------------------------------------------------------------------
    print("5) Mismo transactionId con otro webhook-id")
    total_before = count(engine, OutboxEvent)
    r = client.post("/webhooks/codi", content=body, headers=sign_headers(body, "msg-2"))
    check(r.status_code == 200 and r.json().get("result") == "duplicate",
          "se detecta por transactionId (resultado 'duplicate')")
    check(count(engine, OutboxEvent) == total_before, "no se crean eventos en el outbox")
    check(state()[0] == PaymentStatus.CONFIRMED, "el pago sigue CONFIRMED una sola vez")

    print()
    if FAILS:
        print(f"FALLARON {len(FAILS)} comprobaciones")
        sys.exit(1)
    print("Todo OK")


if __name__ == "__main__":
    main()
