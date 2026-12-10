"""Aísla las pruebas del entorno de quien las corre (.env, variables de la terminal).

- Siempre SQLite en memoria: las pruebas nunca deben tocar tu base real (Supabase).
- Variables de configuración que cambian el comportamiento se neutralizan en cada prueba;
  la prueba que las necesite las fija explícitamente.
"""
import os

# Forzado (no setdefault): una DATABASE_URL exportada en la terminal no debe colarse aquí.
os.environ["DATABASE_URL"] = "sqlite://"

import pytest

from app.core.config import get_settings


@pytest.fixture(autouse=True)
def _entorno_aislado(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "demo_max_deposit", "")   # sin tope de anticipo
    monkeypatch.setattr(settings, "admin_key", "")          # sin clave del panel
    monkeypatch.setattr(settings, "auto_create_tables", False)  # el lifespan no crea tablas ni siembra
    monkeypatch.setattr(settings, "enable_payment_simulation", False)  # sin simulación de pagos