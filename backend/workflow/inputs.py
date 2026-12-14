"""
Defines and organizes the equipment and facility input data
required for the assessment.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from struct import pack
from types import MappingProxyType

from pydantic import TypeAdapter

from backend.compatibility.schema import ReviewedAnswers
from backend.environmental_data.location import COUNTRY_CODES, Location
from backend.technical_extraction.schema import Nonblank


_NONBLANK = TypeAdapter(Nonblank)
_ELECTRICAL_FIELDS = ("main_source", "voltage", "frequency", "backup_power")
FormValue = str | int | float | bool | None


@dataclass(frozen=True)
class InitialAssessmentInput:
    manufacturer: str
    model: str
    answers: ReviewedAnswers
    location: Location | None
    local_date: date
    utc_date: date
    original_form: Mapping[str, FormValue]

    def form_fingerprint(self) -> bytes:
        """Create a fingerprint to detect any changes in the form answers or the selected location."""
        def exact(value):
            return ("float", pack("!d", value).hex()) if type(value) is float else (type(value).__name__, value)

        form = sorted((key, exact(value)) for key, value in self.original_form.items())
        location = None if self.location is None else sorted(
            (key, exact(value)) for key, value in self.location.model_dump().items()
        )
        return sha256(json.dumps((form, location), ensure_ascii=True).encode("ascii")).digest()


def prepare_assessment_input(
    form: Mapping[str, FormValue], *, started_at: datetime, location: Location | None = None,
) -> InitialAssessmentInput:
    if started_at.utcoffset() is None:
        raise ValueError("The assessment start time must include the user's UTC offset.")

    original = dict(form)
    if any(type(value) not in (str, int, float, bool, type(None)) for value in original.values()):
        raise ValueError("Form values must be scalar.")

    data = {field: original[field] for field in ReviewedAnswers.model_fields if field in original}
    country = _NONBLANK.validate_python(data.get("country"), strict=True).strip().upper()
    if country not in COUNTRY_CODES:
        raise ValueError("Select a country from the country catalogue.")
    if location is not None and location.country_code != country:
        raise ValueError("The selected location does not belong to the selected country.")
    data["country"] = country

    if data.get("electricity_supply") == "none":
        for field in _ELECTRICAL_FIELDS:
            data.pop(field, None)
    elif data.get("electricity_supply") in ("reliable", "occasional_outages", "frequent_outages", "unknown"):
        for field in ("main_source", "backup_power"):
            if data.get(field) in ("", None):
                raise ValueError(f"{field}: This field is required.")
        for field in ("voltage", "frequency"):
            data[field] = _optional_measurement(data.get(field), field)

    return InitialAssessmentInput(
        manufacturer=_NONBLANK.validate_python(original.get("manufacturer"), strict=True).strip(),
        model=_NONBLANK.validate_python(original.get("model"), strict=True).strip(),
        answers=ReviewedAnswers.model_validate(data),
        location=location,
        local_date=started_at.date(),
        utc_date=started_at.astimezone(UTC).date(),
        original_form=MappingProxyType(original),
    )


def _optional_measurement(value: FormValue, field: str) -> float | int | None:
    if not isinstance(value, str):
        if isinstance(value, bool):
            raise ValueError(f"{field}: Enter a number greater than 0.")
        return value
    value = value.strip()
    if not value:
        return None
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
        raise ValueError(f"{field}: Enter a number greater than 0.")
    return float(value)
