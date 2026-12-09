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
    "mW": _Unit("active_power", "W", "0.001"),
    "W": _Unit("active_power", "W"),
    "kW": _Unit("active_power", "W", "1000"),
    "VA": _Unit("apparent_power", "VA"),
    "kVA": _Unit("apparent_power", "VA", "1000"),
    "mA": _Unit("current", "A", "0.001"),
    "A": _Unit("current", "A"),
    "°C": _Unit("temperature", "°C"),
    "°F": _Unit("temperature", "°C", "5", "32", "9"),
    "K": _Unit("temperature", "°C", origin="273.15"),
    "%": _Unit("relative_humidity", "%"),
    "%RH": _Unit("relative_humidity", "%"),
    "mm": _Unit("length", "m", "0.001"),
    "cm": _Unit("length", "m", "0.01"),
    "m": _Unit("length", "m"),
    "km": _Unit("length", "m", "1000"),
    "in": _Unit("length", "m", "0.0254"),
    "ft": _Unit("length", "m", "0.3048"),
    "Pa": _Unit("pressure", "Pa"),
    "hPa": _Unit("pressure", "Pa", "100"),
    "kPa": _Unit("pressure", "Pa", "1000"),
    "MPa": _Unit("pressure", "Pa", "1000000"),
    "mbar": _Unit("pressure", "Pa", "100"),
    "bar": _Unit("pressure", "Pa", "100000"),
    "psi": _Unit("pressure", "Pa", "6894.757293168"),
    "mmHg": _Unit("pressure", "Pa", "133.322387415"),
    "g": _Unit("mass", "kg", "0.001"),
    "kg": _Unit("mass", "kg"),
    "lb": _Unit("mass", "kg", "0.45359237"),
    "mL/min": _Unit("volumetric_flow", "L/min", "0.001"),
    "L/min": _Unit("volumetric_flow", "L/min"),
    "L/h": _Unit("volumetric_flow", "L/min", divisor="60"),
    "m³/h": _Unit("volumetric_flow", "L/min", "1000", divisor="60"),
    "m³/s": _Unit("volumetric_flow", "L/min", "60000"),
    "s": _Unit("time", "s"),
    "min": _Unit("time", "s", "60"),
    "h": _Unit("time", "s", "3600"),
    "days": _Unit("time", "s", "86400"),
    "weeks": _Unit("time", "s", "604800"),
    "months": _Unit("time", "months"),
    "years": _Unit("time", "months", "12"),
    "cycles": _Unit("cycles", "cycles"),
}

_ALIASES = {
    "volts": "V", "volt": "V", "vac": "V", "v ac": "V", "vdc": "V", "v dc": "V",
    "celsius": "°C", "degrees c": "°C", "fahrenheit": "°F", "degrees f": "°F",
    "° c": "°C", "° f": "°F", "% rh": "%RH", "%rh": "%RH",
    "litres/min": "L/min", "liters/min": "L/min", "litre/min": "L/min", "liter/min": "L/min",
    "ml/min": "mL/min", "l/min": "L/min", "l/h": "L/h", "m3/h": "m³/h", "m3/s": "m³/s",
    "seconds": "s", "second": "s", "sec": "s",
    "minutes": "min", "minute": "min", "mins": "min",
    "hour": "h", "hours": "h", "hr": "h", "hrs": "h",
    "day": "days", "week": "weeks", "month": "months", "year": "years", "cycle": "cycles",
}


class NormalizedMeasurement(NamedTuple):
    """Comparable value, unit and dimension; does not replace the original."""

    value: Decimal
    unit: str
    quantity: Quantity


def recognize_unit(unit: str | None, *, quantity: Quantity | None = None) -> str:
    """Recognize a source unit and reject incompatible quantities."""
    if unit is None:
        if quantity == "cycles":
            return "cycles"
        raise ValueError("A documentary unit is required")

    spelling = " ".join(unit.split())
    canonical = spelling if spelling in _UNITS else _ALIASES.get(spelling.casefold())
    if canonical is None:
        raise ValueError(f"Unrecognized unit: {unit!r}")
    if quantity is not None and _UNITS[canonical].quantity != quantity:
        raise ValueError(f"Unit {unit!r} does not measure {quantity}")
    return canonical


def normalize_measurement(
    value: int | float | Decimal,
    unit: str | None,
    *,
    quantity: Quantity | None = None,
) -> NormalizedMeasurement:
    """Convert a measurement to its reference unit."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("Expected a real number")
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Expected a finite number")

    definition = _UNITS[recognize_unit(unit, quantity=quantity)]
    normalized = (number - Decimal(definition.origin)) * Decimal(definition.scale)
    normalized /= Decimal(definition.divisor)
    return NormalizedMeasurement(normalized, definition.reference, definition.quantity)
