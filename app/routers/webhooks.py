import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from standardwebhooks.webhooks import Webhook, WebhookVerificationError

from app.core.config import get_settings
from app.core.db import get_db
from app.models import WebhookEvent
from app.services.payments import handle_codi_qr_payment

router = APIRouter(prefix="/webhooks")


@router.post("/codi")
async def codi_webhook(request: Request, db: Session = Depends(get_db)):
    """Webhook de pey (firmado con Standard Webhooks).

    Se guarda cada solicitud en webhook_events. Solo se procesan las que traen firma válida.
    """
    settings = get_settings()
    raw = await request.body()
    body = raw.decode("utf-8", errors="replace")
    headers = {k.lower(): v for k, v in request.headers.items()}
    webhook_id = headers.get("webhook-id")

    if webhook_id and db.scalar(select(WebhookEvent.id).where(WebhookEvent.webhook_id == webhook_id)):
        return {"ok": True, "duplicate": True}

    signature_valid: bool | None = None
    if settings.codi_webhook_secret:
        try:
            Webhook(settings.codi_webhook_secret).verify(body, headers)
            signature_valid = True
        except WebhookVerificationError:
            signature_valid = False

    event = WebhookEvent(
        provider="codi",
        # un id de una firma inválida no se guarda, para que no bloquee un reintento legítimo
        webhook_id=webhook_id if signature_valid is not False else None,
        signature_valid=signature_valid,
        headers=headers,
        body=body,
    )
    db.add(event)
    db.commit()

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
    if event.event_type == "codi.qr.payment_received":
        result = handle_codi_qr_payment(db, payload)
    event.processed_at = datetime.now(timezone.utc)
    db.commit()
    return {"ok": True, "result": result}
