"""
Builds the complete assessment report by organizing equipment
information, compatibility results, recommendations and sources.
"""

from dataclasses import dataclass
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict

from backend.integrations.openai import strict_object
from backend.technical_extraction.schema import Nonblank

REPORT_NOTICE = (
    "This is a preliminary technical assessment. It does not replace professional inspection, "
    "physical tests, or checks of the equipment's safety and operation. The assessment of "
    "temperature, humidity, and altitude is based on geographic data for the selected location. "
    "Actual conditions at the healthcare facility may differ."
)

ReportOutcome = Literal[
    "Incompatibilities identified", "Further assessment required", "No incompatibilities identified",
]


@dataclass(frozen=True)
class ReportFinding:
    """Represents an individual compatibility finding in the final report."""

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
    """Defines the content generated for an individual compatibility finding."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: Nonblank | None
    equipment_requirements: Nonblank
    assessment: Nonblank


class ReportWording(BaseModel):
    """Defines the structure of the report content."""

    model_config = ConfigDict(extra="forbid", strict=True)

    equipment_description: Nonblank | None
    assessment_summary: Nonblank
    findings: dict[str, FindingWording]
    recommended_actions: list[Nonblank]


def report_wording_schema(finding_ids: tuple[str, ...], predefined_names: dict[str, str]) -> dict:
    """Build a report-specific JSON schema with the required finding IDs and name types."""
    schema = ReportWording.model_json_schema()
    row_properties = schema["$defs"]["FindingWording"]["properties"]
    row_kinds = {key: "PredefinedName" if key in predefined_names else "GeneratedName" for key in finding_ids}
    definitions = {
        kind: strict_object(row_properties | {"name": {"type": name_type}})
        for kind, name_type in (("PredefinedName", "null"), ("GeneratedName", "string"))
        if kind in row_kinds.values()
    }
    schema["properties"]["findings"] = strict_object({
        key: {"$ref": f"#/$defs/{kind}"} for key, kind in row_kinds.items()
    })
    if definitions:
        schema["$defs"] = definitions
    else:
        del schema["$defs"]

    objects = (schema, schema["properties"]["findings"], *definitions.values())
    property_count = sum(len(item["properties"]) for item in objects)
    string_length = sum(len(key) for item in objects for key in item["properties"]) + sum(map(len, definitions))
    if property_count > 5000 or string_length > 120_000:
        raise ValueError("Report schema exceeds the Structured Outputs size limits.")
    return schema
