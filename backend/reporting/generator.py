"""
Generates and validates the assessment report content
based on the compatibility assessment results.
"""

import json
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import cast

from pydantic import BaseModel

from backend.compatibility.schema import ReportingData
from backend.environmental_data.location import COUNTRY_NAMES
from backend.integrations import openai
from backend.integrations.processing_interruption import check_cancelled
from backend.integrations.public_web import UnsafeAddress, validated_https_hostname
from backend.integrations.temporary_process import SafeWorkerError
from backend.settings import REPORTING_MODEL, REPORTING_OUTPUT_TOKENS, REPORTING_REASONING_EFFORT
from backend.technical_extraction.catalogue import CATEGORIES, PARAMETERS

from .report import (
    AssessmentReport, ReportCategory, ReportFinding, ReportOutcome, ReportSource, ReportWording,
    report_wording_schema,
)

_PROMPT = Path(__file__).with_name("prompts") / "report_generation.txt"
_TRANSIENT_HTTP_STATUSES = {408, 429, 500, 502, 503, 504}
_STATUS_LABELS = {
    "incompatible": "Incompatible",
    "potential_risk": "Potential risk",
    "not_confirmed": "Not confirmed",
    "compatible": "Compatible",
}
_CATEGORY_LABELS = {
    "power_supply": "Power supply",
    "environmental_conditions": "Environmental conditions",
    "infrastructure_and_installation": "Infrastructure and installation",
    "accessories_and_consumables": "Accessories and consumables",
    "maintenance_and_spare_parts": "Maintenance and spare parts",
    "cleaning_and_reprocessing": "Cleaning and reprocessing",
    "staff_training": "Staff training",
    "equipment_condition_and_service_life": "Equipment condition and service life",
}
_CONDITION_LABELS = {
    "new": "New",
    "used_functional": "Used and functional",
    "used_with_faults_or_nonfunctional": "Used with faults or non-functional",
    "used_unknown_functionality": "Used with unknown functionality",
    "unknown": "I don't know",
}


class ReportGenerationError(RuntimeError):
    """Raised when the assessment report cannot be generated."""


def generate_report(data: ReportingData, assessment_date: date) -> AssessmentReport:
    """Generate and validate the final assessment report."""
    if data.outcome in ("Unable to assess", "Something went wrong"):
        raise ValueError("This assessment has no report.")

    names = _public_names(data)
    statuses = {finding.requirement_id: finding.status for finding in data.findings}
    if len(statuses) != len(data.findings):
        raise ValueError("The assessment contains duplicate public finding IDs.")
    categories = {
        key: next(category for category in CATEGORIES if category in data.categories[key])
        for key in statuses
    }
    try:
        instructions = _PROMPT.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ReportGenerationError("The report instructions could not be loaded.") from None
    reporting_input = asdict(data)
    reporting_input.pop("document_urls")
    payload = {
        "model": REPORTING_MODEL,
        "reasoning": {"effort": REPORTING_REASONING_EFFORT},
        "instructions": instructions,
        "input": json.dumps(
            {"reporting_data": reporting_input, "predefined_public_names": names, "public_categories": categories},
            default=_serialize_evidence, ensure_ascii=False, allow_nan=False,
        ),
        "text": {"format": {
            "type": "json_schema", "name": "report_generation", "strict": True,
            "schema": report_wording_schema(tuple(statuses)),
        }},
        "max_output_tokens": REPORTING_OUTPUT_TOKENS,
        "truncation": "disabled",
    }

    failure_message = "The report wording could not be generated."
    failure: Exception
    for _ in range(2):
        check_cancelled()
        try:
            response = openai.metered_response(payload, openai.create_response)
        except openai.OpenAIRequestError as error:
            if error.code != "provider_timeout" and error.status not in _TRANSIENT_HTTP_STATUSES:
                raise ReportGenerationError(failure_message) from error
            failure = error
            continue
        except SafeWorkerError as error:
            failure = error
            continue
        except ValueError:
            raise ReportGenerationError(failure_message) from ValueError("Invalid report request configuration.")

        try:
            output = openai.completed_output(response)
            if any(item["type"] == "function_call" for item in output):
                raise ValueError("Unexpected tool call.")
            if response.get("incomplete_details"):
                raise ValueError("Incomplete report wording.")
            wording = ReportWording.model_validate(openai.read_output_json(output, reject_duplicate_keys=True))
            _validate_wording(wording, categories, statuses, names)
        except ValueError:
            failure = ValueError("Invalid report response.")
            continue
        return _compose(data, assessment_date, categories, statuses, names, wording)
    raise ReportGenerationError(failure_message) from failure


def _serialize_evidence(value: object) -> dict:
    """Convert structured evidence into JSON-compatible data."""
    if not isinstance(value, BaseModel):
        raise TypeError("Unexpected reporting data type.")
    return value.model_dump(mode="json")


def _public_names(data: ReportingData) -> dict[str, str]:
    """Retrieve predefined public names for individual compatibility findings."""
    names = {}
    for finding in data.findings:
        key = finding.requirement_id
        assignment = data.assignments.get(key)
        if assignment is None:
            names[key] = "Reported equipment condition"
        elif assignment.alternative_group is None:
            parameter = PARAMETERS.get(data.requirements[assignment.members[0]].parameter)
            if parameter and parameter.public_name:
                names[key] = parameter.public_name
    return names


def _validate_wording(wording: ReportWording, categories: dict, statuses: dict, names: dict[str, str]) -> None:
    """Check finding IDs, grouping, and names."""
    ids = [key for row in wording.findings for key in row.finding_ids]
    if len(ids) != len(statuses) or set(ids) != statuses.keys():
        raise ValueError("Invalid report finding IDs.")
    for row in wording.findings:
        if not row.finding_ids:
            raise ValueError("Report entry has no finding IDs.")
        if len({(categories[key], statuses[key]) for key in row.finding_ids}) != 1:
            raise ValueError("Report entry mixes categories or statuses.")
        predefined = len(row.finding_ids) == 1 and row.finding_ids[0] in names
        if (row.name is None) != predefined:
            raise ValueError("Invalid report finding name.")
    if any(value is not None and value.strip() == "null"
           for value in (wording.equipment_description, *(row.name for row in wording.findings))):
        raise ValueError("Use JSON null instead of the string 'null'.")
    if len({action.strip() for action in wording.recommended_actions}) != len(wording.recommended_actions):
        raise ValueError("Duplicate recommended actions.")


def _compose(
    data: ReportingData, assessment_date: date, categories: dict, statuses: dict,
    names: dict[str, str], wording: ReportWording,
) -> AssessmentReport:
    """Combine assessment results and generated content into the final report."""
    positions = {key: index for index, key in enumerate(statuses)}
    status_priority = {status: index for index, status in enumerate(_STATUS_LABELS)}
    display_rows = (
        row for row in wording.findings
        if statuses[row.finding_ids[0]] in status_priority
    )
    rows = sorted(
        display_rows,
        key=lambda row: (
            status_priority[statuses[row.finding_ids[0]]],
            min(positions[key] for key in row.finding_ids),
        ),
    )
    grouped: dict[str, list[ReportFinding]] = {category: [] for category in CATEGORIES}
    for row in rows:
        key = row.finding_ids[0]
        grouped[categories[key]].append(ReportFinding(
            names[key] if row.name is None else row.name,
            _STATUS_LABELS[statuses[key]], row.equipment_requirements, row.assessment,
        ))

    equipment_type = data.equipment.type.value
    country = str(data.answers["country"])
    return AssessmentReport(
        manufacturer=data.manufacturer,
        model=data.model,
        equipment_type="Not confirmed" if equipment_type == "unknown" else equipment_type,
        reported_condition=_CONDITION_LABELS[data.answers["equipment_condition"]],
        equipment_description=wording.equipment_description,
        location=f"{data.answers['locality']}, {COUNTRY_NAMES.get(country.upper(), country)}",
        assessment_date=assessment_date,
        outcome=cast(ReportOutcome, data.outcome),
        assessment_summary=wording.assessment_summary,
        categories=tuple(ReportCategory(_CATEGORY_LABELS[key], tuple(grouped[key]))
                         for key in CATEGORIES if grouped[key]),
        recommended_actions=tuple(wording.recommended_actions),
        sources=_sources(data),
    )


def _sources(data: ReportingData) -> tuple[ReportSource, ...]:
    """List the used documents with well-formed HTTPS links."""
    urls = {}
    for document_id, url in data.document_urls:
        try:
            validated_https_hostname(url)
        except UnsafeAddress:
            continue
        urls.setdefault(document_id, url)
    return tuple(ReportSource(source.title, urls[source.document_id])
                 for source in data.sources if source.document_id in urls)
