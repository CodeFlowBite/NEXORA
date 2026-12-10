"""Simulación de pagos CoDi para demos (ENABLE_PAYMENT_SIMULATION=true).

Qué se simula y qué no:
- Se simula: el QR (no se llama a pey; la imagen dice "SIMULACIÓN") y el AVISO de pago
  (no hay dinero ni firma de webhook).
- NO se simula: lo que pasa después. `simulate_payment` entrega un payload con la forma
  del webhook real a `handle_codi_qr_payment`, el mismo código que usa /webhooks/codi, así
  que la confirmación de reserva, el outbox y las alertas son los de producción.

Candado de seguridad: solo se pueden simular pagos cuyo QR se creó en modo simulación
(codi_reference empieza con "sim-"). Un pago real de pey jamás se marca como pagado desde aquí.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Payment, PaymentStatus, Reservation
from app.services.capacity import as_aware

SIM_PREFIX = "sim-"
ALREADY_PAID = "already_paid"


class SimulationError(Exception):
    """No se puede simular el pago pedido (el mensaje es apto para mostrarse)."""


def simulation_enabled() -> bool:
    return bool(getattr(get_settings(), "enable_payment_simulation", False))


# ---------------------------------------------------------------- QR falso

def _fake_qr_data_uri(seed: str) -> str:
    """Imagen SVG con aspecto de QR y una banda 'SIMULACIÓN' (sin dependencias de imágenes)."""
    import base64

    size = 25
    digest = hashlib.sha256(seed.encode()).digest() * 3
    bits = [int(bit) for byte in digest for bit in f"{byte:08b}"]

    def in_finder_zone(x: int, y: int) -> bool:
        return (x < 8 and y < 8) or (x >= size - 8 and y < 8) or (x < 8 and y >= size - 8)

    cells = []
    i = 0
    for y in range(size):
        for x in range(size):
            if not in_finder_zone(x, y) and bits[i % len(bits)]:
                cells.append(f"M{x} {y}h1v1h-1z")
            i += 1

    def finder(x0: int, y0: int) -> str:
        return (
            f'<rect x="{x0}" y="{y0}" width="7" height="7" fill="#1e293b"/>'
            f'<rect x="{x0 + 1}" y="{y0 + 1}" width="5" height="5" fill="#fff"/>'
            f'<rect x="{x0 + 2}" y="{y0 + 2}" width="3" height="3" fill="#1e293b"/>'
        )

    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 29 29" width="224" height="224" '
        'shape-rendering="crispEdges">'
        '<rect width="29" height="29" fill="#fff"/>'
        '<g transform="translate(2 2)">'
        f'<path fill="#1e293b" d="{"".join(cells)}"/>'
        f"{finder(0, 0)}{finder(size - 7, 0)}{finder(0, size - 7)}"
        "</g>"
        '<g transform="rotate(-25 14.5 14.5)">'
        '<rect x="-2" y="11" width="33" height="7" fill="#f59e0b" fill-opacity="0.93"/>'
        '<text x="14.5" y="16" font-family="Arial,Helvetica,sans-serif" font-size="4.2" '
        'font-weight="700" text-anchor="middle" fill="#111827">SIMULACIÓN</text>'
        "</g></svg>"
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


class SimulatedCodiClient:
    """Sustituye a CodiClient cuando la simulación está activa. Misma firma de create_qr."""

    def create_qr(
        self,
        *,
        amount: Decimal,
        concept: str,
        expiration: int,
        num_ref: str,
        metadata: dict | None = None,
        generate_image: bool = True,
    ) -> dict:
        if expiration != 0 and expiration < 360:
            raise ValueError("expiration debe ser 0 o al menos 360 segundos")
        qr_id = f"{SIM_PREFIX}{uuid.uuid4().hex}"
        return {
            "id": qr_id,
            "qrString": f"SIMULACION|{qr_id}|{Decimal(amount):.2f}|{concept[:40]}",
            "qrImage": _fake_qr_data_uri(qr_id) if generate_image else None,
        }


# ---------------------------------------------------------------- pago simulado

def on_time_paid_at(db: Session, payment: Payment) -> datetime | None:
    """Hora de pago 'dentro de plazo' (30 s antes de que venza la reserva), o None.

    Sirve para simular un cliente que pagó a tiempo pero cuyo aviso llegó tarde.
    """
    if payment.reservation_id is None:
        return None
    reservation = db.get(Reservation, payment.reservation_id)
    if reservation is None or reservation.expires_at is None:
        return None
    return as_aware(reservation.expires_at) - timedelta(seconds=30)


def simulate_payment(db: Session, payment_id: uuid.UUID, *, paid_at: datetime | None = None) -> str:
    """Simula que pey avisó del pago de un QR simulado. Hace commit.

    Devuelve el resultado de handle_codi_qr_payment ("confirmed", "paid_without_reservation"...)
    o ALREADY_PAID si ya estaba pagado (idempotente: un doble clic no genera alertas de pago extra).
    """
    from app.services.payments import handle_codi_qr_payment  # import tardío: evita ciclo con payments

    payment = db.scalar(select(Payment).where(Payment.id == payment_id).with_for_update())
    if payment is None:
        raise SimulationError("Pago no encontrado.")
    if not (payment.codi_reference or "").startswith(SIM_PREFIX):
        raise SimulationError("Solo se pueden simular pagos creados en modo simulación.")
    if payment.status == PaymentStatus.CONFIRMED:
        return ALREADY_PAID
    if payment.status != PaymentStatus.PENDING:
        raise SimulationError("Este pago ya no está pendiente.")

    paid_at = paid_at or datetime.now(timezone.utc)
    payload = {
        "type": "codi.qr.payment_received",
        "simulated": True,
        "codiQrId": payment.codi_reference,
        "transactionId": f"{SIM_PREFIX}{uuid.uuid4().hex}",
        "amount": str(payment.amount),
        "datePaid": int(paid_at.timestamp()),
        "metadata": {
            "externalMetadata": {"payment_id": str(payment.id), "tenant_id": str(payment.tenant_id)}
        },
    }
    try:
        outcome = handle_codi_qr_payment(db, payload)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return outcome
