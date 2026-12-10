"""Modelo de datos de NEXORA (MVP).

Todas las tablas de negocio llevan tenant_id (multi-tenancy a nivel de aplicación).
La garantía "un técnico, una franja, una fecha" la da la base de datos con un
índice único parcial sobre las reservas activas (HOLD / CONFIRMED).
"""
import uuid
from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

JSONType = JSON().with_variant(JSONB(), "postgresql")


class RequestStatus:
    RECIBIDA = "RECIBIDA"
    EN_ESPERA_PAGO = "EN_ESPERA_PAGO"
    CONFIRMADA = "CONFIRMADA"
    PAGO_SIN_RESERVA = "PAGO_SIN_RESERVA"
    EXPIRADA = "EXPIRADA"
    CANCELADA = "CANCELADA"


class ReservationStatus:
    HOLD = "HOLD"
    CONFIRMED = "CONFIRMED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class PaymentStatus:
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


class WorkOrderStatus:
    PROGRAMADA = "PROGRAMADA"
    EN_CURSO = "EN_CURSO"
    COMPLETADA = "COMPLETADA"
    CANCELADA = "CANCELADA"


def _pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    timezone: Mapped[str] = mapped_column(String(64), default="America/Mexico_City")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _created()


class Technician(Base):
    __tablename__ = "technicians"

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _created()


class TimeSlot(Base):
    """Franjas horarias fijas del negocio (ej. 09:00-11:00)."""

    __tablename__ = "time_slots"
    __table_args__ = (UniqueConstraint("tenant_id", "start_time", name="uq_slot_tenant_start"),)

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    label: Mapped[str] = mapped_column(String(50))
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class ServiceRequest(Base):
    """Solicitud de servicio. El cliente no tiene cuenta: sus datos van aquí."""

    __tablename__ = "service_requests"

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    customer_name: Mapped[str] = mapped_column(String(200))
    customer_phone: Mapped[str] = mapped_column(String(30))
    customer_email: Mapped[str | None] = mapped_column(String(200), nullable=True)
    service_type: Mapped[str] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_date: Mapped[date] = mapped_column(Date)
    requested_slot_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("time_slots.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default=RequestStatus.RECIBIDA, index=True)
    amount_total: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    deposit_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Reservation(Base):
    """Reserva de un técnico en una franja y fecha. HOLD dura 10 minutos."""

    __tablename__ = "reservations"
    __table_args__ = (
        Index(
            "uq_active_reservation",
            "technician_id",
            "slot_id",
            "slot_date",
            unique=True,
            postgresql_where=text("status IN ('HOLD', 'CONFIRMED')"),
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    service_request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("service_requests.id"), index=True)
    technician_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("technicians.id"))
    slot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("time_slots.id"))
    slot_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default=ReservationStatus.HOLD, index=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created()


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    service_request_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("service_requests.id"), index=True, nullable=True
    )  # nulo solo en pagos de prueba
    reservation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("reservations.id"), nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="MXN")
    status: Mapped[str] = mapped_column(String(20), default=PaymentStatus.PENDING, index=True)
    codi_reference: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)  # IDC del QR
    codi_transaction_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    qr_string: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_payload: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    created_at: Mapped[datetime] = _created()
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkOrder(Base):
    """Hoja de trabajo: se genera cuando el anticipo se confirma y la reserva queda CONFIRMED.

    Guarda una copia (snapshot) de los datos que el técnico necesita, para que la hoja no
    cambie si después se edita la solicitud. Una sola hoja por solicitud.
    """

    __tablename__ = "work_orders"

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    folio: Mapped[str] = mapped_column(String(20), unique=True)
    service_request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("service_requests.id"), unique=True)
    reservation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reservations.id"))
    payment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payments.id"), nullable=True)
    technician_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("technicians.id"))
    slot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("time_slots.id"))
    scheduled_date: Mapped[date] = mapped_column(Date)
    service_type: Mapped[str] = mapped_column(String(100))
    customer_name: Mapped[str] = mapped_column(String(200))
    customer_phone: Mapped[str] = mapped_column(String(30))
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default=WorkOrderStatus.PROGRAMADA, index=True)
    created_at: Mapped[datetime] = _created()


class OutboxEvent(Base):
    """Patrón Outbox: el evento se guarda en la misma transacción que el cambio de estado."""

    __tablename__ = "outbox_events"

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tenants.id"), nullable=True)
    aggregate_type: Mapped[str] = mapped_column(String(50))
    aggregate_id: Mapped[str] = mapped_column(String(64))
    event_type: Mapped[str] = mapped_column(String(100))
    payload: Mapped[dict] = mapped_column(JSONType, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = _created()
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class WebhookEvent(Base):
    """Bitácora cruda de webhooks entrantes (CoDi). Útil para depurar el primer pago."""

    __tablename__ = "webhook_events"

    id: Mapped[uuid.UUID] = _pk()
    provider: Mapped[str] = mapped_column(String(30), default="codi")
    webhook_id: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    event_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    signature_valid: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    headers: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = _created()
