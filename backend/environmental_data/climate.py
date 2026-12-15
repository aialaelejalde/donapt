"""
Obtains historical climate data for the destination and
calculates minimum and maximum temperature and humidity values.
"""

import re
from datetime import date, datetime, timedelta

from backend.compatibility.schema import EnvironmentalData
from backend.environmental_data.location import Location, finite_reading
from backend.integrations.open_meteo import OpenMeteoError, fetch_archive

VARIABLES = (
    ("temperature_2m", "°C", "outdoor_temperature_c", "Outdoor temperature", None),
    ("relative_humidity_2m", "%", "outdoor_humidity_pct", "Outdoor relative humidity", (0, 100)),
)


def historical_window(assessment_date: date) -> tuple[date, date]:
    """Return the 60 complete calendar months before the assessment month."""
    first_of_month = assessment_date.replace(day=1)
    return first_of_month.replace(year=first_of_month.year - 5), first_of_month - timedelta(days=1)


def load_environment(location: Location | None, assessment_date: date) -> EnvironmentalData | None:
    """Load outdoor climate ranges for the selected location. Keep its elevation if the archive fails.
    Return None if no location was selected.
    """
    if location is None:
        return None

    start, end = historical_window(assessment_date)
    expected_hours = ((end - start).days + 1) * 24
    provenance = {
        "locality_source": "Open-Meteo Geocoding",
        "latitude": str(location.latitude),
        "longitude": str(location.longitude),
        "requested_start": start.isoformat(),
        "requested_end": end.isoformat(),
        "expected_hours": str(expected_hours),
    }
    limitations = []
    if location.elevation is None:
        limitations.append("Estimated altitude is unavailable for the selected locality.")
    else:
        provenance["altitude_source"] = "Open-Meteo Geocoding elevation"

    try:
        hourly, units, hours = _hourly_data(fetch_archive(location.latitude, location.longitude, start, end),
                                            start, end)
    except OpenMeteoError as error:
        provenance["archive_error"] = str(error)
        hourly, units, hours = {}, {}, []

    ranges = {}
    available_periods = []
    for variable, unit, field, label, limits in VARIABLES:
        readings = _valid_readings(hours, hourly.get(variable), limits=limits) if units.get(variable) == unit else {}
        provenance[f"{variable}_valid_hours"] = str(len(readings))
        if not readings:
            limitations.append(f"{label} estimates are unavailable for the selected locality.")
            continue

        ranges[field] = (min(readings.values()), max(readings.values()))
        available_start = min(readings).date().isoformat()
        available_end = max(readings).date().isoformat()
        provenance[f"{variable}_available_start"] = available_start
        provenance[f"{variable}_available_end"] = available_end
        available_periods.append((available_start, available_end))
        if len(readings) < expected_hours:
            limitations.append(f"{label} estimates use an incomplete hourly record.")

    period = None
    if available_periods:
        provenance.update(archive_source="Open-Meteo Historical Weather API", dataset="ERA5-Land", timezone="UTC")
        period = (min(begin for begin, _ in available_periods), max(finish for _, finish in available_periods))
    return EnvironmentalData(
        locality_id=location.locality_id,
        altitude_m=location.elevation,
        outdoor_temperature_c=ranges.get("outdoor_temperature_c"),
        outdoor_humidity_pct=ranges.get("outdoor_humidity_pct"),
        period=period,
        provenance=provenance,
        limitations=tuple(limitations),
    )


def _hourly_data(data: dict, start: date, end: date) -> tuple[dict, dict, list[datetime | None]]:
    """Validate the hourly response structure and UTC timestamps."""
    offset = data.get("utc_offset_seconds")
    if type(offset) is not int or offset != 0 or data.get("timezone") not in ("GMT", "UTC"):
        raise OpenMeteoError("Historical response does not confirm UTC.")
    hourly, units = data.get("hourly"), data.get("hourly_units")
    if not isinstance(hourly, dict) or not isinstance(units, dict) or not isinstance(hourly.get("time"), list):
        raise OpenMeteoError("Historical response has no usable hourly structure.")

    return hourly, units, [_parse_hour(value, start, end) for value in hourly["time"]]


def _parse_hour(value: object, start: date, end: date) -> datetime | None:
    """Parse an hourly timestamp and check that it falls within the requested period."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00(?::00)?", value):
        return None
    try:
        hour = datetime.fromisoformat(value)
    except ValueError:
        return None
    return hour if start <= hour.date() <= end else None


def _valid_readings(
    hours: list[datetime | None], values: object, *, limits: tuple[float, float] | None = None,
) -> dict[datetime, float]:
    """Filter invalid readings, remove duplicates and exclude conflicting hourly values."""
    if not isinstance(values, list) or len(hours) != len(values):
        return {}
    readings = {}
    conflicts = set()
    for hour, raw_value in zip(hours, values):
        value = finite_reading(raw_value)
        if hour is None or value is None or (limits is not None and not limits[0] <= value <= limits[1]):
            continue
        if readings.setdefault(hour, value) != value:
            conflicts.add(hour)
    for hour in conflicts:
        del readings[hour]
    return readings
