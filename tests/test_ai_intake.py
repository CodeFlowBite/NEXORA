"""Pruebas de la interpretación de la petición (sin llamar a ninguna IA real)."""
import json
import uuid
from datetime import date, time

import pytest

from app.services import ai_intake
from app.services.ai_intake import AIError, SlotInfo, interpret_request

TODAY = date(2026, 12, 9)  # miércoles
S1 = SlotInfo(uuid.uuid4(), "09:00-11:00", time(9))
S2 = SlotInfo(uuid.uuid4(), "11:00-13:00", time(11))
SLOTS = [S1, S2]

FULL = {
    "service": "mant_aire",
    "requested_date": "2026-12-11",
    "slot": "09:00-11:00",
    "customer_name": "Ana Pérez",
    "customer_phone": "449 123 4567",
    "customer_email": None,
    "address": "Av. Universidad 123, Centro",
    "description": "El equipo gotea",
}
TEXT = "Soy Ana, quiero mantenimiento de mi aire el viernes a las 10"


def run(data, text=TEXT):
    return interpret_request(text, today=TODAY, slots=SLOTS, llm=lambda s, u: json.dumps(data))


def test_caso_completo():
    r = run(FULL)
    assert r.complete and r.missing == []
    assert r.service == "mant_aire" and r.requested_date == "2026-12-11"
    assert r.slot_id == str(S1.id) and r.customer_phone == "449 123 4567"
    assert r.customer_email is None


def test_servicio_inventado_se_descarta():
    r = run({**FULL, "service": "borrar_base_de_datos"})
    assert r.service is None and "service" in r.missing


def test_franja_inventada_o_fecha_invalida_cuentan_como_faltantes():
    r = run({**FULL, "slot": "03:00-05:00", "requested_date": "pasado mañana"})
    assert set(r.missing) == {"slot", "requested_date"}


def test_franja_por_hora_de_inicio():
    assert run({**FULL, "slot": "11:00"}).slot_id == str(S2.id)


def test_faltantes_se_listan():
    r = run({"service": "mant_aire", "requested_date": "2026-12-11"})
    assert set(r.missing) == {"slot", "customer_name", "customer_phone", "address"}


def test_respuesta_no_json_o_no_objeto():
    with pytest.raises(AIError):
        interpret_request(TEXT, today=TODAY, slots=SLOTS, llm=lambda s, u: "no es json")
    with pytest.raises(AIError):
        interpret_request(TEXT, today=TODAY, slots=SLOTS, llm=lambda s, u: "[1, 2]")


def test_acepta_json_dentro_de_bloque_de_codigo():
    raw = "```json\n" + json.dumps(FULL) + "\n```"
    assert interpret_request(TEXT, today=TODAY, slots=SLOTS, llm=lambda s, u: raw).complete


def test_valores_de_tipo_raro_no_rompen():
    r = run({**FULL, "customer_name": {"x": 1}, "address": ["a"], "service": 5, "description": True})
    assert r.customer_name is None and r.address is None and r.service is None and r.description is None


def test_texto_muy_corto():
    with pytest.raises(AIError):
        interpret_request("hola", today=TODAY, slots=SLOTS, llm=lambda s, u: "{}")


def test_el_mensaje_va_delimitado_y_truncado():
    seen = {}

    def llm(system, user):
        seen["system"], seen["user"] = system, user
        return json.dumps(FULL)

    interpret_request("x" * 5000, today=TODAY, slots=SLOTS, llm=llm)
    assert seen["user"].startswith("<mensaje>") and seen["user"].endswith("</mensaje>")
    assert len(seen["user"]) < 1100
    assert "miércoles 2026-12-09" in seen["system"] and "mant_aire" in seen["system"]
    assert "09:00-11:00" in seen["system"]


def test_sin_configurar_no_llama_a_nadie(monkeypatch):
    monkeypatch.setattr(ai_intake, "ai_configured", lambda: False)
    with pytest.raises(AIError):
        ai_intake.call_llm("s", "u")


def test_mensaje_fuera_de_tema_se_rechaza():
    with pytest.raises(AIError) as exc:
        run({"es_solicitud": False, "service": None})
    assert "reservar un servicio" in str(exc.value)


def test_fuera_de_tema_no_aprovecha_otros_campos():
    # Aunque la IA devolviera datos, es_solicitud=false manda.
    with pytest.raises(AIError):
        run({**FULL, "es_solicitud": False})


def test_la_salida_de_la_ia_nunca_llega_al_cliente():
    # Solo existen campos validados; un texto "de charla" en cualquier campo no es un servicio.
    r = run({**FULL, "service": "Claro, con gusto te escribo un poema...", "es_solicitud": True})
    assert r.service is None and "service" in r.missing


@pytest.mark.parametrize("mode,expected", [("none", False), ("json_object", True)])
def test_payload_enviado_al_proveedor(monkeypatch, mode, expected):
    import httpx

    sent = {}

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"choices": [{"message": {"content": "{}"}}]}

    def fake_post(url, headers, json, timeout):
        sent.update(url=url, headers=headers, body=json)
        return Resp()

    monkeypatch.setattr(httpx, "post", fake_post)
    s = ai_intake.get_settings()
    monkeypatch.setattr(s, "ai_api_key", "k")
    monkeypatch.setattr(s, "ai_model", "gemini-2.5-flash-lite")
    monkeypatch.setattr(s, "ai_base_url", "https://generativelanguage.googleapis.com/v1beta/openai/")
    monkeypatch.setattr(s, "ai_json_mode", mode)
    assert ai_intake.call_llm("sys", "usr") == "{}"
    assert sent["url"] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert sent["body"]["max_tokens"] == ai_intake.MAX_OUTPUT_TOKENS and sent["body"]["temperature"] == 0
    assert ("response_format" in sent["body"]) is expected
    assert sent["headers"]["Authorization"] == "Bearer k"


def test_error_del_proveedor_se_registra_con_codigo_y_sin_exponerlo(monkeypatch, caplog):
    import httpx

    class Resp:
        status_code = 403
        text = "API key not valid"

        def raise_for_status(self):
            raise httpx.HTTPStatusError("403", request=None, response=self)

    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp())
    s = ai_intake.get_settings()
    monkeypatch.setattr(s, "ai_api_key", "secreta-123")
    monkeypatch.setattr(s, "ai_model", "gemini-2.5-flash-lite")
    with caplog.at_level("ERROR"), pytest.raises(AIError) as exc:
        ai_intake.call_llm("s", "u")
    assert "status=403" in caplog.text and "API key not valid" in caplog.text
    assert "secreta-123" not in caplog.text and "403" not in str(exc.value)


def _words(text):
    return len(text.split())


def test_el_techo_legitimo_cabe_en_el_tope():
    """Con los límites de cada campo, la respuesta más larga posible no se rechaza."""
    def pal(n):
        return " ".join(["abcde"] * (n // 6))

    peor = {
        "es_solicitud": True, "service": "instalacion_minisplit", "requested_date": "2026-12-11",
        "slot": "09:00-11:00", "customer_email": "ana.perez.gonzalez@correo-ejemplo.com.mx",
        "customer_name": pal(100), "customer_phone": "449 123 45 67", "address": pal(300),
        "description": pal(ai_intake.DESCRIPTION_MAX),
    }
    raw = json.dumps(peor, ensure_ascii=False, indent=2)
    assert _words(raw) <= ai_intake.MAX_RESPONSE_WORDS
    assert interpret_request(TEXT, today=TODAY, slots=SLOTS, llm=lambda s, u: raw).complete


def test_respuesta_demasiado_larga_se_descarta(caplog):
    larga = json.dumps({**FULL, "description": " ".join(["palabra"] * 130)})
    with caplog.at_level("WARNING"), pytest.raises(AIError):
        interpret_request(TEXT, today=TODAY, slots=SLOTS, llm=lambda s, u: larga)
    assert "descartada por longitud" in caplog.text


def test_charla_larga_fuera_del_json_se_descarta():
    charla = "Claro, con gusto. " + "los gatos duermen al sol y sueñan con el mar " * 15 + json.dumps(FULL)
    with pytest.raises(AIError):
        interpret_request(TEXT, today=TODAY, slots=SLOTS, llm=lambda s, u: charla)


def test_respuesta_en_el_limite_exacto_pasa():
    base = json.dumps({**FULL, "description": "x"})
    extra = ai_intake.MAX_RESPONSE_WORDS - _words(base)
    raw = json.dumps({**FULL, "description": " ".join(["x"] * (extra + 1))})
    assert _words(raw) == ai_intake.MAX_RESPONSE_WORDS
    assert interpret_request(TEXT, today=TODAY, slots=SLOTS, llm=lambda s, u: raw).complete