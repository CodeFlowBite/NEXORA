from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.templates import templates
from app.models import Technician, Tenant

router = APIRouter()


@router.get("/")
def index(request: Request, db: Session = Depends(get_db)):
    ctx = {
        "tenants": db.scalar(select(func.count()).select_from(Tenant)),
        "technicians": db.scalar(select(func.count()).select_from(Technician)),
    }
    return templates.TemplateResponse(request, "index.html", ctx)
