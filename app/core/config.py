from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "NEXORA"
    environment: str = "development"
    database_url: str
    auto_create_tables: bool = False
    reservation_hold_minutes: int = 10
    public_base_url: str = ""

    codi_base_url: str = "https://api.pey.mx"
    codi_bank_account_id: str = ""
    enable_test_routes: bool = False
    codi_api_key: str = ""
    codi_webhook_secret: str = ""

    # Clave de acceso al panel del negocio (/panel). Vacía = panel deshabilitado.
    admin_key: str = ""
    # Tope opcional del anticipo (MXN) para pruebas/demos con dinero real. Vacío = sin tope.
    demo_max_deposit: str = ""
    # Solo demos: el QR se genera sin llamar a pey y aparece un botón "Simular pago".
    # Apagado por defecto. Nunca debe usarse para cobrar de verdad.
    enable_payment_simulation: bool = False

    # IA que estructura la petición del cliente (/solicitar). Cualquier proveedor con API
    # compatible con "chat/completions" de OpenAI (OpenAI, Gemini, Groq...). Sin clave o
    # sin modelo, /solicitar responde que no está disponible y /reservar sigue funcionando.
    ai_api_key: str = ""
    ai_base_url: str = "https://api.openai.com/v1"
    ai_model: str = ""
    # "none" (default): el prompt pide JSON y el código lo valida; funciona en cualquier proveedor.
    # "json_object": además envía response_format=json_object (OpenAI y similares; Gemini puede rechazarlo).
    ai_json_mode: str = "none"

    @property
    def sqlalchemy_url(self) -> str:
        """Normaliza la URL para usar el driver psycopg (v3)."""
        url = self.database_url
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql+psycopg://", 1)
        elif url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+psycopg://", 1)
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()