"""Crea las tablas (idempotente). Uso: python -m app.init_db"""
from sqlalchemy import text

from app.core.db import Base, engine
from app import models  # noqa: F401  (registra los modelos)


def init_db() -> None:
    Base.metadata.create_all(engine)
    if engine.dialect.name == "postgresql":
        # Supabase expone el esquema public por su API REST. Con RLS activado y sin
        # políticas, anon/authenticated no ven nada; el backend (rol postgres) sí.
        with engine.begin() as conn:
            for table in Base.metadata.tables:
                conn.execute(text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))


if __name__ == "__main__":
    init_db()
    print("Tablas listas.")
