"""Cliente de la API de pey para CoDi (https://docs.pey.mx).

Autenticación: API key como Bearer token. Base URL: https://api.pey.mx
Por ahora solo se usa POST /codi/qr.
"""
from decimal import Decimal

import httpx

from app.core.config import get_settings


class CodiError(Exception):
    def __init__(self, status_code: int, error_type: str, message: str, request_id: str | None = None):
        super().__init__(f"[{status_code}] {error_type}: {message} (requestId={request_id})")
        self.status_code = status_code
        self.error_type = error_type
        self.message = message
        self.request_id = request_id


class CodiClient:
    def __init__(self) -> None:
        s = get_settings()
        if not s.codi_api_key:
            raise CodiError(0, "CONFIG", "CODI_API_KEY no está configurada")
        self._bank_account_id = s.codi_bank_account_id or None
        self._http = httpx.Client(
            base_url=s.codi_base_url,
            headers={"Authorization": f"Bearer {s.codi_api_key}"},
            timeout=20.0,
        )

    def create_qr(
        self,
        *,
        amount: Decimal,
        concept: str,
        expiration: int,
        num_ref: str,
        metadata: dict | None = None,
        generate_image: bool = True,
    ) -> dict:
        """Crea un QR CoDi. Devuelve {"id": IDC, "qrString": ..., "qrImage": base64 PNG | None}.

        - expiration: 0 (sin expiración) o >= 360 segundos. Un QR se puede pagar varias veces
          mientras no expire.
        - concept: máximo 40 caracteres.
        - num_ref: 1 a 7 dígitos.
        """
        if expiration != 0 and expiration < 360:
            raise ValueError("expiration debe ser 0 o al menos 360 segundos")
        body: dict = {
            "amount": float(amount),
            "concept": concept[:40],
            "expiration": expiration,
            "numRef": num_ref,
            "generateImage": generate_image,
        }
        if self._bank_account_id:
            body["bankAccountId"] = self._bank_account_id
        if metadata:
            body["metadata"] = metadata

        resp = self._http.post("/codi/qr", json=body)
        if resp.status_code != 201:
            try:
                err = resp.json().get("error", {})
            except ValueError:
                err = {}
            raise CodiError(
                resp.status_code,
                err.get("type", "UNKNOWN"),
                err.get("message", resp.text[:200]),
                err.get("requestId"),
            )
        return resp.json()
