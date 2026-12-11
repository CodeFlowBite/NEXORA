"""Conversación guiada de /solicitar: qué dato falta y cómo se valida cada respuesta.

El SISTEMA pregunta, no la IA: el orden de las preguntas, su texto y la validación de
cada respuesta están fijos aquí. La IA solo participa al principio (extraer lo que el
cliente ya dijo en su mensaje). Este módulo no toca la base de datos ni llama a la IA.

El estado de la conversación (lo ya entendido) viaja en campos ocultos del formulario;
no se guarda en el servidor. Como el cliente puede alterarlo, todo se vuelve a limpiar
con `clean_state` y, al final, `reservar.crear` valida otra vez.
"""
from __future__ import annotations

from datetime import date

from app.routers.reservar import _clean_phone, _date_problem
from app.services.pricing import SERVICES

# Orden fijo en que se pide lo que falta.
ORDER = ("service", "requested_date", "slot_id", "customer_name", "customer_phone", "address")

# Todo lo que viaja en el estado (incluye lo opcional, que nunca se pregunta).
STATE_FIELDS = ORDER + ("customer_email", "description")

LIMITS = {
    "service": 50,
    "requested_date": 10,
    "slot_id": 36,
    "customer_name": 100,
    "customer_phone": 30,
    "customer_email": 200,
    "address": 300,
    "description": 500,
}

# Texto fijo de cada pregunta (el cliente nunca ve texto escrito por el modelo).
QUESTIONS = {
    "service": "¿Qué servicio necesitas?",
    "requested_date": "¿Para qué día lo necesitas?",
    "slot_id": "¿En qué horario te queda bien?",
    "customer_name": "¿Cuál es tu nombre?",
    "customer_phone": "¿A qué teléfono podemos contactarte? (10 dígitos)",
    "address": "¿En qué dirección se hará el servicio?",
}

# Etiquetas para el resumen "esto es lo que entendí".
LABELS = {
    "service": "Servicio",
    "requested_date": "Fecha",
    "slot_id": "Horario",
    "customer_name": "Nombre",
    "customer_phone": "Teléfono",
    "address": "Dirección",
}


def state_from_intake(intake) -> dict:
    """Intake (lo que extrajo la IA, ya validado) -> estado de la conversación."""
    return {
        "service": intake.service or "",
        "requested_date": intake.requested_date or "",
        "slot_id": intake.slot_id or "",
        "customer_name": intake.customer_name or "",
        "customer_phone": intake.customer_phone or "",
        "customer_email": intake.customer_email or "",
        "address": intake.address or "",
        "description": intake.description or "",
    }


def clean_state(raw: dict, today: date) -> tuple[dict, str | None]:
    """Normaliza el estado que llega del cliente y descarta lo que no sirva.

    Devuelve (estado limpio, aviso). El aviso explica al cliente por qué se le vuelve a
    preguntar algo que ya había dicho (por ejemplo, una fecha que ya pasó).
    """
    out = {k: str(raw.get(k) or "").strip()[: LIMITS[k]] for k in STATE_FIELDS}
    aviso = None
    if out["service"] not in {s.code for s in SERVICES}:
        out["service"] = ""
    if out["requested_date"]:
        try:
            day = date.fromisoformat(out["requested_date"])
        except ValueError:
            out["requested_date"] = ""
        else:
            problem = _date_problem(day, today)
            if problem:
                out["requested_date"] = ""
                aviso = problem
    return out, aviso


def next_field(state: dict) -> str | None:
    """Primer dato obligatorio que falta, en el orden fijo; None si ya está todo."""
    for key in ORDER:
        if not state.get(key):
            return key
    return None


def check_answer(
    campo: str, valor: str, *, today: date, valid_slot_ids: set[str]
) -> tuple[str | None, str | None]:
    """Valida la respuesta del cliente al campo pedido. Devuelve (valor limpio, error)."""
    text = (valor or "").strip()
    if campo == "service":
        if text in {s.code for s in SERVICES}:
            return text, None
        return None, "Elige uno de los servicios de la lista."
    if campo == "requested_date":
        try:
            day = date.fromisoformat(text)
        except ValueError:
            return None, "Elige una fecha válida."
        problem = _date_problem(day, today)
        return (None, problem) if problem else (day.isoformat(), None)
    if campo == "slot_id":
        if text in valid_slot_ids:
            return text, None
        return None, "Elige uno de los horarios disponibles."
    if campo == "customer_name":
        if 2 <= len(text) <= LIMITS["customer_name"]:
            return text, None
        return None, "Escribe tu nombre."
    if campo == "customer_phone":
        phone = _clean_phone(text)
        return (phone, None) if phone else (None, "Escribe un teléfono de 10 dígitos.")
    if campo == "address":
        if 5 <= len(text) <= LIMITS["address"]:
            return text, None
        return None, "Escribe la dirección donde se hará el servicio."
    return None, "Respuesta no válida."
