import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from standardwebhooks.webhooks import Webhook, WebhookVerificationError

from app.core.config import get_settings
from app.core.db import get_db
from app.models import WebhookEvent
from app.services.payments import handle_codi_qr_payment

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks")


@router.post("/codi")
async def codi_webhook(request: Request, db: Session = Depends(get_db)):
    """Webhook de pey (firmado con Standard Webhooks).

    Se guarda cada solicitud en webhook_events. Solo se procesan las que traen firma válida.

    Un webhook_id cuenta como duplicado solo si ya se PROCESÓ (processed_at). Si el primer
    intento falló a mitad de camino, el reintento de pey con el mismo webhook-id se vuelve a
    procesar (es seguro: handle_codi_qr_payment es idempotente por transactionId).
    """
    settings = get_settings()
    raw = await request.body()
    body = raw.decode("utf-8", errors="replace")
    headers = {k.lower(): v for k, v in request.headers.items()}
    webhook_id = headers.get("webhook-id")

    existing = (
        db.scalar(select(WebhookEvent).where(WebhookEvent.webhook_id == webhook_id))
        if webhook_id
        else None
    )
    if existing is not None and existing.processed_at is not None:
        return {"ok": True, "duplicate": True}

    signature_valid: bool | None = None
    if settings.codi_webhook_secret:
        try:
            Webhook(settings.codi_webhook_secret).verify(body, headers)
            signature_valid = True
        except WebhookVerificationError:
            signature_valid = False

    if existing is not None and signature_valid is not False:
        # Reintento de un webhook que no llegó a procesarse: se reutiliza su fila.
        event = existing
        event.signature_valid = signature_valid
        event.headers = headers
        event.body = body
    else:
        # Primera vez, o firma inválida (aunque comparta webhook-id con uno legítimo, no
        # puede modificar la fila original: se guarda aparte y sin webhook_id).
        event = WebhookEvent(
            provider="codi",
            # un id de una firma inválida no se guarda, para que no bloquee un reintento legítimo
            webhook_id=webhook_id if signature_valid is not False else None,
            signature_valid=signature_valid,
            headers=headers,
            body=body,
        )
        db.add(event)

    try:
        db.commit()
    except IntegrityError:
        # Dos entregas simultáneas del mismo webhook-id: la otra ya lo está procesando.
        db.rollback()
        return {"ok": True, "duplicate": True}

    if signature_valid is False:
        raise HTTPException(status_code=401, detail="Firma inválida")
    if signature_valid is None:
        return {"ok": True, "processed": False, "note": "CODI_WEBHOOK_SECRET no configurado"}

    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="JSON inválido")

    event.event_type = payload.get("type")
    result = None
    try:
        if event.event_type == "codi.qr.payment_received":
            result = handle_codi_qr_payment(db, payload)
        event.processed_at = datetime.now(timezone.utc)
        db.commit()
    except Exception:
        # Se deshace lo que quedó a medias; el evento sigue sin processed_at y pey reintentará.
        db.rollback()
        logger.exception("Error procesando el webhook %s", webhook_id)
        raise HTTPException(status_code=500, detail="Error al procesar el webhook")
    return {"ok": True, "result": result}