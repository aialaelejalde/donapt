"""Define the data models used in the compatibility assessment."""


from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from backend.technical_extraction.catalogue import Category
from backend.technical_extraction.schema import DocumentSource, EquipmentOverview, Nonblank, TechnicalRequirement
from backend.technical_extraction.validation import ValidatedExtraction, ValidationDiagnostic

PositiveMeasurement = Annotated[FiniteFloat, Field(gt=0)]
Answer = Literal["yes", "no", "unknown"]
Status = Literal["compatible", "incompatible", "potential_risk", "not_confirmed"]
Applicability = Literal["applicable", "not_applicable", "uncertain"]
Outcome = Literal[
    "Unable to assess", "Something went wrong", "Incompatibilities identified",
    "Further assessment required", "No incompatibilities identified",
]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ReviewedAnswers(_Record):
    """Store the reviewed equipment and facility form answers."""

    equipment_condition: Literal[
        "new", "used_functional", "used_with_faults_or_nonfunctional",
        "used_unknown_functionality", "unknown",
    ]
    country: Nonblank
    locality: Nonblank
    electricity_supply: Literal["reliable", "occasional_outages", "frequent_outages", "none", "unknown"]
    main_source: Literal["grid", "generator", "solar", "combination", "other", "unknown"] | None = None
    voltage: PositiveMeasurement | None = None
    frequency: PositiveMeasurement | None = None
    backup_power: Answer | None = None
    indoor_temperature_control: Answer
    indoor_humidity_control: Answer
    clean_water: Answer
    cleaning_disinfection: Answer
    sterilization: Answer
    technical_maintenance: Answer
    trained_staff: Answer
    equipment_notes: str = ""
    facility_notes: str = ""

    def visible(self) -> dict:
        """Return only the answers to visible form fields."""
        hidden = {"main_source", "voltage", "frequency", "backup_power"}
        return self.model_dump(exclude=hidden if self.electricity_supply == "none" else None)


class EnvironmentalData(_Record):
    """Store geographic and outdoor environmental data for the selected locality."""

    locality_id: Nonblank
    altitude_m: FiniteFloat | None = None
    outdoor_temperature_c: tuple[FiniteFloat, FiniteFloat] | None = None
    outdoor_humidity_pct: tuple[FiniteFloat, FiniteFloat] | None = None
    period: tuple[str, str] | None = None
    provenance: dict[str, str]
    limitations: tuple[str, ...] = ()



@dataclass(frozen=True)
class AssessmentInput:
    """Store the information required to assess equipment compatibility."""
    manufacturer: str
    model: str
    variant_status: Literal["not_specified", "specified", "unknown"]
    extraction: ValidatedExtraction
    answers: ReviewedAnswers
    locality_id: str | None = None
    environment: EnvironmentalData | None = None
    document_urls: tuple[tuple[str, str], ...] = ()
    document_collection_incomplete_due_to_error: bool = False


@dataclass(frozen=True)
class Assignment:
    """Identify an individual requirement or alternative group to be evaluated."""

    requirement_id: str
    members: tuple[str, ...]
    alternative_group: str | None = None


class Evaluation(_Record):
    """Represent the contextual evaluation of a requirement or alternative group."""
    requirement_id: Nonblank
    applicability: Applicability
    status: Status | None
    reason: Nonblank
    evidence: list[Nonblank]
    compatible_option: Nonblank | None


class DeterministicRevision(_Record):
    """A change to an earlier finding based on the equipment or facility notes."""

    requirement_id: Nonblank
    applicability: Applicability
    status: Status | None
    reason: Nonblank
    evidence: list[Nonblank]


class ContextualResponse(_Record):
    """Represent the structured response from the contextual evaluator."""
    evaluations: list[Evaluation]
    deterministic_revisions: list[DeterministicRevision]


@dataclass(frozen=True)
class Finding:
    """Represent an individual compatibility assessment result and its supporting evidence."""

    requirement_id: str
    applicability: Applicability
    status: Status | None
    reason: str
    evidence: tuple[str, ...]
    evaluated_by: Literal["python", "gpt"]
    compatible_option: str | None = None
    synthetic: bool = False


@dataclass(frozen=True)
class ReportingData:
    """Information ready for reporting, without internal diagnostics."""

    outcome: Outcome
    findings: tuple[Finding, ...]
    limitations: tuple[str, ...]
    manufacturer: str
    model: str
    variant_status: str
    locality_id: str | None
    answers: dict[str, object]
    environment: EnvironmentalData | None
    equipment: EquipmentOverview
    requirements: dict[str, TechnicalRequirement]
    assignments: dict[str, Assignment]
    evidence: dict[str, object]
    sources: tuple[DocumentSource, ...]
    document_urls: tuple[tuple[str, str], ...]
    categories: dict[str, tuple[Category, ...]]
    mandatory_warnings: tuple[Finding, ...] = ()


@dataclass(frozen=True)
class AssessmentTrace:
    """Keep internal evidence and associations out of the report payload."""

    non_applicable_findings: tuple[Finding, ...]
    requirements: dict[str, TechnicalRequirement]
    assignments: dict[str, Assignment]
    evidence: dict[str, object]
    sources: tuple[DocumentSource, ...]
    document_urls: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ContextualDiagnostic:
    section: Literal["response", "evaluations", "deterministic_revisions"]
    requirement_id: str | None
    reason: str
    cause: str | None = None


@dataclass(frozen=True)
class AssessmentResult:
    reporting_data: ReportingData
    diagnostics: tuple[ContextualDiagnostic, ...]
    original_findings: tuple[Finding, ...]
    extraction_diagnostics: tuple[ValidationDiagnostic, ...]
    retrieval_diagnostics: tuple[str, ...]
    trace: AssessmentTrace
