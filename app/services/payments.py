"""Pagos con QR CoDi: creación del cobro y procesamiento del webhook."""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import OutboxEvent, Payment, PaymentStatus
from app.services.codi import CodiClient, CodiError
from app.services.reservations import PAID_WITHOUT_RESERVATION, confirm_reservation_for_payment
from app.services.simulation import SimulatedCodiClient
from app.services.work_orders import create_work_order_for_payment


def _emit(db: Session, tenant_id, aggregate_id: str, event_type: str, payload: dict) -> None:
    db.add(
        OutboxEvent(
            tenant_id=tenant_id,
            aggregate_type="payment",
            aggregate_id=aggregate_id,
            event_type=event_type,
            payload=payload,
        )
    )


def _qr_client():
    """Cliente de pey; el simulado solo si ENABLE_PAYMENT_SIMULATION=true (demos)."""
    if getattr(get_settings(), "enable_payment_simulation", False):
        return SimulatedCodiClient()
    return CodiClient()


def create_codi_qr_payment(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    amount: Decimal,
    concept: str,
    service_request_id: uuid.UUID | None = None,
    reservation_id: uuid.UUID | None = None,
) -> tuple[Payment, str | None]:
    """Crea el registro de pago y el QR en pey. Devuelve (pago, imagen base64 del QR)."""
    settings = get_settings()
    amount = Decimal(amount).quantize(Decimal("0.01"))
    expiration = max(360, settings.reservation_hold_minutes * 60)

    payment = Payment(
        tenant_id=tenant_id,
        service_request_id=service_request_id,
        reservation_id=reservation_id,
        amount=amount,
        currency="MXN",
        status=PaymentStatus.PENDING,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=expiration),
    )
    db.add(payment)
    db.flush()  # genera payment.id

    try:
        data = _qr_client().create_qr(
            amount=amount,
            concept=concept,
            expiration=expiration,
            num_ref=str(payment.id.int % 10_000_000),
            metadata={"payment_id": str(payment.id), "tenant_id": str(tenant_id)},
            generate_image=True,
        )
    except CodiError:
        payment.status = PaymentStatus.FAILED
        db.commit()
        raise

    payment.codi_reference = data["id"]
    payment.qr_string = data["qrString"]
    db.commit()
    return payment, data.get("qrImage")


def handle_codi_qr_payment(db: Session, payload: dict) -> str:
    """Procesa el evento codi.qr.payment_received. Idempotente. Devuelve un resultado en texto."""
    qr_id = payload.get("codiQrId")
    tx_id = payload.get("transactionId")
    ext = (payload.get("metadata") or {}).get("externalMetadata") or {}

    payment = None
    if qr_id:
        payment = db.scalar(select(Payment).where(Payment.codi_reference == qr_id))
    if payment is None and ext.get("payment_id"):
        try:
            payment = db.get(Payment, uuid.UUID(str(ext["payment_id"])))
        except ValueError:
            payment = None

    if payment is None:
        _emit(db, None, tx_id or "unknown", "payment.unmatched", payload)
        return "unmatched"

    if tx_id and payment.codi_transaction_id == tx_id:
        return "duplicate"

    if payment.status == PaymentStatus.CONFIRMED:
        # Un QR se puede pagar más de una vez: queda registrado para revisión/devolución manual.
        _emit(db, payment.tenant_id, str(payment.id), "payment.extra_received", payload)
        return "extra_payment"

    received = Decimal(str(payload.get("amount", "0")))
    if received < payment.amount:
        _emit(db, payment.tenant_id, str(payment.id), "payment.amount_mismatch", payload)
        return "amount_mismatch"

    paid_ts = payload.get("datePaid")
    payment.status = PaymentStatus.CONFIRMED
    payment.codi_transaction_id = tx_id
    payment.paid_at = datetime.fromtimestamp(paid_ts, tz=timezone.utc) if paid_ts else datetime.now(timezone.utc)
    payment.provider_payload = payload
    _emit(db, payment.tenant_id, str(payment.id), "payment.confirmed", {"payment_id": str(payment.id)})
    # Confirma la reserva (HOLD -> CONFIRMED) o marca la solicitud PAGO_SIN_RESERVA.
    outcome = confirm_reservation_for_payment(db, payment)
    if outcome == PAID_WITHOUT_RESERVATION:
        return "paid_without_reservation"
    # Reserva confirmada: genera la hoja de trabajo y deja la notificación al cliente.
    create_work_order_for_payment(db, payment)
    return "confirmed"