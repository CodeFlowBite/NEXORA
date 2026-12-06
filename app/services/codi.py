"""Cliente de CoDi / pey.

PENDIENTE: completar con la documentación de la API (endpoints, autenticación,
formato de la solicitud de cobro y de la confirmación). Por ahora solo deja
listo el cliente HTTP y la configuración.
"""
import httpx

from app.core.config import get_settings


class CodiClient:
    def __init__(self) -> None:
        s = get_settings()
        self._client = httpx.Client(
            base_url=s.codi_base_url,
            headers={"Authorization": f"Bearer {s.codi_api_key}"},
            timeout=15.0,
        )

    def create_charge(self, *, amount: str, reference: str, concept: str) -> dict:
        raise NotImplementedError("Completar con la API de CoDi")

    def get_charge_status(self, reference: str) -> dict:
        raise NotImplementedError("Completar con la API de CoDi")
