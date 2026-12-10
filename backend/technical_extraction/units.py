"""Recognise, normalise, and convert physical units used in extracted
technical specifications while preserving their original values and units.
"""


from decimal import Decimal
from typing import NamedTuple

from backend.technical_extraction.catalogue import Quantity


class _Unit(NamedTuple):
    """Define the conversion of a unit to its reference unit."""

    quantity: Quantity
    reference: str
    scale: str = "1"
    origin: str = "0"
    divisor: str = "1"


_UNITS = {
    "mV": _Unit("voltage", "V", "0.001"),
    "V": _Unit("voltage", "V"),
    "kV": _Unit("voltage", "V", "1000"),
    "Hz": _Unit("frequency", "Hz"),
    "kHz": _Unit("frequency", "Hz", "1000"),
    "MHz": _Unit("frequency", "Hz", "1000000"),
    "°C": _Unit("temperature", "°C"),
    "°F": _Unit("temperature", "°C", "5", "32", "9"),
    "K": _Unit("temperature", "°C", origin="273.15"),
    "%": _Unit("relative_humidity", "%"),
    "mm": _Unit("length", "m", "0.001"),
    "cm": _Unit("length", "m", "0.01"),
    "m": _Unit("length", "m"),
    "km": _Unit("length", "m", "1000"),
    "in": _Unit("length", "m", "0.0254"),
    "ft": _Unit("length", "m", "0.3048"),
}

_ALIASES = {
    "volts": "V", "volt": "V", "vac": "V", "v ac": "V", "vdc": "V", "v dc": "V",
    "volt ac": "V", "volts ac": "V", "volt dc": "V", "volts dc": "V",
    "celsius": "°C", "degrees c": "°C", "fahrenheit": "°F", "degrees f": "°F",
    "° c": "°C", "° f": "°F", "% rh": "%", "%rh": "%",
    "percent": "%", "per cent": "%", "percentage": "%", "percent rh": "%",
    "percent relative humidity": "%", "% relative humidity": "%",
    "degree celsius": "°C", "degrees celsius": "°C",
    "degree fahrenheit": "°F", "degrees fahrenheit": "°F", "kelvin": "K",
    "millivolt": "mV", "millivolts": "mV", "kilovolt": "kV", "kilovolts": "kV",
    "hertz": "Hz", "kilohertz": "kHz", "megahertz": "MHz",
    "millimeter": "mm", "millimeters": "mm", "millimetre": "mm", "millimetres": "mm",
    "centimeter": "cm", "centimeters": "cm", "centimetre": "cm", "centimetres": "cm",
    "meter": "m", "meters": "m", "metre": "m", "metres": "m",
    "kilometer": "km", "kilometers": "km", "kilometre": "km", "kilometres": "km",
    "inch": "in", "inches": "in", "foot": "ft", "feet": "ft",
}


class NormalizedMeasurement(NamedTuple):
    """Comparable value, unit and dimension; does not replace the original."""

    value: Decimal
    unit: str
    quantity: Quantity


def is_humidity_point_unit(unit: str) -> bool:
    """Identify absolute humidity deviation units."""
    return " ".join(unit.casefold().split()) in {
        "% rh", "%rh", "percent rh", "% relative humidity", "percent relative humidity",
        "percentage point", "percentage points",
    }


def recognize_unit(unit: str, *, quantity: Quantity | None = None) -> str:
    """Recognize a source unit and reject incompatible quantities."""
    spelling = " ".join(unit.split())
    canonical = spelling if spelling in _UNITS else _ALIASES.get(spelling.casefold())
    if canonical is None:
        raise ValueError(f"Unrecognized unit: {unit!r}")
    if quantity is not None and _UNITS[canonical].quantity != quantity:
        raise ValueError(f"Unit {unit!r} does not measure {quantity}")
    return canonical


def normalize_measurement(
    value: int | float | Decimal,
    unit: str,
    *,
    quantity: Quantity | None = None,
    deviation: bool = False,
) -> NormalizedMeasurement:
    """Convert a measurement or deviation to its reference unit."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("Expected a real number")
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Expected a finite number")

    definition = _UNITS[recognize_unit(unit, quantity=quantity)]
    if not deviation:
        number -= Decimal(definition.origin)
    normalized = number * Decimal(definition.scale)
    normalized /= Decimal(definition.divisor)
    return NormalizedMeasurement(normalized, definition.reference, definition.quantity)
