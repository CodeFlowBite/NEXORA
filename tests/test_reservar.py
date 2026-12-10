"""Pruebas de la pantalla del cliente (/reservar).

SQLite en memoria; no toca Supabase ni pey. Solo se reemplaza la llamada a pey
(`create_codi_qr_payment`) por un falso que imita su comportamiento documentado:
- éxito: deja un pago PENDING con el QR y hace commit;
- fallo: deja el pago FAILED, hace commit y lanza CodiError.
`booking.py`, el motor de capacidad y la base de datos corren de verdad.

Ejecutar desde la raíz del proyecto:  python -m pytest tests/test_reservar.py -q
"""
import os
import re
import uuid
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

os.environ.setdefault("DATABASE_URL", "sqlite://")  # el motor real nunca se usa: se sobreescribe get_db

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.db import Base, get_db
from app.main import app
from app.models import (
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
from app.routers import reservar
from app.services import booking
from app.services.codi import CodiError

TZ = ZoneInfo("America/Mexico_City")
TOMORROW = (datetime.now(TZ) + timedelta(days=1)).date()
SLOTS = [("09:00-11:00", 9, 11), ("11:00-13:00", 11, 13), ("14:00-16:00", 14, 16), ("16:00-18:00", 16, 18)]


# ------------------------------------------------------------------ infraestructura

class FakeQr:
    """Imita create_codi_qr_payment (pey) sin red."""

    def __init__(self):
        self.calls = []
        self.fail = False

    def __call__(self, db, *, tenant_id, amount, concept, service_request_id, reservation_id):
        self.calls.append({"amount": amount, "concept": concept})
        payment = Payment(
            tenant_id=tenant_id,
            service_request_id=service_request_id,
            reservation_id=reservation_id,
            amount=amount,
            status=PaymentStatus.FAILED if self.fail else PaymentStatus.PENDING,
            codi_reference=None if self.fail else uuid.uuid4().hex[:12],
        )
        db.add(payment)
        db.commit()
        if self.fail:
            raise CodiError(400, "INVALID_STATE", "API key does not have CoDi enabled", "req_abc123")
        return payment, "iVBORw0KGgo="


@pytest.fixture()
def Session():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with engine.begin() as conn:  # SQLite ignora postgresql_where: se recrea el índice parcial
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
def fake_qr(monkeypatch):
    fake = FakeQr()
    monkeypatch.setattr(booking, "create_codi_qr_payment", fake)
    return fake


@pytest.fixture()
def client(Session, fake_qr):
    # Sin "with": no se arranca el lifespan (ciclo de expiración) en estas pruebas.
    return TestClient(app, follow_redirects=False)


def make_business(Session, techs=3, slug="demo-mantenimiento"):
    with Session() as db:
        tenant = Tenant(name="Mantenimiento Demo", slug=slug)
        db.add(tenant)
        db.flush()
        tech_rows = [Technician(tenant_id=tenant.id, name=f"Técnico {i + 1}") for i in range(techs)]
        slot_rows = [
            TimeSlot(tenant_id=tenant.id, label=l, start_time=time(s), end_time=time(e)) for l, s, e in SLOTS
        ]
        db.add_all(tech_rows + slot_rows)
        db.commit()
        return {
            "tenant_id": tenant.id,
            "techs": [t.id for t in tech_rows],
            "slots": [s.id for s in slot_rows],
        }


def occupy(Session, biz, slot_index, day=TOMORROW, status=ReservationStatus.CONFIRMED, expires_at=None, techs=None):
    """Ocupa un hueco para los técnicos indicados (por defecto todos)."""
    with Session() as db:
        for tech_id in techs or biz["techs"]:
            sr = ServiceRequest(
                tenant_id=biz["tenant_id"], customer_name="Otro", customer_phone="4490000000",
                service_type="mant_aire", requested_date=day, status=RequestStatus.CONFIRMADA,
            )
            db.add(sr)
            db.flush()
            db.add(
                Reservation(
                    tenant_id=biz["tenant_id"], service_request_id=sr.id, technician_id=tech_id,
                    slot_id=biz["slots"][slot_index], slot_date=day, status=status, expires_at=expires_at,
                )
            )
        db.commit()


def form(biz, **overrides):
    data = {
        "service": "mant_aire",
        "requested_date": TOMORROW.isoformat(),
        "slot_id": str(biz["slots"][0]),
        "customer_name": "Laura Pérez",
        "customer_phone": "449 123 4567",
        "customer_email": "laura@example.com",
        "address": "Av. Universidad 123, Aguascalientes",
        "description": "El equipo gotea",
    }
    data.update(overrides)
    return data


def count(Session, model):
    with Session() as db:
        return db.scalar(select(func.count()).select_from(model))


# ------------------------------------------------------------------ formulario

def test_formulario_muestra_catalogo_precios_y_anticipo(client, Session):
    make_business(Session)
    r = client.get("/reservar")
    assert r.status_code == 200
    for name in ("Mantenimiento de aire acondicionado", "Instalación de minisplit", "Reparación de fugas de plomería"):
        assert name in r.text
    assert "$850.00" in r.text and "anticipo $255.00" in r.text
    assert "$2,500.00" in r.text and "anticipo $750.00" in r.text
    assert f'min="{datetime.now(TZ).date().isoformat()}"' in r.text and f'value="{TOMORROW.isoformat()}"' in r.text
    assert 'hx-get="/reservar/franjas"' in r.text and "refresh-slots" in r.text
    assert "Modo demostración" not in r.text  # sin tope configurado


def test_formulario_es_publico_no_pide_clave(client, Session):
    make_business(Session)
    assert client.get("/reservar").status_code == 200


def test_sin_negocio_demo_responde_503_claro(client):
    r = client.get("/reservar")
    assert r.status_code == 503 and "no está disponible" in r.text


# ------------------------------------------------------------------ franjas disponibles

def test_franjas_lista_las_cuatro_cuando_todo_esta_libre(client, Session):
    make_business(Session)
    html = client.get("/reservar/franjas", params={"requested_date": TOMORROW.isoformat()}).text
    for label in ("09:00–11:00", "11:00–13:00", "14:00–16:00", "16:00–18:00"):
        assert label in html
    assert html.count('name="slot_id"') == 4


def test_franja_llena_no_se_ofrece_pero_con_un_tecnico_libre_si(client, Session):
    biz = make_business(Session)
    occupy(Session, biz, 0)  # los 3 técnicos ocupados a las 9
    occupy(Session, biz, 1, techs=biz["techs"][:2])  # 2 de 3 ocupados a las 11
    html = client.get("/reservar/franjas", params={"requested_date": TOMORROW.isoformat()}).text
    assert "09:00–11:00" not in html
    assert "11:00–13:00" in html and "14:00–16:00" in html and "16:00–18:00" in html


def test_hold_vencida_no_bloquea_pero_hold_vigente_si(client, Session):
    biz = make_business(Session, techs=1)
    now = datetime.now(timezone.utc)
    occupy(Session, biz, 0, status=ReservationStatus.HOLD, expires_at=now - timedelta(minutes=1))
    occupy(Session, biz, 1, status=ReservationStatus.HOLD, expires_at=now + timedelta(minutes=5))
    html = client.get("/reservar/franjas", params={"requested_date": TOMORROW.isoformat()}).text
    assert "09:00–11:00" in html and "11:00–13:00" not in html


def test_dia_completo_sin_horarios(client, Session):
    biz = make_business(Session, techs=1)
    for i in range(4):
        occupy(Session, biz, i)
    html = client.get("/reservar/franjas", params={"requested_date": TOMORROW.isoformat()}).text
    assert "No hay horarios disponibles" in html and 'name="slot_id"' not in html


def test_franjas_fecha_pasada_invalida_o_muy_lejana(client, Session):
    make_business(Session)
    today = datetime.now(TZ).date()
    assert "ya pasó" in client.get("/reservar/franjas", params={"requested_date": (today - timedelta(days=1)).isoformat()}).text
    assert "fecha válida" in client.get("/reservar/franjas", params={"requested_date": "no-es-fecha"}).text
    assert "fecha válida" in client.get("/reservar/franjas").text
    assert "30 días" in client.get("/reservar/franjas", params={"requested_date": (today + timedelta(days=31)).isoformat()}).text
    assert 'name="slot_id"' in client.get("/reservar/franjas", params={"requested_date": (today + timedelta(days=30)).isoformat()}).text


def test_mismo_dia_respeta_la_anticipacion_minima_de_60_minutos(client, Session, monkeypatch):
    make_business(Session)
    today = datetime.now(TZ).date()
    fixed = datetime.combine(today, time(8, 30), tzinfo=TZ).astimezone(timezone.utc)
    monkeypatch.setattr(reservar, "_now", lambda: fixed)
    html = client.get("/reservar/franjas", params={"requested_date": today.isoformat()}).text
    assert "09:00–11:00" not in html  # empieza en 30 min: muy pronto
    assert "11:00–13:00" in html and "16:00–18:00" in html


# ------------------------------------------------------------------ crear reserva: camino feliz

def test_crear_reserva_exitosa(client, Session, fake_qr):
    biz = make_business(Session)
    r = client.post("/reservar/crear", data=form(biz))
    assert r.status_code == 200
    assert "data:image/png;base64,iVBORw0KGgo=" in r.text
    assert "$255.00 MXN" in r.text and "total del servicio $850.00" in r.text
    assert "Mantenimiento de aire acondicionado" in r.text and "Técnico" in r.text
    assert "09:00–11:00" in r.text and TOMORROW.strftime("%d/%m/%Y") in r.text
    assert 'id="cuenta"' in r.text and "data-vence=" in r.text and 'id="qr-box"' in r.text
    rid = re.search(r"/reservar/([0-9a-f-]{36})/estado", r.text).group(1)

    assert fake_qr.calls == [{"amount": Decimal("255.00"), "concept": "Anticipo Mant aire acondicionado"}]
    with Session() as db:
        sr = db.get(ServiceRequest, uuid.UUID(rid))
        assert sr.status == RequestStatus.EN_ESPERA_PAGO
        assert sr.service_type == "mant_aire"
        assert sr.amount_total == Decimal("850.00") and sr.deposit_amount == Decimal("255.00")
        assert sr.customer_name == "Laura Pérez" and sr.customer_phone == "4491234567"
        assert sr.customer_email == "laura@example.com" and sr.address.startswith("Av. Universidad")
        assert sr.description == "El equipo gotea" and sr.requested_slot_id == biz["slots"][0]
        res = db.scalar(select(Reservation).where(Reservation.service_request_id == sr.id))
        assert res.status == ReservationStatus.HOLD and res.slot_date == TOMORROW and res.slot_id == biz["slots"][0]
        pay = db.scalar(select(Payment).where(Payment.service_request_id == sr.id))
        assert pay.amount == Decimal("255.00") and pay.reservation_id == res.id


def test_opcionales_vacios_se_guardan_como_nulos(client, Session):
    biz = make_business(Session)
    r = client.post("/reservar/crear", data=form(biz, customer_email="", description=""))
    assert r.status_code == 200
    with Session() as db:
        sr = db.scalar(select(ServiceRequest))
        assert sr.customer_email is None and sr.description is None


@pytest.mark.parametrize(
    "raw", ["449 123 4567", "(449) 123-45-67", "+52 449 123 4567", "52 4491234567", "+521 449 123 4567", "4491234567"]
)
def test_telefonos_validos_se_normalizan_a_10_digitos(client, Session, raw):
    biz = make_business(Session)
    assert client.post("/reservar/crear", data=form(biz, customer_phone=raw)).status_code == 200
    with Session() as db:
        assert db.scalar(select(ServiceRequest)).customer_phone == "4491234567"


def test_el_servicio_y_el_anticipo_salen_del_catalogo(client, Session, fake_qr):
    biz = make_business(Session)
    client.post("/reservar/crear", data=form(biz, service="instalacion_minisplit"))
    assert fake_qr.calls[0]["amount"] == Decimal("750.00")  # 30 % de 2,500


def test_el_concepto_del_banco_usa_el_nombre_del_servicio(client, Session, fake_qr):
    biz = make_business(Session)
    client.post("/reservar/crear", data=form(biz, service="plomeria_fugas"))
    assert fake_qr.calls[0]["concept"] == "Anticipo Reparacion de fugas"


def test_conceptos_del_catalogo_caben_en_40_caracteres_y_no_llevan_acentos():
    from app.services.pricing import SERVICES

    for s in SERVICES:
        assert len(s.concept) <= 40 and s.concept.isascii() and s.concept.startswith("Anticipo "), s.code
        assert s.concept != "Anticipo"  # siempre trae etiqueta


# ------------------------------------------------------------------ límite de reservas por teléfono

def _post_slot(client, biz, i, **over):
    return client.post("/reservar/crear", data=form(biz, slot_id=str(biz["slots"][i]), **over))


def test_limite_de_reservas_esperando_pago_por_telefono(client, Session, fake_qr):
    biz = make_business(Session)
    assert _post_slot(client, biz, 0).status_code == 200
    assert _post_slot(client, biz, 1).status_code == 200
    r = _post_slot(client, biz, 2)
    assert r.status_code == 429 and "esperando pago" in r.text and r.headers["HX-Retarget"] == "#errores"
    assert len(fake_qr.calls) == 2 and count(Session, ServiceRequest) == 2  # la tercera no creó nada
    # otro teléfono no se ve afectado
    assert _post_slot(client, biz, 2, customer_phone="4499999999").status_code == 200


def test_el_limite_reconoce_el_mismo_telefono_escrito_de_otra_forma(client, Session):
    biz = make_business(Session)
    _post_slot(client, biz, 0)
    _post_slot(client, biz, 1)
    assert _post_slot(client, biz, 2, customer_phone="+52 (449) 123-45-67").status_code == 429


def test_el_limite_se_libera_cuando_una_reserva_vence(client, Session):
    biz = make_business(Session)
    _post_slot(client, biz, 0)
    _post_slot(client, biz, 1)
    assert _post_slot(client, biz, 2).status_code == 429
    with Session() as db:  # una de las dos reservas vence
        res = db.scalars(select(Reservation)).first()
        res.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
    assert _post_slot(client, biz, 2).status_code == 200


def test_reservas_confirmadas_no_cuentan_para_el_limite(client, Session):
    biz = make_business(Session)
    _post_slot(client, biz, 0)
    _post_slot(client, biz, 1)
    with Session() as db:  # el cliente pagó las dos
        for res in db.scalars(select(Reservation)):
            res.status = ReservationStatus.CONFIRMED
            res.expires_at = None
        db.commit()
    assert _post_slot(client, biz, 2).status_code == 200


# ------------------------------------------------------------------ crear reserva: validación

def _assert_rechazo_sin_efectos(client, Session, fake_qr, data, expected):
    r = client.post("/reservar/crear", data=data)
    assert r.status_code == 422
    assert r.headers["HX-Retarget"] == "#errores" and r.headers["HX-Reswap"] == "innerHTML"
    assert expected in r.text
    assert fake_qr.calls == []
    assert count(Session, ServiceRequest) == 0 and count(Session, Reservation) == 0 and count(Session, Payment) == 0


@pytest.mark.parametrize(
    "override, expected",
    [
        ({"service": "inventado"}, "Elige un servicio"),
        ({"service": ""}, "Elige un servicio"),
        ({"customer_name": " "}, "Escribe tu nombre"),
        ({"customer_name": "x" * 101}, "Escribe tu nombre"),
        ({"customer_phone": "12345"}, "10 dígitos"),
        ({"customer_phone": "abc"}, "10 dígitos"),
        ({"customer_email": "no-es-correo"}, "correo"),
        ({"address": "  "}, "dirección"),
        ({"address": "ab"}, "dirección"),
        ({"description": "n" * 501}, "notas"),
        ({"requested_date": ""}, "fecha válida"),
        ({"requested_date": "2026-13-45"}, "fecha válida"),
        ({"requested_date": (datetime.now(TZ).date() - timedelta(days=1)).isoformat()}, "ya pasó"),
        ({"requested_date": (datetime.now(TZ).date() + timedelta(days=31)).isoformat()}, "30 días"),
        ({"slot_id": ""}, "horario disponible"),
        ({"slot_id": "no-es-uuid"}, "horario disponible"),
        ({"slot_id": str(uuid.uuid4())}, "horario elegido no es válido"),
    ],
)
def test_validaciones_rechazan_sin_crear_nada(client, Session, fake_qr, override, expected):
    biz = make_business(Session)
    _assert_rechazo_sin_efectos(client, Session, fake_qr, form(biz, **override), expected)


def test_varios_errores_se_listan_juntos(client, Session):
    biz = make_business(Session)
    r = client.post("/reservar/crear", data=form(biz, customer_name="", customer_phone="1", address=""))
    assert r.status_code == 422 and r.text.count("<li>") == 3


def test_franja_de_otro_negocio_se_rechaza(client, Session, fake_qr):
    biz = make_business(Session)
    otro = make_business(Session, slug="otro-negocio")
    _assert_rechazo_sin_efectos(
        client, Session, fake_qr, form(biz, slot_id=str(otro["slots"][0])), "horario elegido no es válido"
    )


def test_franja_inactiva_se_rechaza(client, Session, fake_qr):
    biz = make_business(Session)
    with Session() as db:
        db.get(TimeSlot, biz["slots"][0]).is_active = False
        db.commit()
    _assert_rechazo_sin_efectos(client, Session, fake_qr, form(biz), "horario elegido no es válido")


def test_los_mensajes_de_error_no_repiten_texto_del_usuario(client, Session):
    biz = make_business(Session)
    payload = "<script>alert(1)</script>"
    r = client.post("/reservar/crear", data=form(biz, customer_email=payload))
    assert r.status_code == 422 and payload not in r.text


# ------------------------------------------------------------------ crear reserva: capacidad y pey

def test_sin_capacidad_responde_409_y_pide_refrescar_horarios(client, Session, fake_qr):
    biz = make_business(Session)
    occupy(Session, biz, 0)
    antes = count(Session, ServiceRequest)
    r = client.post("/reservar/crear", data=form(biz))
    assert r.status_code == 409 and "ya no está disponible" in r.text
    assert r.headers["HX-Trigger"] == "refresh-slots" and r.headers["HX-Retarget"] == "#errores"
    assert fake_qr.calls == []
    assert count(Session, ServiceRequest) == antes  # la solicitud no queda guardada
    assert count(Session, Payment) == 0


def test_dos_clientes_por_el_ultimo_hueco_solo_uno_lo_obtiene(client, Session):
    biz = make_business(Session, techs=1)
    first = client.post("/reservar/crear", data=form(biz))
    second = client.post("/reservar/crear", data=form(biz, customer_name="Otra Persona", customer_phone="4499999999"))
    assert first.status_code == 200 and second.status_code == 409
    with Session() as db:
        activos = db.scalars(select(Reservation).where(Reservation.status == ReservationStatus.HOLD)).all()
        assert len(activos) == 1


def test_si_pey_falla_el_cliente_no_ve_detalles_y_el_hueco_se_libera(client, Session, fake_qr):
    biz = make_business(Session, techs=1)
    fake_qr.fail = True
    r = client.post("/reservar/crear", data=form(biz))
    assert r.status_code == 502
    assert "No pudimos generar el cobro" in r.text and "no quedó apartado" in r.text
    for secreto in ("INVALID_STATE", "API key", "req_abc123", "CoDi enabled"):
        assert secreto not in r.text
    with Session() as db:
        res = db.scalar(select(Reservation))
        sr = db.scalar(select(ServiceRequest))
        pay = db.scalar(select(Payment))
        assert res.status == ReservationStatus.CANCELLED and sr.status == RequestStatus.CANCELADA
        assert pay.status == PaymentStatus.FAILED
    # el hueco quedó libre: se ofrece de nuevo y un reintento funciona
    assert "09:00–11:00" in client.get("/reservar/franjas", params={"requested_date": TOMORROW.isoformat()}).text
    fake_qr.fail = False
    assert client.post("/reservar/crear", data=form(biz)).status_code == 200


def test_error_inesperado_responde_500_generico_y_no_deja_basura(client, Session, monkeypatch):
    biz = make_business(Session)

    def boom(*a, **k):
        raise RuntimeError("fallo interno con datos sensibles")

    monkeypatch.setattr(reservar, "create_request_with_hold", boom)
    r = client.post("/reservar/crear", data=form(biz))
    assert r.status_code == 500 and "error inesperado" in r.text and "sensibles" not in r.text


# ------------------------------------------------------------------ estado

def make_request(Session, biz, status, res_status, expires_at=None, name="Laura Pérez"):
    with Session() as db:
        sr = ServiceRequest(
            tenant_id=biz["tenant_id"], customer_name=name, customer_phone="4491234567",
            service_type="mant_aire", requested_date=TOMORROW, status=status,
        )
        db.add(sr)
        db.flush()
        db.add(
            Reservation(
                tenant_id=biz["tenant_id"], service_request_id=sr.id, technician_id=biz["techs"][0],
                slot_id=biz["slots"][0], slot_date=TOMORROW, status=res_status, expires_at=expires_at,
            )
        )
        db.commit()
        return sr.id


def test_estado_esperando_pago_sigue_consultando(client, Session):
    biz = make_business(Session)
    rid = make_request(Session, biz, RequestStatus.EN_ESPERA_PAGO, ReservationStatus.HOLD,
                       expires_at=datetime.now(timezone.utc) + timedelta(minutes=8))
    html = client.get(f"/reservar/{rid}/estado").text
    assert "Esperando tu pago" in html and "every 3s" in html and f"/reservar/{rid}/estado" in html
    assert 'hx-swap-oob' not in html  # el QR sigue visible


def test_estado_confirmada_muestra_exito_oculta_qr_y_deja_de_consultar(client, Session):
    biz = make_business(Session)
    rid = make_request(Session, biz, RequestStatus.CONFIRMADA, ReservationStatus.CONFIRMED)
    html = client.get(f"/reservar/{rid}/estado").text
    assert "¡Reserva confirmada!" in html and "09:00–11:00" in html and "Técnico 1" in html
    assert "every 3s" not in html
    assert 'id="qr-box" hx-swap-oob="true"' in html


def test_estado_tiempo_agotado_aunque_la_tarea_de_expiracion_no_haya_corrido(client, Session):
    biz = make_business(Session)
    rid = make_request(Session, biz, RequestStatus.EN_ESPERA_PAGO, ReservationStatus.HOLD,
                       expires_at=datetime.now(timezone.utc) - timedelta(seconds=5))
    html = client.get(f"/reservar/{rid}/estado").text
    assert "Tiempo agotado" in html and "No pagues este código QR" in html and "every 3s" not in html
    assert 'hx-swap-oob="true"' in html and 'href="/reservar"' in html


@pytest.mark.parametrize(
    "status, res_status, expected, offers_retry",
    [
        (RequestStatus.EXPIRADA, ReservationStatus.EXPIRED, "Tiempo agotado", True),
        (RequestStatus.CANCELADA, ReservationStatus.CANCELLED, "No pudimos completar tu reserva", True),
        (RequestStatus.PAGO_SIN_RESERVA, ReservationStatus.EXPIRED, "Recibimos tu pago, pero tu horario ya no estaba disponible", False),
    ],
)
def test_estados_finales(client, Session, status, res_status, expected, offers_retry):
    biz = make_business(Session)
    rid = make_request(Session, biz, status, res_status)
    html = client.get(f"/reservar/{rid}/estado").text
    assert expected in html and "every 3s" not in html and 'hx-swap-oob="true"' in html
    assert ('href="/reservar"' in html) is offers_retry


def test_pago_sin_reserva_explica_que_el_negocio_se_comunicara(client, Session):
    biz = make_business(Session)
    rid = make_request(Session, biz, RequestStatus.PAGO_SIN_RESERVA, ReservationStatus.EXPIRED)
    assert "reagendar o devolverte el anticipo" in client.get(f"/reservar/{rid}/estado").text


def test_estado_no_filtra_datos_personales(client, Session):
    biz = make_business(Session)
    rid = make_request(Session, biz, RequestStatus.CONFIRMADA, ReservationStatus.CONFIRMED, name="Nombre Secreto")
    html = client.get(f"/reservar/{rid}/estado").text
    assert "Nombre Secreto" not in html and "4491234567" not in html


def test_estado_de_solicitud_inexistente_o_id_invalido(client, Session):
    make_business(Session)
    assert client.get(f"/reservar/{uuid.uuid4()}/estado").status_code == 404
    assert client.get("/reservar/no-es-uuid/estado").status_code == 404


# ------------------------------------------------------------------ tope de anticipo para demos

def test_tope_de_anticipo_limita_el_cobro_real_y_lo_avisa(client, Session, fake_qr, monkeypatch):
    monkeypatch.setattr(get_settings(), "demo_max_deposit", "1.00")
    biz = make_business(Session)
    page = client.get("/reservar").text
    assert "Modo demostración" in page and "anticipo $1.00" in page and "$850.00" in page
    r = client.post("/reservar/crear", data=form(biz))
    assert r.status_code == 200 and "$1.00 MXN" in r.text and "total del servicio $850.00" in r.text
    assert fake_qr.calls[0]["amount"] == Decimal("1.00")
    with Session() as db:
        sr = db.scalar(select(ServiceRequest))
        assert sr.deposit_amount == Decimal("1.00") and sr.amount_total == Decimal("850.00")


@pytest.mark.parametrize("valor", ["", "abc", "0", "-5", "500"])
def test_tope_invalido_o_mayor_al_anticipo_no_cambia_nada(client, Session, fake_qr, monkeypatch, valor):
    monkeypatch.setattr(get_settings(), "demo_max_deposit", valor)
    biz = make_business(Session)
    client.post("/reservar/crear", data=form(biz))
    assert fake_qr.calls[0]["amount"] == Decimal("255.00")


# ------------------------------------------------------------------ integración

def test_portada_enlaza_a_reservar(client, Session):
    make_business(Session)
    assert 'href="/reservar"' in client.get("/").text


def test_la_app_arranca_con_el_lifespan_y_sirve_reservar(Session, fake_qr, monkeypatch):
    from app import main as main_module

    monkeypatch.setattr(main_module, "SessionLocal", Session)  # el ciclo de expiración usa la base de prueba
    make_business(Session)
    with TestClient(app) as c:  # ejecuta el lifespan de main.py
        assert c.get("/reservar").status_code == 200