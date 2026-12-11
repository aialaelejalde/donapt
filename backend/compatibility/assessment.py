"""
Run deterministic and contextual compatibility evaluations,
validate their results and determine the overall compatibility outcome.
"""


from collections import defaultdict
from dataclasses import asdict

from backend.compatibility import contextual_evaluation, contextual_validation, direct_evaluation, result
from backend.compatibility.schema import (
    AssessmentInput, ReportingData, AssessmentResult, Assignment, ContextualDiagnostic, Finding,
)
from backend.technical_extraction.schema import Evidence


def assess(inputs: AssessmentInput) -> AssessmentResult:
    """Evaluate equipment compatibility with the receiving healthcare facility."""
    extraction = inputs.extraction
    requirements, assignments, evidence = _index(extraction.requirements)
    answers = inputs.answers.visible()
    form_refs = {key: f"form:{key}" for key, value in answers.items()
                 if value is not None and (not isinstance(value, str) or value.strip())}
    evidence.update({ref: answers[key] for key, ref in form_refs.items()})
    has_notes = bool({"equipment_notes", "facility_notes"} & form_refs.keys())
    environment = inputs.environment
    if environment is not None and environment.locality_id != inputs.locality_id:
        environment = None
    geographic = environment.model_dump(exclude_none=True) if environment is not None else {}
    evidence.update({f"geo:{key}": value for key, value in geographic.items()})

    condition_id = direct_evaluation.REPORTED_CONDITION
    while condition_id in assignments:
        condition_id = f"_{condition_id}"
    condition = direct_evaluation.reported_condition(answers, condition_id)
    deterministic = {condition_id: condition}
    pending = {}
    for key, assignment in assignments.items():
        finding = None
        if assignment.alternative_group is None:
            item = requirements[key]
            if item.value == "unknown":
                finding = Finding(key, "uncertain", "not_confirmed",
                                  "The specification is not documented in the available information.", (), "python")
            elif inputs.variant_status != "unknown" or not item.models:
                finding = direct_evaluation.evaluate(key, requirements, answers, environment)
        if finding is None:
            pending[key] = assignment
        else:
            deterministic[key] = finding

    limitations = ()
    if extraction.retrieval_diagnostics or any(
        item.location != "conflict_group" for item in extraction.diagnostics
    ):
        limitations += ("Some technical documentation could not be fully verified.",)
    if inputs.variant_status == "unknown":
        limitations += ("The exact equipment version is not known. Check the equipment label.",)
    if environment is not None:
        limitations += environment.limitations

    findings = tuple(deterministic.values())
    diagnostics = ()
    originals = ()
    technical_failure = False
    if (pending or has_notes) and any(item.value != "unknown" and item.evidence for item in requirements.values()):
        context = {
            "equipment": {
                "manufacturer": inputs.manufacturer, "model": inputs.model,
                "variant_status": inputs.variant_status,
            },
            "assignments": [asdict(item) for item in pending.values()],
            "requirements": {
                key: item.model_dump(mode="json", exclude={"evidence"}) | {
                    "evidence": [f"doc:{key}:{i}" for i in range(len(item.evidence))]
                } for key, item in requirements.items()
            },
            "incomplete_options": sorted(extraction.incomplete_options),
            "deterministic_findings": [asdict(item) for item in findings],
            "visible_answers": {key: form_refs.get(key) for key in answers},
            "environment": {key: f"geo:{key}" for key in geographic} if environment is not None else None,
            "evidence": {key: value.model_dump(mode="json") if isinstance(value, Evidence) else value
                         for key, value in evidence.items()},
        }
        try:
            raw = contextual_evaluation.evaluate(context)
        except (ValueError, RuntimeError, OSError) as error:
            findings += tuple(contextual_validation.unconfirmed_finding(item) for item in pending.values())
            code = error.code if isinstance(error, contextual_evaluation.ContextualFailure) else type(error).__name__
            diagnostics = (ContextualDiagnostic("response", None, code),)
            technical_failure = unidentified = True
        else:
            findings, diagnostics, originals, unidentified = contextual_validation.validate_response(
                raw, pending, deterministic, requirements, evidence, extraction.incomplete_options,
            )
            technical_failure = any(finding.synthetic for finding in findings)
        if has_notes and unidentified:
            limitations += ("The check for conflicts with the additional information was incomplete.",)

    outcome = result.summarize(findings, assignments, requirements, limitations, technical_failure)
    reporting_data = _prepare_reporting_data(inputs, requirements, assignments, evidence, answers, environment,
                             findings, outcome, limitations, condition_id)
    return AssessmentResult(reporting_data, diagnostics, originals, extraction.diagnostics, extraction.retrieval_diagnostics)


def _index(extracted_requirements):
    """Keep original group IDs and use distinct IDs for individual requirements."""
    groups = defaultdict(list)
    requirements = {}
    evidence = {}
    group_names = {item.alternative_group for item in extracted_requirements}
    assignments = {}
    for index, item in enumerate(extracted_requirements, 1):
        key = f"R{index}"
        while key in group_names:
            key = f"_{key}"
        requirements[key] = item
        evidence.update({f"doc:{key}:{i}": quote for i, quote in enumerate(item.evidence)})
        if item.alternative_group is None:
            assignments[key] = Assignment(key, (key,))
        else:
            groups[item.alternative_group].append(key)
    assignments.update({key: Assignment(key, tuple(members), key) for key, members in groups.items()})
    return requirements, assignments, evidence


def _prepare_reporting_data(inputs, requirements, assignments, evidence, answers, environment,
                    findings, outcome, limitations, condition_id):
    excluded = {finding.requirement_id for finding in findings if finding.applicability == "not_applicable"}
    report_assignments = {key: item for key, item in assignments.items() if key not in excluded}
    report_requirements = {
        key: requirements[key] for assignment in report_assignments.values() for key in assignment.members
    }
    categories = {
        key: tuple(dict.fromkeys(requirements[member].category for member in assignment.members))
        for key, assignment in report_assignments.items()
    }
    categories[condition_id] = ("equipment_condition_and_service_life",)
    report_findings = tuple(finding for finding in findings if finding.status is not None)
    used_refs = dict.fromkeys(ref for finding in report_findings for ref in finding.evidence)
    report_evidence = {ref: evidence[ref] for ref in used_refs}
    used_sources = {item.document_id for item in report_evidence.values() if isinstance(item, Evidence)}
    equipment = inputs.extraction.equipment
    used_sources.update(quote.document_id for field in (equipment.type, equipment.description)
                        for quote in field.evidence)
    sources = tuple(source for source in inputs.extraction.sources if source.document_id in used_sources)
    document_urls = tuple((key, url) for key, url in inputs.document_urls if key in used_sources)
    return ReportingData(
        outcome, report_findings, limitations, inputs.manufacturer, inputs.model, inputs.variant_status,
        inputs.locality_id, answers, environment, equipment, report_requirements, report_assignments,
        report_evidence, sources, document_urls, categories,
    )
