"""Catálogo de servicios de demo y regla del anticipo de NEXORA.

Regla: el anticipo es un porcentaje del precio total del servicio.
El catálogo vive en código (no en la base de datos), así que no requiere
migración ni cambios en models.py. Los precios están en MXN.

Ubicación sugerida: app/services/pricing.py
"""

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

# Porcentaje del precio total que se cobra como anticipo con CoDi.
DEPOSIT_PERCENT = Decimal("30")

_CENTS = Decimal("0.01")


@dataclass(frozen=True)
class Service:
    code: str          # se guarda en service_requests.service_type
    name: str          # texto que ve el cliente
    price: Decimal     # precio total en MXN


SERVICES: tuple[Service, ...] = (
    Service("mant_aire", "Mantenimiento de aire acondicionado", Decimal("850.00")),
    Service("instalacion_minisplit", "Instalación de minisplit", Decimal("2500.00")),
    Service("plomeria_fugas", "Reparación de fugas de plomería", Decimal("650.00")),
    Service("revision_electrica", "Revisión eléctrica residencial", Decimal("700.00")),
    Service("mant_boiler", "Mantenimiento de boiler o calentador", Decimal("750.00")),
)

_BY_CODE = {s.code: s for s in SERVICES}


class UnknownServiceError(ValueError):
    """El código de servicio no existe en el catálogo."""


@dataclass(frozen=True)
class Quote:
    service: Service
    amount_total: Decimal
    deposit_amount: Decimal


def get_service(code: str) -> Service:
    try:
        return _BY_CODE[code]
    except KeyError:
        raise UnknownServiceError(f"Servicio desconocido: {code!r}") from None


def calculate_deposit(amount_total: Decimal) -> Decimal:
    """Anticipo = total × porcentaje, redondeado a centavos (mitad hacia arriba)."""
    return (amount_total * DEPOSIT_PERCENT / Decimal("100")).quantize(
        _CENTS, rounding=ROUND_HALF_UP
    )


def quote(code: str) -> Quote:
    """Precio total y anticipo para un servicio del catálogo."""
    service = get_service(code)
    return Quote(
        service=service,
        amount_total=service.price,
        deposit_amount=calculate_deposit(service.price),
    )