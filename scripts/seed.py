"""Datos de demo (idempotente). Uso: python -m scripts.seed"""
from datetime import time

from sqlalchemy import select

from app.core.db import SessionLocal
from app.init_db import init_db
from app.models import Technician, Tenant, TimeSlot

SLOTS = [
    ("09:00-11:00", time(9), time(11)),
    ("11:00-13:00", time(11), time(13)),
    ("14:00-16:00", time(14), time(16)),
    ("16:00-18:00", time(16), time(18)),
]
TECHNICIANS = ["Técnico 1", "Técnico 2", "Técnico 3"]


def seed() -> None:
    init_db()
    with SessionLocal() as db:
        tenant = db.scalar(select(Tenant).where(Tenant.slug == "demo-mantenimiento"))
        if tenant:
            print("Seed ya aplicado.")
            return
        tenant = Tenant(name="Mantenimiento Demo", slug="demo-mantenimiento")
        db.add(tenant)
        db.flush()
        db.add_all([Technician(tenant_id=tenant.id, name=n) for n in TECHNICIANS])
        db.add_all(
            [TimeSlot(tenant_id=tenant.id, label=l, start_time=s, end_time=e) for l, s, e in SLOTS]
        )
        db.commit()
        print("Seed aplicado: 1 negocio, 3 técnicos, 4 franjas.")


if __name__ == "__main__":
    seed()
