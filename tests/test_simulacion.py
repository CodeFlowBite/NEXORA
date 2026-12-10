"""Pruebas de la simulación de pagos (ENABLE_PAYMENT_SIMULATION=true).

SQLite en memoria; no toca Supabase ni pey. A diferencia de test_reservar.py, aquí NO se usa
un pey falso: corre el camino completo real
  booking.py -> payments.create_codi_qr_payment -> simulation -> payments.handle_codi_qr_payment
  -> reservations.confirm_reservation_for_payment -> outbox
y lo único bloqueado es que alguien llame a pey (si ocurre, la prueba falla).

Ejecutar desde la raíz del proyecto:  python -m pytest tests/test_simulacion.py -q
"""
import base64
import os
import re
import uuid
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.db import Base, get_db
from app.main import app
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
)
from app.routers import panel
from app.services import booking, payments
from app.services.capacity_db import expire_stale_holds
from app.services.simulation import SIM_PREFIX

KEY = "clave-de-prueba"
TZ = ZoneInfo("America/Mexico_City")
TOMORROW = (datetime.now(TZ) + timedelta(days=1)).date()
SLOTS = [("09:00-11:00", 9, 11), ("11:00-13:00", 11, 13), ("14:00-16:00", 14, 16), ("16:00-18:00", 16, 18)]


# ------------------------------------------------------------------ infraestructura

@pytest.fixture()
def Session():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with engine.begin() as conn:  # índice único parcial con sintaxis de SQLite
        conn.execute(text("DROP INDEX uq_active_reservation"))
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_active_reservation ON reservations (technician_id, slot_id, slot_date) "
                "WHERE status IN ('HOLD', 'CONFIRMED')"
            )
        )
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    yield factory
    app.dependency_overrides.clear()


@pytest.fixture()
def no_pey(monkeypatch):
    """Si algo intenta hablar con pey, la prueba falla."""

    class Forbidden:
        def __init__(self, *a, **k):
            raise AssertionError("Se intentó llamar a pey en modo simulación")

    monkeypatch.setattr(payments, "CodiClient", Forbidden)


@pytest.fixture()
def sim_on(monkeypatch, no_pey):
    monkeypatch.setattr(get_settings(), "enable_payment_simulation", True)
    monkeypatch.setattr(panel, "_admin_key", lambda: KEY)
    monkeypatch.setattr(panel, "FAILED_LOGIN_DELAY_SECONDS", 0)


@pytest.fixture()
def client(Session):
    return TestClient(app, follow_redirects=False)


@pytest.fixture()
def admin(client, monkeypatch):
    monkeypatch.setattr(panel, "_admin_key", lambda: KEY)
    monkeypatch.setattr(panel, "FAILED_LOGIN_DELAY_SECONDS", 0)
    assert client.post("/panel/login", data={"key": KEY}).status_code == 303
    return client


def make_business(Session):
    with Session() as db:
        tenant = Tenant(name="Mantenimiento Demo", slug="demo-mantenimiento")
        db.add(tenant)
        db.flush()
        techs = [Technician(tenant_id=tenant.id, name=f"Técnico {i + 1}") for i in range(3)]
        slots = [TimeSlot(tenant_id=tenant.id, label=l, start_time=time(s), end_time=time(e)) for l, s, e in SLOTS]
        db.add_all(techs + slots)
        db.commit()
        return {"tenant_id": tenant.id, "slots": [s.id for s in slots]}


def form(biz, slot=0, **over):
    data = {
        "service": "mant_aire",
        "requested_date": TOMORROW.isoformat(),
        "slot_id": str(biz["slots"][slot]),
        "customer_name": "Laura Pérez",
        "customer_phone": "449 123 4567",
        "customer_email": "",
        "address": "Av. Universidad 123, Aguascalientes",
        "description": "",
    }
    data.update(over)
    return data


def crear(client, biz, slot=0, **over):
    r = client.post("/reservar/crear", data=form(biz, slot, **over))
    assert r.status_code == 200, r.text
    return r, re.search(r"/reservar/([0-9a-f-]{36})/estado", r.text).group(1)


def payment_of(Session, rid):
    with Session() as db:
        return db.scalar(select(Payment).where(Payment.service_request_id == uuid.UUID(rid)))


def state_of(Session, rid):
    with Session() as db:
        sr = db.get(ServiceRequest, uuid.UUID(rid))
        res = db.scalar(select(Reservation).where(Reservation.service_request_id == sr.id))
        pay = db.scalar(select(Payment).where(Payment.service_request_id == sr.id))
        return sr, res, pay


def event_types(Session):
    with Session() as db:
        return sorted(db.scalars(select(OutboxEvent.event_type)).all())


def expire_reservation(Session, rid, mark_expired=False):
    """Hace que la reserva venza hace 1 minuto; opcionalmente corre la tarea de expiración."""
    with Session() as db:
        res = db.scalar(select(Reservation).where(Reservation.service_request_id == uuid.UUID(rid)))
        res.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
        if mark_expired:
            assert expire_stale_holds(db) == 1
            db.commit()


# ------------------------------------------------------------------ apagada por defecto

def test_apagada_no_hay_boton_ni_endpoints(client, Session, admin):
    biz = make_business(Session)
    page = client.get("/reservar").text
    assert "Modo simulación" not in page
    r = client.post(f"/reservar/{uuid.uuid4()}/simular-pago")
    assert r.status_code == 404 and r.headers["HX-Retarget"] == "#sim-error"
    panel_html = client.get("/panel").text
    assert "Simulación de pagos" not in panel_html and "Modo simulación" not in panel_html
    assert client.get("/panel/simulacion").text.strip() == ""  # el refresco no ensucia la pantalla
    assert client.post(f"/panel/simulacion/{uuid.uuid4()}/pagar", data={"modo": "ahora"}).status_code == 404
    assert biz  # negocio creado, sin efectos


# ------------------------------------------------------------------ QR simulado

def test_qr_simulado_no_llama_a_pey_y_esta_marcado(client, Session, sim_on):
    biz = make_business(Session)
    page = client.get("/reservar").text
    assert "Modo simulación" in page and "botón para simular el pago" in page
    r, rid = crear(client, biz)

    # En modo simulación la pantalla muestra el botón "Pagar", no la imagen del QR.
    assert 'alt="Código QR' not in r.text and "data:image/svg" not in r.text
    assert "MODO PRUEBA · no se hace ningún cobro real" in r.text
    assert f'hx-post="/reservar/{rid}/simular-pago"' in r.text and "Pagar anticipo" in r.text

    # El cobro sigue creándose con el cliente simulado (nunca llama a pey).
    pay = payment_of(Session, rid)
    assert pay.codi_reference.startswith(SIM_PREFIX) and pay.qr_string.startswith("SIMULACION|")
    assert pay.status == PaymentStatus.PENDING and pay.amount == Decimal("255.00")


def test_la_imagen_del_qr_simulado_dice_simulacion():
    # La imagen ya no se muestra en pantalla, pero el cliente simulado la sigue generando marcada.
    from app.services.simulation import SimulatedCodiClient

    data = SimulatedCodiClient().create_qr(
        amount=Decimal("255.00"), concept="Anticipo prueba", expiration=0, num_ref="1"
    )
    src = data["qrImage"]
    assert src.startswith("data:image/svg+xml;base64,")
    svg = base64.b64decode(src.split(",", 1)[1]).decode("utf-8")
    assert "SIMULACIÓN" in svg and svg.startswith("<svg")


def test_el_qr_simulado_es_distinto_en_cada_reserva(client, Session, sim_on):
    biz = make_business(Session)
    _, rid1 = crear(client, biz, slot=0)
    _, rid2 = crear(client, biz, slot=1, customer_phone="4499999999")
    p1 = state_of(Session, rid1)[2]
    p2 = state_of(Session, rid2)[2]
    assert p1.codi_reference.startswith(SIM_PREFIX) and p2.codi_reference.startswith(SIM_PREFIX)
    assert p1.codi_reference != p2.codi_reference


# ------------------------------------------------------------------ pago simulado = mismo camino que el webhook

def test_simular_pago_confirma_la_reserva_por_el_camino_real(client, Session, sim_on, monkeypatch):
    biz = make_business(Session)
    _, rid = crear(client, biz)

    seen = []
    real = payments.handle_codi_qr_payment
    monkeypatch.setattr(payments, "handle_codi_qr_payment", lambda db, payload: (seen.append(payload), real(db, payload))[1])

    r = client.post(f"/reservar/{rid}/simular-pago")
    assert r.status_code == 200
    assert "¡Reserva confirmada!" in r.text and 'id="qr-box" hx-swap-oob="true"' in r.text and "every 3s" not in r.text

    # el payload tiene la forma del webhook real de pey
    assert len(seen) == 1
    payload = seen[0]
    assert {"codiQrId", "transactionId", "amount", "datePaid", "metadata"} <= payload.keys()
    assert isinstance(payload["datePaid"], int) and payload["metadata"]["externalMetadata"]["payment_id"]
    assert payload["simulated"] is True

    sr, res, pay = state_of(Session, rid)
    assert sr.status == RequestStatus.CONFIRMADA
    assert res.status == ReservationStatus.CONFIRMED and res.expires_at is None
    assert pay.status == PaymentStatus.CONFIRMED and pay.paid_at is not None
    assert pay.codi_transaction_id.startswith(SIM_PREFIX) and pay.provider_payload["simulated"] is True
    assert event_types(Session) == [
    "customer.notification", "payment.confirmed",
    "reservation.confirmed", "work_order.created",
    ]


def test_doble_clic_no_genera_alertas_de_pago_extra(client, Session, sim_on):
    biz = make_business(Session)
    _, rid = crear(client, biz)
    first = client.post(f"/reservar/{rid}/simular-pago")
    second = client.post(f"/reservar/{rid}/simular-pago")
    assert first.status_code == second.status_code == 200 and "¡Reserva confirmada!" in second.text
    assert event_types(Session) == [
        "customer.notification", "payment.confirmed",
        "reservation.confirmed", "work_order.created",
    ]  # sin payment.extra_received

def test_el_estado_refleja_el_pago_simulado(client, Session, sim_on):
    biz = make_business(Session)
    _, rid = crear(client, biz)
    assert "Esperando tu pago" in client.get(f"/reservar/{rid}/estado").text
    client.post(f"/reservar/{rid}/simular-pago")
    assert "¡Reserva confirmada!" in client.get(f"/reservar/{rid}/estado").text


def test_simular_con_solicitud_inexistente_o_id_invalido(client, Session, sim_on):
    make_business(Session)
    for path in (f"/reservar/{uuid.uuid4()}/simular-pago", "/reservar/no-es-uuid/simular-pago"):
        r = client.post(path)
        assert r.status_code == 404 and r.headers["HX-Retarget"] == "#sim-error"


# ------------------------------------------------------------------ candado: jamás se simula un pago real

def _real_looking_payment(db, *, tenant_id, amount, concept, service_request_id, reservation_id):
    payment = Payment(
        tenant_id=tenant_id, service_request_id=service_request_id, reservation_id=reservation_id,
        amount=amount, status=PaymentStatus.PENDING, codi_reference="real-" + uuid.uuid4().hex[:10],
    )
    db.add(payment)
    db.commit()
    return payment, "iVBORw0KGgo="


def test_un_pago_real_no_se_puede_simular_ni_desde_el_cliente_ni_desde_el_panel(client, Session, sim_on, monkeypatch, admin):
    monkeypatch.setattr(booking, "create_codi_qr_payment", _real_looking_payment)  # QR "real" (no sim-)
    biz = make_business(Session)
    _, rid = crear(client, biz)
    pay = payment_of(Session, rid)

    r = client.post(f"/reservar/{rid}/simular-pago")
    assert r.status_code == 409 and "Solo se pueden simular pagos creados en modo simulación" in r.text
    assert r.headers["HX-Retarget"] == "#sim-error"

    r = client.post(f"/panel/simulacion/{pay.id}/pagar", data={"modo": "ahora"})
    assert r.status_code == 409

    assert "No hay pagos simulados pendientes" in client.get("/panel/simulacion").text  # ni siquiera se lista
    sr, res, pay_after = state_of(Session, rid)
    assert pay_after.status == PaymentStatus.PENDING and res.status == ReservationStatus.HOLD
    assert sr.status == RequestStatus.EN_ESPERA_PAGO and event_types(Session) == []


# ------------------------------------------------------------------ panel: pago tardío y aviso tardío

def test_el_panel_lista_solo_pagos_simulados_pendientes(client, Session, sim_on, admin):
    biz = make_business(Session)
    _, rid_a = crear(client, biz, slot=0, customer_name="Ana Pendiente")
    _, rid_b = crear(client, biz, slot=1, customer_name="Beto Ya Pago", customer_phone="4499999999")
    client.post(f"/reservar/{rid_b}/simular-pago")
    html = client.get("/panel/simulacion").text
    assert "Ana Pendiente" in html and "Beto Ya Pago" not in html
    assert "Reserva vigente" in html and "Pagar ahora" in html and "Pagó a tiempo, aviso tardío" in html
    assert "Modo simulación de pagos activo" in client.get("/panel").text


def test_panel_pagar_ahora_con_reserva_vigente_confirma(admin, client, Session, sim_on):
    biz = make_business(Session)
    _, rid = crear(client, biz)
    pay = payment_of(Session, rid)
    r = client.post(f"/panel/simulacion/{pay.id}/pagar", data={"modo": "ahora"})
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "refresh-panel"
    assert "No hay pagos simulados pendientes" in r.text
    sr, res, _ = state_of(Session, rid)
    assert sr.status == RequestStatus.CONFIRMADA and res.status == ReservationStatus.CONFIRMED


def test_pago_tardio_desde_el_panel_deja_pago_sin_reserva_y_alerta(admin, client, Session, sim_on):
    biz = make_business(Session)
    _, rid = crear(client, biz, customer_name="Carla Tardía")
    expire_reservation(Session, rid)  # pasaron los 10 minutos
    html = client.get("/panel/simulacion").text
    assert "Carla Tardía" in html and "Reserva vencida" in html

    pay = payment_of(Session, rid)
    r = client.post(f"/panel/simulacion/{pay.id}/pagar", data={"modo": "ahora"})
    assert r.status_code == 200

    sr, res, pay_after = state_of(Session, rid)
    assert sr.status == RequestStatus.PAGO_SIN_RESERVA
    assert res.status == ReservationStatus.EXPIRED  # el hueco queda libre
    assert pay_after.status == PaymentStatus.CONFIRMED  # el dinero "sí llegó"
    assert "payment.without_reservation" in event_types(Session)
    alertas = client.get("/panel/alertas").text
    assert "Pago sin reserva" in alertas and "Carla Tardía" in alertas  # el negocio sabe a quién llamar


def test_pago_a_tiempo_con_aviso_tardio_revive_la_reserva(admin, client, Session, sim_on):
    biz = make_business(Session)
    _, rid = crear(client, biz, customer_name="Diego A Tiempo")
    expire_reservation(Session, rid, mark_expired=True)  # la tarea ya la marcó EXPIRED / EXPIRADA
    sr, res, _ = state_of(Session, rid)
    assert res.status == ReservationStatus.EXPIRED and sr.status == RequestStatus.EXPIRADA

    pay = payment_of(Session, rid)
    r = client.post(f"/panel/simulacion/{pay.id}/pagar", data={"modo": "a_tiempo"})
    assert r.status_code == 200

    sr, res, pay_after = state_of(Session, rid)
    assert sr.status == RequestStatus.CONFIRMADA and res.status == ReservationStatus.CONFIRMED
    assert pay_after.status == PaymentStatus.CONFIRMED
    assert "payment.without_reservation" not in event_types(Session)  # pagó a tiempo: no hay alerta


def test_pago_a_tiempo_pero_otro_cliente_tomo_el_hueco_queda_sin_reserva(admin, client, Session, sim_on):
    biz = make_business(Session)
    _, rid = crear(client, biz, slot=0, customer_name="Elena Primera")
    # Los tres técnicos de la franja 0 quedan ocupados por otros clientes tras expirar la de Elena.
    expire_reservation(Session, rid, mark_expired=True)
    for i, phone in enumerate(("4491111111", "4492222222", "4493333333")):
        crear(client, biz, slot=0, customer_name=f"Otro {i}", customer_phone=phone)
    pay = payment_of(Session, rid)
    client.post(f"/panel/simulacion/{pay.id}/pagar", data={"modo": "a_tiempo"})
    sr, res, pay_after = state_of(Session, rid)
    # Con 3 técnicos y 3 reservas nuevas el hueco original ya no está: no se pisa a nadie.
    assert pay_after.status == PaymentStatus.CONFIRMED
    assert sr.status == RequestStatus.PAGO_SIN_RESERVA and "payment.without_reservation" in event_types(Session)
    with Session() as db:
        activos = db.scalars(
            select(Reservation).where(Reservation.status.in_([ReservationStatus.HOLD, ReservationStatus.CONFIRMED]))
        ).all()
        pares = {(a.technician_id, a.slot_id, a.slot_date) for a in activos}
        assert len(pares) == len(activos)  # nunca dos reservas activas sobre el mismo hueco


def test_el_panel_de_simulacion_exige_sesion(client, Session, sim_on):
    biz = make_business(Session)
    _, rid = crear(client, biz)
    pay = payment_of(Session, rid)
    assert client.get("/panel/simulacion").status_code == 303
    assert client.post(f"/panel/simulacion/{pay.id}/pagar", data={"modo": "ahora"}).status_code == 303
    assert state_of(Session, rid)[2].status == PaymentStatus.PENDING  # nada cambió


def test_el_refresco_del_panel_se_dispara_al_simular(admin, client, Session, sim_on):
    biz = make_business(Session)
    _, rid = crear(client, biz)
    html = client.get("/panel").text
    assert html.count("refresh-panel from:body") == 3  # alertas, reservas y simulación escuchan el evento


# ------------------------------------------------------------------ hermetismo

def test_pey_real_sigue_siendo_el_unico_camino_si_la_simulacion_esta_apagada(Session, monkeypatch):
    """Con el interruptor apagado, _qr_client entrega el cliente real de pey."""
    sentinel = object()
    monkeypatch.setattr(payments, "CodiClient", lambda: sentinel)
    assert payments._qr_client() is sentinel
    monkeypatch.setattr(get_settings(), "enable_payment_simulation", True)
    assert payments._qr_client() is not sentinel
