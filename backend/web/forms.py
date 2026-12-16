"""
Processes and validates form data received from the web
interface before passing it to the assessment workflow.
"""

import json
from datetime import UTC, datetime, timedelta, timezone
from math import isfinite
from typing import Annotated, Literal

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.compatibility.schema import ReviewedAnswers
from backend.environmental_data.location import Location
from backend.workflow.inputs import prepare_assessment_input

_FORM_FIELDS = {"manufacturer", "model", *ReviewedAnswers.model_fields}
_TEXT_LIMITS = {"manufacturer": 200, "model": 200, "locality": 200,
                "equipment_notes": 5000, "facility_notes": 5000}
_ELECTRICAL_FIELDS = {"main_source", "voltage", "frequency", "backup_power"}
Identifier = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class APIError(Exception):
    def __init__(self, status: int, code: str, fields: dict[str, str] | None = None):
        self.status = status
        self.code = code
        self.fields = fields


class Payload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Attempt(Payload):
    attempt_id: Identifier


class Submission(Payload):
    form: dict
    location_ref: Identifier | None = None
    utc_offset_minutes: Annotated[int, Field(ge=-840, le=840)]


class Resubmission(Submission, Attempt):
    pass


class Confirmation(Payload):
    search_id: Identifier
    candidate_id: Annotated[int, Field(gt=0)]


class Clarification(Attempt):
    choice: Literal["detected", "other", "unknown"]
    model: Annotated[str, Field(max_length=200)] | None = None


class Abandonment(Payload):
    interaction_id: Identifier


def read_payload(model: type[Payload]):
    """Create a function to read and validate JSON request bodies with a size limit."""
    async def read(request: Request):
        media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media_type != "application/json":
            raise APIError(415, "unsupported_media_type")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 65536:
                raise APIError(413, "payload_too_large")
            body.extend(chunk)
        try:
            data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            raise APIError(400, "malformed_json") from None
        try:
            return model.model_validate(data)
        except ValidationError as error:
            raise validation_error(error.errors()) from None
    return read


def assessment_input(submission: Submission, location: Location | None):
    form = submission.form.copy()
    errors = {key: "unknown_field" for key in form.keys() - _FORM_FIELDS}
    for key in ("manufacturer", "model", "country", "locality"):
        value = form.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            errors[key] = "required"
        elif not isinstance(value, str):
            errors[key] = "invalid_value"
    for key, limit in _TEXT_LIMITS.items():
        value = form.get(key)
        if isinstance(value, str) and len(value) > limit:
            errors[key] = "too_long"
        elif isinstance(value, str) and any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            errors[key] = "invalid_value"
    if form.get("electricity_supply") == "none":
        errors.update({key: "hidden_field" for key in form.keys() & _ELECTRICAL_FIELDS})
    else:
        for key in ("voltage", "frequency"):
            value = form.get(key)
            if value is not None and not _finite_number(value):
                errors[key] = "invalid_number"
        for key in ("main_source", "backup_power"):
            if form.get(key) in (None, ""):
                errors[key] = "required"
    if errors:
        raise APIError(422, "invalid_input", errors)
    if any(type(value) not in (str, int, float, bool, type(None)) for value in form.values()):
        raise APIError(422, "invalid_input")
    offset = timezone(timedelta(minutes=submission.utc_offset_minutes))
    try:
        return prepare_assessment_input(form, started_at=datetime.now(UTC).astimezone(offset), location=location)
    except ValidationError as error:
        raise validation_error(error.errors()) from None
    except ValueError:
        raise APIError(422, "invalid_input", {"country": "invalid_value"}) from None


def validation_error(details: list[dict]) -> APIError:
    fields = {}
    for item in details:
        key = ".".join(map(str, item["loc"]))
        fields[key] = {
            "missing": "required", "string_too_long": "too_long", "string_too_short": "required",
            "greater_than": "invalid_number", "finite_number": "invalid_number",
            "float_type": "invalid_number", "extra_forbidden": "unknown_field",
        }.get(item["type"], "invalid_value")
    return APIError(422, "invalid_input", fields)


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys.")
    if any(0xD800 <= ord(char) <= 0xDFFF for key in result for char in key):
        raise ValueError("Invalid Unicode in JSON key.")
    return result


def _invalid_constant(value):
    raise ValueError(f"{value} is not valid JSON.")


def _finite_number(value: object) -> bool:
    if type(value) not in (float, int):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False
