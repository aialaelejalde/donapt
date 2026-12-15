"""
Run deterministic and contextual compatibility evaluations,
validate their results and determine the overall compatibility outcome.
"""


from collections import defaultdict
from dataclasses import asdict

from backend.compatibility import contextual_evaluation, contextual_validation, direct_evaluation, result
from backend.compatibility.schema import (
    AssessmentInput, AssessmentResult, AssessmentTrace, Assignment, ContextualDiagnostic, Finding, ReportingData,
)
from backend.technical_extraction.schema import Evidence


def assess(inputs: AssessmentInput) -> AssessmentResult:
    """Evaluate equipment compatibility with the receiving healthcare facility."""
    extraction = inputs.extraction
    requirements, assignments, evidence, document_refs = _index(extraction.requirements)
    answers = inputs.answers.visible()
    form_refs = {key: f"form:{key}" for key, value in answers.items()
                 if value is not None and (not isinstance(value, str) or value.strip())}
    evidence.update({ref: answers[key] for key, ref in form_refs.items()})
    has_notes = bool(contextual_validation.NOTE_REFS & evidence.keys())
    environment = inputs.environment
    if environment is not None and environment.locality_id != inputs.locality_id:
        environment = None
    geographic = environment.model_dump(exclude_none=True) if environment is not None else {}
    geographic_refs = {key: f"geo:{key}" for key in geographic}
    evidence.update({ref: geographic[key] for key, ref in geographic_refs.items()})

    condition_id = direct_evaluation.REPORTED_CONDITION
    while condition_id in assignments:
        condition_id = f"_{condition_id}"
    condition = direct_evaluation.reported_condition(answers, condition_id)
    deterministic = {condition_id: condition}
    pending = {}
    variant_findings = {}
    unknown_variant = inputs.variant_status == "unknown"
    for key, assignment in assignments.items():
        if unknown_variant and all(requirements[member].models for member in assignment.members):
            variant_findings[key] = _unknown_variant_finding(assignment, document_refs)
            continue
        finding = None
        if assignment.alternative_group is None:
            item = requirements[key]
            if item.value == "unknown":
                finding = Finding(key, "uncertain", "not_confirmed",
                                  "The specification is not documented in the available information.", (), "python")
            else:
                finding = direct_evaluation.evaluate(key, requirements, answers, environment, document_refs)
        if finding is None:
            pending[key] = assignment
        else:
            deterministic[key] = finding

    limitations = ()
    if inputs.document_collection_incomplete_due_to_error or extraction.retrieval_diagnostics or any(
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
        context = _prepare_context(
            inputs, pending, requirements, document_refs, findings,
            {key: form_refs.get(key) for key in answers},
            geographic_refs if environment is not None else None, evidence,
        )
        try:
            raw = contextual_evaluation.evaluate(context)
        except (ValueError, RuntimeError, OSError) as error:
            findings += tuple(contextual_validation.unconfirmed_finding(item) for item in pending.values())
            code = error.code if isinstance(error, contextual_evaluation.ContextualFailure) else type(error).__name__
            cause = error.cause if isinstance(error, contextual_evaluation.ContextualFailure) else None
            diagnostics = (ContextualDiagnostic("response", None, code, cause),)
            technical_failure = notes_review_incomplete = True
        else:
            findings, diagnostics, originals, notes_review_incomplete = contextual_validation.validate_response(
                raw, pending, deterministic, requirements, evidence, extraction.incomplete_options, document_refs,
            )
            if unknown_variant:
                findings = tuple(
                    _limit_variant_option(finding, pending, requirements, document_refs) for finding in findings
                )
            technical_failure = any(finding.synthetic for finding in findings)
        if has_notes and notes_review_incomplete:
            limitations += ("The check for conflicts with the additional information was incomplete.",)

    findings += tuple(variant_findings.values())
    outcome = result.summarize(
        findings, assignments, requirements, limitations,
        technical_failure or inputs.document_collection_incomplete_due_to_error,
    )
    reporting_data = _prepare_reporting_data(inputs, requirements, assignments, evidence, answers, environment,
                             findings, outcome, limitations, condition_id)
    trace = _prepare_trace(inputs, requirements, assignments, evidence, findings, originals, document_refs)
    return AssessmentResult(reporting_data, diagnostics, originals, extraction.diagnostics,
                            extraction.retrieval_diagnostics, trace)


def _prepare_context(inputs, pending, requirements, document_refs, findings, visible_answers, environment, evidence):
    """Prepare the facts, findings and evidence for contextual evaluation."""
    return {
        "equipment": {
            "manufacturer": inputs.manufacturer, "model": inputs.model,
            "variant_status": inputs.variant_status,
        },
        "assignments": [asdict(item) for item in pending.values()],
        "requirements": {
            key: item.model_dump(mode="json", exclude={"evidence"}) | {"evidence": list(document_refs[key])}
            for key, item in requirements.items()
        },
        "incomplete_options": sorted(inputs.extraction.incomplete_options),
        "deterministic_findings": [asdict(item) for item in findings],
        "visible_answers": visible_answers,
        "environment": environment,
        "evidence": {key: value.model_dump(mode="json") if isinstance(value, Evidence) else value
                     for key, value in evidence.items()},
    }


def _unknown_variant_finding(assignment, document_refs):
    """Create a Not confirmed finding when the exact equipment version is unknown."""
    refs = tuple(ref for member in assignment.members for ref in document_refs[member])
    return Finding(assignment.requirement_id, "uncertain", "not_confirmed",
                   "The exact equipment version is not known.", refs, "python")


def _limit_variant_option(finding, pending, requirements, document_refs):
    """Prevent conclusive findings for requirements that depend on an unknown equipment version."""
    assignment = pending.get(finding.requirement_id)
    if assignment is None:
        return finding
    members = tuple(requirements[member] for member in assignment.members)
    if finding.status == "compatible":
        members = tuple(item for item in members if item.alternative_option == finding.compatible_option)
    if any(item.models for item in members) and finding.status != "not_confirmed":
        return _unknown_variant_finding(assignment, document_refs)
    return finding


def _index(extracted_requirements):
    """Keep original group IDs and use distinct IDs for individual requirements."""
    groups = defaultdict(list)
    requirements = {}
    evidence = {}
    document_refs = {}
    group_names = {item.alternative_group for item in extracted_requirements}
    assignments = {}
    for index, item in enumerate(extracted_requirements, 1):
        key = f"R{index}"
        while key in group_names:
            key = f"_{key}"
        requirements[key] = item
        refs = tuple(f"doc:{key}:{i}" for i in range(len(item.evidence)))
        document_refs[key] = refs
        evidence.update(zip(refs, item.evidence))
        if item.alternative_group is None:
            assignments[key] = Assignment(key, (key,))
        else:
            groups[item.alternative_group].append(key)
    assignments.update({key: Assignment(key, tuple(members), key) for key, members in groups.items()})
    return requirements, assignments, evidence, document_refs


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
    warnings = tuple(
        finding for finding in findings
        if finding.applicability == "applicable" and finding.status is None
        and finding.requirement_id in requirements
        and requirements[finding.requirement_id].obligation == "required"
    )
    used_refs = dict.fromkeys(ref for finding in (*report_findings, *warnings) for ref in finding.evidence)
    report_evidence = {ref: evidence[ref] for ref in used_refs}
    used_sources = {item.document_id for item in report_evidence.values() if isinstance(item, Evidence)}
    used_sources.update(quote.document_id for item in report_requirements.values() for quote in item.evidence)
    equipment = inputs.extraction.equipment
    used_sources.update(quote.document_id for field in (equipment.type, equipment.description)
                        for quote in field.evidence)
    sources = tuple(source for source in inputs.extraction.sources if source.document_id in used_sources)
    document_urls = tuple((key, url) for key, url in inputs.document_urls if key in used_sources)
    return ReportingData(
        outcome, report_findings, limitations, inputs.manufacturer, inputs.model, inputs.variant_status,
        inputs.locality_id, answers, environment, equipment, report_requirements, report_assignments,
        report_evidence, sources, document_urls, categories, mandatory_warnings=warnings,
    )


def _prepare_trace(inputs, requirements, assignments, evidence, findings, originals, document_refs):
    """Collect and preserve assessment data for internal traceability."""
    excluded = tuple(finding for finding in findings if finding.applicability == "not_applicable")
    traced_ids = {finding.requirement_id for finding in (*excluded, *originals)}
    traced_requirements = {key for key, requirement in requirements.items() if requirement.conflict_group is not None}
    traced_assignments = {
        key: item for key, item in assignments.items()
        if key in traced_ids or traced_requirements.intersection(item.members)
    }
    traced_requirements.update(key for item in traced_assignments.values() for key in item.members)
    refs = dict.fromkeys(ref for finding in (*excluded, *originals) for ref in finding.evidence)
    for key, references in document_refs.items():
        if key in traced_requirements:
            refs.update(dict.fromkeys(references))
    trace_evidence = {ref: evidence[ref] for ref in refs}
    source_ids = {item.document_id for item in trace_evidence.values() if isinstance(item, Evidence)}
    return AssessmentTrace(
        excluded, {key: item for key, item in requirements.items() if key in traced_requirements},
        traced_assignments, trace_evidence,
        tuple(source for source in inputs.extraction.sources if source.document_id in source_ids),
        tuple((key, url) for key, url in inputs.document_urls if key in source_ids),
    )
