"""Defines the structure of the assessment report and its generated content."""

from dataclasses import dataclass
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict

from backend.technical_extraction.schema import Nonblank

_MAX_FINDING_ENUM_VALUES = 1_000
_MAX_FINDING_ENUM_CHARACTERS = 15_000

REPORT_NOTICE = (
    "This is a preliminary technical assessment. It does not replace professional inspection, "
    "physical tests, or checks of the equipment's safety and operation. The assessment of "
    "temperature, humidity, and altitude is based on geographic data for the selected location, when available. "
    "Actual conditions at the healthcare facility may differ."
)

ReportOutcome = Literal[
    "Incompatibilities identified", "Further assessment required", "No incompatibilities identified",
]


@dataclass(frozen=True)
class ReportFinding:
    """Represent one or more compatibility findings in the final report."""

    name: str
    status: str
    equipment_requirements: str
    assessment: str


@dataclass(frozen=True)
class ReportCategory:
    """Groups compatibility findings by technical category."""

    name: str
    findings: tuple[ReportFinding, ...]


@dataclass(frozen=True)
class ReportSource:
    """Represents a technical document used in the assessment."""

    title: str
    url: str


@dataclass(frozen=True)
class AssessmentReport:
    """Represents the final assessment report used for web and PDF presentation."""

    manufacturer: str
    model: str
    equipment_type: str
    reported_condition: str
    equipment_description: str | None
    location: str
    assessment_date: date
    outcome: ReportOutcome
    assessment_summary: str
    categories: tuple[ReportCategory, ...]
    recommended_actions: tuple[str, ...]
    sources: tuple[ReportSource, ...]
    notice: str = REPORT_NOTICE


class FindingWording(BaseModel):
    """Define the generated content for one or more compatibility findings."""

    model_config = ConfigDict(extra="forbid", strict=True)

    finding_ids: list[str]
    name: Nonblank | None
    equipment_requirements: Nonblank
    assessment: Nonblank


class ReportWording(BaseModel):
    """Defines the structure of the report content."""

    model_config = ConfigDict(extra="forbid", strict=True)

    equipment_description: Nonblank | None
    assessment_summary: Nonblank
    findings: list[FindingWording]
    recommended_actions: list[Nonblank]


def report_wording_schema(finding_ids: tuple[str, ...]) -> dict:
    """Build the JSON schema and include valid finding IDs within the schema limits."""
    schema = ReportWording.model_json_schema()
    if (0 < len(finding_ids) <= _MAX_FINDING_ENUM_VALUES
            and sum(map(len, finding_ids)) <= _MAX_FINDING_ENUM_CHARACTERS):
        schema["$defs"]["FindingWording"]["properties"]["finding_ids"]["items"]["enum"] = list(finding_ids)
    return schema
