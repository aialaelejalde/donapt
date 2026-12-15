"""
Identifies the destination location and obtains its
geographical coordinates and altitude.
"""

import json
import re
from importlib.resources import files
from math import isfinite
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints, ValidationError

from backend.integrations.open_meteo import OpenMeteoError, search_geocoding

PlaceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
COUNTRY_NAMES = {
    entry["code"]: entry["name"]
    for entry in json.loads(files(__package__).joinpath("countries.json").read_text(encoding="utf-8"))
}
COUNTRY_CODES = frozenset(COUNTRY_NAMES)


class Location(BaseModel):
    """A validated Open-Meteo candidate, identified by its geocoding ID."""

    model_config = ConfigDict(strict=True, frozen=True, extra="ignore")

    id: int = Field(gt=0)
    name: PlaceName
    country_code: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
    country: PlaceName
    admin1: str | None = None
    admin2: str | None = None
    latitude: Annotated[FiniteFloat, Field(ge=-90, le=90)]
    longitude: Annotated[FiniteFloat, Field(ge=-180, le=180)]
    elevation: FiniteFloat | None = None

    @property
    def locality_id(self) -> str:
        """Return the locality identifier as a string."""
        return str(self.id)


def normalize_country_code(value: str) -> str:
    """Return a valid country code from the catalogue in uppercase."""
    code = value.strip()
    if not re.fullmatch(r"[A-Za-z]{2}", code):
        raise ValueError("Provide a two-letter ISO country code.")
    code = code.upper()
    if code not in COUNTRY_CODES:
        raise ValueError("Select a country from the country catalogue.")
    return code


def search_locations(locality: str, country_code: str) -> tuple[Location, ...]:
    """Return country-matched suggestions in provider order, without selecting one."""
    query = locality.strip()
    if not 3 <= len(query) <= 200:
        raise ValueError("Provide 3–200 locality characters.")
    country = normalize_country_code(country_code)
    results = search_geocoding(query, country).get("results", [])
    if not isinstance(results, list):
        raise OpenMeteoError("Open-Meteo returned invalid geocoding results.")

    candidates_by_id: dict[int, list[Location]] = {}
    for row in results:
        if not isinstance(row, dict) or row.get("country_code") != country:
            continue
        data = row | {
            "elevation": finite_reading(row.get("elevation")),
            "latitude": finite_reading(row.get("latitude")),
            "longitude": finite_reading(row.get("longitude")),
        }
        for field in ("admin1", "admin2"):
            label = row.get(field)
            data[field] = (label.strip() or None) if isinstance(label, str) else None
        try:
            candidate = Location.model_validate(data)
        except ValidationError:
            continue
        candidates_by_id.setdefault(candidate.id, []).append(candidate)
    merged = []
    for group in candidates_by_id.values():
        candidate = _merge_candidates(group)
        if candidate is not None:
            merged.append(candidate)
    return tuple(merged)


def select_location(candidates: tuple[Location, ...], geocoding_id: int) -> Location:
    """Return the candidate with the selected ID, or raise ValueError."""
    if type(geocoding_id) is int:
        for candidate in candidates:
            if candidate.id == geocoding_id:
                return candidate
    raise ValueError("Selected location is not in the current search results.")


def finite_reading(value: object) -> float | None:
    """Accept only finite JSON numbers, not booleans or numeric strings."""
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if isfinite(number) else None


def _merge_candidates(candidates: list[Location]) -> Location | None:
    """Reject the candidate if coordinates disagree. Keep it without elevation if elevations disagree."""
    coordinates = {(place.latitude, place.longitude) for place in candidates}
    if len(coordinates) != 1:
        return None

    elevations = {place.elevation for place in candidates if place.elevation is not None}
    elevation = next(iter(elevations)) if len(elevations) == 1 else None
    representative = min(candidates, key=lambda place: (
        place.admin1 is None, place.admin2 is None, place.name, place.country,
        place.admin1 or "", place.admin2 or "",
    ))
    return representative.model_copy(update={"elevation": elevation})
