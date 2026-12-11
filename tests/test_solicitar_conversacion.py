"""Conversación de /solicitar: el SISTEMA pregunta lo que falta (la IA no vuelve a intervenir).

Sin base de datos ni IA real: se sustituyen el motor de horarios (`_free_slots`), la creación
de la reserva (`reservar.crear`) y la extracción de la IA (`interpret_request`).
"""
import uuid
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from app.core.db import get_db
from app.routers import reservar, solicitar
from app.services import solicitar_flujo as flujo
from app.services.ai_intake import Intake
from app.services.pricing import SERVICES

SERVICE = SERVICES[0].code
DAY = (date.today() + timedelta(days=2)).isoformat()
S1, S2 = uuid.uuid4(), uuid.uuid4()
FREE = [SimpleNamespace(id=S1, label="09:00 - 11:00"), SimpleNamespace(id=S2, label="11:00 - 13:00")]
TENANT = SimpleNamespace(id=uuid.uuid4(), name="Demo", timezone="America/Mexico_City")


def intake(**kw) -> Intake:
    base = dict(service=SERVICE, requested_date=DAY, slot_id=str(S1), customer_name="Ana Prueba",
                customer_phone="4490001111", address="Calle Falsa 123")
    base.update(kw)
    return Intake(**base)


@pytest.fixture
def env(monkeypatch):
    calls = SimpleNamespace(crear=[], ai=0, free=list(FREE), crear_status=200)

    def fake_crear(request, **kw):
        calls.crear.append(kw)
        return HTMLResponse("RESERVA-CREADA", status_code=calls.crear_status)

    def fake_ai(text, *, today, slots):
        calls.ai += 1
        return calls.intake

    calls.intake = intake()
    monkeypatch.setattr(reservar, "_get_tenant", lambda db: TENANT)
    monkeypatch.setattr(reservar, "_free_slots", lambda db, tenant, day, now: calls.free)
    monkeypatch.setattr(reservar, "crear", fake_crear)
    monkeypatch.setattr(solicitar, "interpret_request", fake_ai)
    monkeypatch.setattr(solicitar, "ai_configured", lambda: True)
    monkeypatch.setattr(solicitar, "_slot_infos", lambda db, tenant: [])
    solicitar._hits.clear()
    app = FastAPI()
    app.include_router(solicitar.router)
    app.dependency_overrides[get_db] = lambda: None
    calls.client = TestClient(app)
    return calls


def interpretar(env, **kw):
    env.intake = intake(**kw)
    return env.client.post("/solicitar/interpretar", data={"mensaje": "necesito mantenimiento de mi aire"})


def state_of(**kw):
    base = dict(service=SERVICE, requested_date=DAY, slot_id=str(S1), customer_name="Ana Prueba",
                customer_phone="4490001111", address="Calle Falsa 123")
    base.update(kw)
    return base


# ------------------------------------------------------------------ lógica pura

def test_orden_fijo_de_preguntas():
    s = {k: "" for k in flujo.STATE_FIELDS}
    seen = []
    for key in flujo.ORDER:
        assert flujo.next_field(s) == key
        seen.append(key)
        s[key] = "x"
    assert flujo.next_field(s) is None
    assert seen == ["service", "requested_date", "slot_id", "customer_name", "customer_phone", "address"]


def test_clean_state_descarta_lo_invalido():
    today = date.today()
    st, aviso = flujo.clean_state({"service": "inventado", "requested_date": "no-es-fecha", "customer_name": "  Ana  "}, today)
    assert st["service"] == "" and st["requested_date"] == "" and st["customer_name"] == "Ana" and aviso is None
    st, aviso = flujo.clean_state({"requested_date": (today - timedelta(days=1)).isoformat()}, today)
    assert st["requested_date"] == "" and aviso  # fecha pasada: se vuelve a preguntar y se explica
    st, _ = flujo.clean_state({"address": "x" * 5000}, today)
    assert len(st["address"]) == flujo.LIMITS["address"]


@pytest.mark.parametrize("campo,valor,ok", [
    ("service", SERVICE, True), ("service", "otro", False),
    ("requested_date", DAY, True), ("requested_date", "ayer", False),
    ("requested_date", (date.today() - timedelta(days=1)).isoformat(), False),
    ("requested_date", (date.today() + timedelta(days=400)).isoformat(), False),
    ("customer_name", "Ana", True), ("customer_name", "A", False), ("customer_name", "A" * 101, False),
    ("customer_phone", "449 000 1111", True), ("customer_phone", "+52 449 000 1111", True), ("customer_phone", "123", False),
    ("address", "Calle Falsa 123", True), ("address", "ab", False),
    ("slot_id", str(S1), True), ("slot_id", str(uuid.uuid4()), False),
    ("desconocido", "x", False),
])
def test_check_answer(campo, valor, ok):
    value, error = flujo.check_answer(campo, valor, today=date.today(), valid_slot_ids={str(S1)})
    assert (error is None) == ok and (value is not None) == ok


def test_telefono_se_normaliza():
    assert flujo.check_answer("customer_phone", "(449) 000-1111", today=date.today(), valid_slot_ids=set()) == ("4490001111", None)


# ------------------------------------------------------------------ conversación

def test_todo_completo_crea_sin_preguntar(env):
    r = interpretar(env)
    assert r.text == "RESERVA-CREADA" and len(env.crear) == 1
    assert env.crear[0]["slot_id"] == str(S1) and env.crear[0]["customer_phone"] == "4490001111"


def test_falta_nombre_el_sistema_pregunta_y_no_crea(env):
    r = interpretar(env, customer_name=None)
    assert r.status_code == 200 and "¿Cuál es tu nombre?" in r.text
    assert env.crear == []
    assert f'name="service" value="{SERVICE}"' in r.text  # conserva lo ya entendido
    assert "Calle Falsa 123" in r.text


def test_falta_horario_ofrece_solo_franjas_libres(env):
    env.free = [FREE[1]]
    r = interpretar(env, slot_id=None)
    assert "¿En qué horario te queda bien?" in r.text
    assert str(S2) in r.text and "11:00 - 13:00" in r.text and str(S1) not in r.text


def test_falta_todo_pregunta_en_orden_y_crea_al_final(env):
    env.intake = Intake()
    r = env.client.post("/solicitar/interpretar", data={"mensaje": "necesito algo para mi casa"})
    assert "¿Qué servicio necesitas?" in r.text
    st = {k: "" for k in flujo.STATE_FIELDS}
    for expected_next, valor in [
        ("¿Para qué día lo necesitas?", SERVICE),
        ("¿En qué horario te queda bien?", DAY),
        ("¿Cuál es tu nombre?", str(S2)),
        ("teléfono", "Ana Prueba"),
        ("dirección", "449 000 1111"),
    ]:
        r = env.client.post("/solicitar/responder", data={**st, "valor": valor})
        assert expected_next in r.text, (expected_next, r.text)
        # el estado limpio vuelve en campos ocultos; se reenvía tal cual
        st = {k: _hidden(r.text, k) for k in flujo.STATE_FIELDS}
    r = env.client.post("/solicitar/responder", data={**st, "valor": "Calle Falsa 123"})
    assert r.text == "RESERVA-CREADA" and len(env.crear) == 1
    assert env.crear[0] == dict(
        service=SERVICE, requested_date=DAY, slot_id=str(S2), customer_name="Ana Prueba",
        customer_phone="4490001111", customer_email="", address="Calle Falsa 123", description="", db=None,
    )


def _hidden(html: str, name: str) -> str:
    import re
    m = re.search(rf'<input type="hidden" name="{name}" value="([^"]*)"', html)
    return m.group(1) if m else ""


def test_respuesta_invalida_repite_la_pregunta_con_error(env):
    r = env.client.post("/solicitar/responder", data={**state_of(customer_phone=""), "valor": "123"})
    assert "Escribe un teléfono de 10 dígitos." in r.text and "¿A qué teléfono" in r.text
    assert env.crear == []


def test_la_ia_no_interviene_al_responder(env, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("la IA no debe llamarse al responder")
    monkeypatch.setattr(solicitar, "interpret_request", boom)
    r = env.client.post("/solicitar/responder", data={**state_of(customer_name=""), "valor": "Ana Prueba"})
    assert r.text == "RESERVA-CREADA"
    assert env.ai == 0


def test_la_ia_se_llama_una_sola_vez(env):
    env.intake = intake(customer_name=None, address=None)
    r = env.client.post("/solicitar/interpretar", data={"mensaje": "necesito mantenimiento de mi aire"})
    assert env.ai == 1
    st = {k: _hidden(r.text, k) for k in flujo.STATE_FIELDS}
    r = env.client.post("/solicitar/responder", data={**st, "valor": "Ana Prueba"})
    assert env.ai == 1 and "dirección" in r.text


def test_horario_ocupado_se_ofrecen_alternativas(env):
    env.free = [FREE[1]]  # S1 (el pedido) ya no tiene técnico libre
    r = interpretar(env)
    assert env.crear == []
    assert "ya no está disponible" in r.text and "¿En qué horario" in r.text
    assert f'name="valor" value="{S2}"' in r.text and f'name="valor" value="{S1}"' not in r.text


def test_dia_lleno_pide_otra_fecha(env):
    env.free = []
    r = interpretar(env)
    assert env.crear == []
    assert "no tiene horarios libres" in r.text and "¿Para qué día" in r.text
    assert _hidden(r.text, "slot_id") == "" and _hidden(r.text, "requested_date") == ""


def test_fecha_pasada_de_la_ia_se_vuelve_a_preguntar(env):
    r = interpretar(env, requested_date=(date.today() - timedelta(days=3)).isoformat())
    assert "Esa fecha ya pasó" in r.text and "¿Para qué día" in r.text and env.crear == []


def test_choque_al_crear_ofrece_otro_horario_y_no_cicla(env):
    # El motor aún lo muestra libre, pero crear responde 409 (otro cliente lo tomó).
    env.crear_status = 409
    r = interpretar(env)
    assert len(env.crear) == 1
    assert "se acaba de ocupar" in r.text and "¿En qué horario" in r.text


def test_cliente_no_puede_saltarse_el_orden(env):
    # Falta el nombre; el cliente manda un horario inventado como "valor": se toma como nombre.
    r = env.client.post("/solicitar/responder", data={**state_of(customer_name=""), "valor": "x"})
    assert "Escribe tu nombre." in r.text and env.crear == []


def test_horario_falsificado_no_pasa(env):
    r = env.client.post("/solicitar/responder", data={**state_of(slot_id=""), "valor": str(uuid.uuid4())})
    assert "Elige uno de los horarios disponibles." in r.text and env.crear == []


def test_estado_falsificado_se_limpia(env):
    r = env.client.post("/solicitar/responder", data={**state_of(service="hackeado", slot_id="no-uuid"), "valor": SERVICE})
    assert env.crear == []
    assert _hidden(r.text, "service") == SERVICE


def test_html_en_los_datos_se_escapa(env):
    r = interpretar(env, customer_name=None, address='"><script>alert(1)</script>')
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;" in r.text or "&#34;&gt;&lt;script" in r.text


def test_sin_negocio_503(env, monkeypatch):
    monkeypatch.setattr(reservar, "_get_tenant", lambda db: None)
    assert env.client.post("/solicitar/responder", data={"valor": "x"}).status_code == 503


def test_boton_en_pagina_de_inicio():
    html = (Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'href="/solicitar"' in html and 'href="/reservar"' in html
