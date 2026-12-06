"""Página para probar el cobro con QR CoDi. Solo se monta con ENABLE_TEST_ROUTES=true."""
import uuid
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.templates import templates
from app.models import Payment, PaymentStatus, Tenant
from app.services.codi import CodiError
from app.services.payments import create_codi_qr_payment

router = APIRouter(prefix="/test")
MAX_TEST_AMOUNT = Decimal("1.00")


@router.get("/pago")
def page(request: Request):
    return templates.TemplateResponse(request, "test_pago.html", {})


@router.post("/pago/crear")
def create(
    request: Request,
    amount: str = Form("0.01"),
    concept: str = Form("NEXORA prueba"),
    db: Session = Depends(get_db),
):
    try:
        value = Decimal(amount)
    except InvalidOperation:
        raise HTTPException(400, "Monto inválido")
    if not (Decimal("0.01") <= value <= MAX_TEST_AMOUNT):
        raise HTTPException(400, "En pruebas el monto debe estar entre 0.01 y 1.00 MXN")

    tenant = db.scalar(select(Tenant).where(Tenant.slug == "demo-mantenimiento"))
    if not tenant:
        raise HTTPException(500, "Falta el seed: corre python -m scripts.seed")

    try:
        payment, qr_image = create_codi_qr_payment(db, tenant_id=tenant.id, amount=value, concept=concept)
    except CodiError as e:
        return templates.TemplateResponse(request, "_test_error.html", {"error": str(e)}, status_code=502)
    return templates.TemplateResponse(
        request, "_test_qr.html", {"payment": payment, "qr_image": qr_image}
    )


@router.get("/pago/{payment_id}/estado")
def status(request: Request, payment_id: uuid.UUID, db: Session = Depends(get_db)):
    payment = db.get(Payment, payment_id)
    if not payment:
        raise HTTPException(404)
    return templates.TemplateResponse(
        request,
        "_test_status.html",
        {"payment": payment, "paid": payment.status == PaymentStatus.CONFIRMED},
    )
