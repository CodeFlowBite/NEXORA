from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.models import WebhookEvent

router = APIRouter(prefix="/webhooks")


@router.post("/codi")
async def codi_webhook(request: Request, db: Session = Depends(get_db)):
    """Guarda el webhook crudo para ver el formato real de CoDi en el primer pago.
    La validación de firma y la confirmación de reservas se agregan después."""
    raw = await request.body()
    db.add(
        WebhookEvent(
            provider="codi",
            headers=dict(request.headers),
            body=raw.decode("utf-8", errors="replace"),
        )
    )
    db.commit()
    return {"ok": True}
