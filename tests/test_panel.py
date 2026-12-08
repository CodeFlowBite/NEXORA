"""Pruebas del panel del negocio (SQLite en memoria; no toca Supabase ni pey).

Ejecutar desde la raíz del proyecto:  python -m pytest tests/test_panel.py -q
"""
import os
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

os.environ.setdefault("DATABASE_URL", "sqlite://")  # el motor real nunca se usa: se sobreescribe get_db

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.db import Base, get_db
from app.main import app
from app.models import (
    OutboxEvent,
    Payment,
    Reservation,
    ReservationStatus,
    ServiceRequest,
    Technician,
    Tenant,
    TimeSlot,
)
from app.routers import panel

KEY = "clave-de-prueba"
TZ = ZoneInfo("America/Mexico_City")
DAY = date(2026, 12, 8)


@pytest.fixture()
def Session(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    monkeypatch.setattr(panel, "_admin_key", lambda: KEY)
    monkeypatch.setattr(panel, "FAILED_LOGIN_DELAY_SECONDS", 0)
    yield factory
    app.dependency_overrides.clear()


@pytest.fixture()
def client(Session):
    # Sin "with": no se arranca el lifespan (ciclo de expiración) en estas pruebas.
    return TestClient(app, follow_redirects=False)


@pytest.fixture()
def logged(client):
    r = client.post("/panel/login", data={"key": KEY})
    assert r.status_code == 303
    return client


def seed_business(db):
    tenant = Tenant(name="Mantenimiento Demo", slug="demo-mantenimiento")
    db.add(tenant)
    db.flush()
    tech_a = Technician(tenant_id=tenant.id, name="Ana")
    tech_b = Technician(tenant_id=tenant.id, name="Beto")
    slot_1 = TimeSlot(tenant_id=tenant.id, label="Mañana", start_time=time(9), end_time=time(11))
    slot_2 = TimeSlot(tenant_id=tenant.id, label="Mediodía", start_time=time(11), end_time=time(13))
    db.add_all([tech_a, tech_b, slot_1, slot_2])
    db.flush()
    return tenant, tech_a, tech_b, slot_1, slot_2


def add_request(db, tenant, name="Cliente Uno", service="mant_aire", status="CONFIRMADA"):
    sr = ServiceRequest(
        tenant_id=tenant.id,
        customer_name=name,
        customer_phone="4491234567",
        service_type=service,
        requested_date=DAY,
        status=status,
        amount_total=Decimal("850.00"),
        deposit_amount=Decimal("255.00"),
    )
    db.add(sr)
    db.flush()
    return sr


def add_reservation(db, tenant, sr, tech, slot, status, expires_at=None, day=DAY):
    res = Reservation(
        tenant_id=tenant.id,
        service_request_id=sr.id,
        technician_id=tech.id,
        slot_id=slot.id,
        slot_date=day,
        status=status,
        expires_at=expires_at,
    )
    db.add(res)
    db.flush()
    return res


# ------------------------------------------------------------------ acceso

def test_sin_admin_key_el_panel_esta_deshabilitado(client, monkeypatch):
    monkeypatch.setattr(panel, "_admin_key", lambda: "")
    assert client.get("/panel").status_code == 503
    assert client.get("/panel/login").status_code == 503
    assert client.post("/panel/login", data={"key": ""}).status_code == 503


def test_sin_sesion_redirige_al_login(client):
    r = client.get("/panel")
    assert r.status_code == 303 and r.headers["location"] == "/panel/login"
    for path in ("/panel/alertas", "/panel/reservas"):
        assert client.get(path).status_code == 303


def test_peticion_htmx_sin_sesion_recibe_401_con_hx_redirect(client):
    r = client.get("/panel/alertas", headers={"HX-Request": "true"})
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/panel/login"


def test_atender_sin_sesion_no_modifica_nada(client, Session):
    with Session() as db:
        tenant, *_ = seed_business(db)
        ev = OutboxEvent(tenant_id=tenant.id, aggregate_type="payment", aggregate_id="x", event_type="payment.extra_received")
        db.add(ev)
        db.commit()
        ev_id = ev.id
    assert client.post(f"/panel/alertas/{ev_id}/atender").status_code == 303
    with Session() as db:
        assert db.get(OutboxEvent, ev_id).processed_at is None


def test_login_incorrecto(client):
    r = client.post("/panel/login", data={"key": "mala"})
    assert r.status_code == 401 and "Clave incorrecta" in r.text
    assert "nexora_panel" not in r.headers.get("set-cookie", "")
    assert client.get("/panel").status_code == 303


def test_login_correcto_da_acceso_y_la_cookie_es_httponly(client):
    r = client.post("/panel/login", data={"key": KEY})
    assert r.status_code == 303 and r.headers["location"] == "/panel"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert KEY not in r.headers["set-cookie"]  # la cookie no contiene la clave
    assert client.get("/panel").status_code == 200


def test_cookie_falsa_no_da_acceso(client):
    client.cookies.set("nexora_panel", "inventada")
    assert client.get("/panel").status_code == 303


def test_cookie_marcada_secure_detras_de_https(client):
    r = client.post("/panel/login", data={"key": KEY}, headers={"x-forwarded-proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


def test_salir_borra_la_sesion(logged):
    r = logged.post("/panel/salir")
    assert r.status_code == 303 and r.headers["location"] == "/panel/login"
    logged.cookies.clear()
    assert logged.get("/panel").status_code == 303


# ------------------------------------------------------------------ alertas

def test_alertas_muestra_solo_pendientes_de_tipo_alerta(logged, Session):
    with Session() as db:
        tenant, *_ = seed_business(db)
        sr = add_request(db, tenant, name="María López", status="PAGO_SIN_RESERVA")
        pay = Payment(tenant_id=tenant.id, service_request_id=sr.id, amount=Decimal("255.00"))
        db.add(pay)
        db.flush()
        db.add_all(
            [
                OutboxEvent(tenant_id=tenant.id, aggregate_type="payment", aggregate_id=str(pay.id),
                            event_type="payment.without_reservation", payload={"amount": "255.00"}),
                OutboxEvent(tenant_id=tenant.id, aggregate_type="payment", aggregate_id="otro",
                            event_type="payment.extra_received", payload={}),
                OutboxEvent(tenant_id=tenant.id, aggregate_type="payment", aggregate_id="y",
                            event_type="payment.confirmed", payload={}),
                OutboxEvent(tenant_id=tenant.id, aggregate_type="payment", aggregate_id="z",
                            event_type="payment.unmatched", payload={},
                            processed_at=datetime.now(timezone.utc)),
            ]
        )
        db.commit()
    html = logged.get("/panel/alertas").text
    assert "Pago sin reserva" in html and "Pago extra" in html
    assert "Pago sin QR conocido" not in html  # ya atendida
    assert "payment.confirmed" not in html and "Pago confirmado" not in html
    assert "María López" in html and "Mantenimiento de aire acondicionado" in html  # cliente ligado por el pago
    assert ">2<" in html.replace(" ", "").replace("\n", "")  # contador de pendientes


def test_alertas_sin_pendientes(logged):
    assert "Sin alertas pendientes" in logged.get("/panel/alertas").text


def test_cliente_ligado_por_el_payload_cuando_el_aggregate_no_sirve(logged, Session):
    with Session() as db:
        tenant, *_ = seed_business(db)
        sr = add_request(db, tenant, name="Pedro Gómez")
        db.add(OutboxEvent(tenant_id=tenant.id, aggregate_type="loquesea", aggregate_id="no-es-uuid",
                           event_type="payment.amount_mismatch", payload={"service_request_id": str(sr.id)}))
        db.commit()
    assert "Pedro Gómez" in logged.get("/panel/alertas").text


def test_alerta_con_datos_raros_no_rompe_el_panel(logged, Session):
    with Session() as db:
        tenant, *_ = seed_business(db)
        db.add(OutboxEvent(tenant_id=None, aggregate_type="payment", aggregate_id=str(uuid.uuid4()),
                           event_type="payment.unmatched", payload={"a": {"b": [1, 2]}, "n": None}))
        db.commit()
    r = logged.get("/panel")
    assert r.status_code == 200 and "Pago sin QR conocido" in r.text


def test_marcar_atendido(logged, Session):
    with Session() as db:
        tenant, *_ = seed_business(db)
        e1 = OutboxEvent(tenant_id=tenant.id, aggregate_type="payment", aggregate_id="a", event_type="payment.extra_received")
        e2 = OutboxEvent(tenant_id=tenant.id, aggregate_type="payment", aggregate_id="b", event_type="payment.unmatched")
        db.add_all([e1, e2])
        db.commit()
        id1, id2 = e1.id, e2.id
    r = logged.post(f"/panel/alertas/{id1}/atender")
    assert r.status_code == 200
    assert "Pago extra" not in r.text and "Pago sin QR conocido" in r.text  # devuelve la lista actualizada
    with Session() as db:
        assert db.get(OutboxEvent, id1).processed_at is not None
        assert db.get(OutboxEvent, id2).processed_at is None
    # idempotente: no cambia la fecha original
    with Session() as db:
        first = db.get(OutboxEvent, id1).processed_at
    assert logged.post(f"/panel/alertas/{id1}/atender").status_code == 200
    with Session() as db:
        assert db.get(OutboxEvent, id1).processed_at == first


def test_no_se_puede_marcar_un_evento_informativo_ni_inexistente(logged, Session):
    with Session() as db:
        tenant, *_ = seed_business(db)
        ev = OutboxEvent(tenant_id=tenant.id, aggregate_type="payment", aggregate_id="a", event_type="payment.confirmed")
        db.add(ev)
        db.commit()
        ev_id = ev.id
    assert logged.post(f"/panel/alertas/{ev_id}/atender").status_code == 404
    assert logged.post(f"/panel/alertas/{uuid.uuid4()}/atender").status_code == 404
    with Session() as db:
        assert db.get(OutboxEvent, ev_id).processed_at is None


# ------------------------------------------------------------------ reservas del día

def test_reservas_del_dia_confirmada_hold_y_libre(logged, Session):
    now = datetime.now(timezone.utc)
    with Session() as db:
        tenant, ana, beto, s1, s2 = seed_business(db)
        add_reservation(db, tenant, add_request(db, tenant, name="Cliente Confirmado"), ana, s1, ReservationStatus.CONFIRMED)
        add_reservation(db, tenant, add_request(db, tenant, name="Cliente En Espera", status="EN_ESPERA_PAGO"),
                        beto, s2, ReservationStatus.HOLD, expires_at=now + timedelta(minutes=8))
        db.commit()
    html = logged.get("/panel/reservas", params={"fecha": DAY.isoformat()}).text
    assert "Cliente Confirmado" in html and "Confirmada" in html
    assert "Cliente En Espera" in html and "Esperando pago" in html
    assert "Ana" in html and "Beto" in html and "Mañana" in html and "Mediodía" in html
    assert "09:00–11:00" in html
    assert html.count("Libre") == 2  # 4 celdas, 2 ocupadas
    assert "1 confirmada(s) · 1 en espera de pago" in html


def test_hold_vencida_y_reservas_inactivas_cuentan_como_libres(logged, Session):
    now = datetime.now(timezone.utc)
    with Session() as db:
        tenant, ana, beto, s1, s2 = seed_business(db)
        add_reservation(db, tenant, add_request(db, tenant, name="Hold Vencida"), ana, s1,
                        ReservationStatus.HOLD, expires_at=now - timedelta(minutes=1))
        add_reservation(db, tenant, add_request(db, tenant, name="Reserva Cancelada"), beto, s1, ReservationStatus.CANCELLED)
        add_reservation(db, tenant, add_request(db, tenant, name="Reserva Expirada"), beto, s2, ReservationStatus.EXPIRED)
        db.commit()
    html = logged.get("/panel/reservas", params={"fecha": DAY.isoformat()}).text
    assert "Hold Vencida" not in html and "Reserva Cancelada" not in html and "Reserva Expirada" not in html
    assert html.count("Libre") == 4


def test_reservas_de_otro_dia_no_aparecen_y_se_puede_navegar(logged, Session):
    with Session() as db:
        tenant, ana, beto, s1, s2 = seed_business(db)
        add_reservation(db, tenant, add_request(db, tenant, name="Del Dia 8"), ana, s1, ReservationStatus.CONFIRMED)
        db.commit()
    assert "Del Dia 8" in logged.get("/panel/reservas", params={"fecha": "2026-12-08"}).text
    otro = logged.get("/panel/reservas", params={"fecha": "2026-12-09"}).text
    assert "Del Dia 8" not in otro and "09/12/2026" in otro
    assert "fecha=2026-12-08" in otro and "fecha=2026-12-10" in otro  # botones ← →


def test_fecha_invalida_cae_en_hoy(logged, Session):
    with Session() as db:
        seed_business(db)
        db.commit()
    r = logged.get("/panel/reservas", params={"fecha": "no-es-fecha"})
    assert r.status_code == 200
    hoy = datetime.now(TZ).date().strftime("%d/%m/%Y")
    assert hoy in r.text and "(hoy)" in r.text


def test_tecnico_inactivo_solo_aparece_si_tiene_reserva_ese_dia(logged, Session):
    with Session() as db:
        tenant, ana, beto, s1, s2 = seed_business(db)
        beto.is_active = False
        add_reservation(db, tenant, add_request(db, tenant, name="Con Beto"), beto, s1, ReservationStatus.CONFIRMED)
        db.commit()
    assert "Beto" in logged.get("/panel/reservas", params={"fecha": "2026-12-08"}).text
    assert "Beto" not in logged.get("/panel/reservas", params={"fecha": "2026-12-09"}).text


def test_sin_negocio_configurado_no_truena(logged):
    r = logged.get("/panel")
    assert r.status_code == 200 and "No hay negocio configurado" in r.text


def test_los_datos_del_cliente_se_escapan(logged, Session):
    with Session() as db:
        tenant, ana, beto, s1, s2 = seed_business(db)
        add_reservation(db, tenant, add_request(db, tenant, name="<script>alert(1)</script>"), ana, s1, ReservationStatus.CONFIRMED)
        db.commit()
    html = logged.get("/panel", params={"fecha": "2026-12-08"}).text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


def test_pagina_completa_trae_alertas_y_reservas_con_polling(logged, Session):
    with Session() as db:
        seed_business(db)
        db.commit()
    html = logged.get("/panel").text
    assert 'id="alertas"' in html and 'id="reservas"' in html
    assert html.count("every 10s") == 2


def test_codigo_de_servicio_desconocido_se_muestra_tal_cual(logged, Session):
    with Session() as db:
        tenant, ana, beto, s1, s2 = seed_business(db)
        add_reservation(db, tenant, add_request(db, tenant, service="servicio_raro"), ana, s1, ReservationStatus.CONFIRMED)
        db.commit()
    assert "servicio_raro" in logged.get("/panel/reservas", params={"fecha": "2026-12-08"}).text


# ------------------------------------------------------------------ arranque de la app

def test_la_app_arranca_con_el_lifespan_y_el_ciclo_de_expiracion(Session, monkeypatch):
    from app import main as main_module

    monkeypatch.setattr(main_module, "SessionLocal", Session)  # el ciclo de expiración usa la base de prueba
    with TestClient(app, follow_redirects=False) as c:  # ejecuta el lifespan de main.py
        assert c.get("/panel").status_code == 303