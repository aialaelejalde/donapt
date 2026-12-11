"""
Run deterministic and contextual compatibility evaluations,
validate their results and determine the overall compatibility outcome.
"""


from collections import defaultdict
from dataclasses import asdict

from backend.compatibility import contextual_evaluation, contextual_validation, direct_evaluation, result
from backend.compatibility.schema import AssessmentInput, AssessmentResult, Assignment, Finding
from backend.technical_extraction.schema import Evidence


def assess(inputs: AssessmentInput) -> AssessmentResult:
    """Evaluate equipment compatibility with the receiving healthcare facility."""
    extraction = inputs.extraction
    requirements, assignments, evidence = _index(extraction)
    blocked, leads = _documentary_conflicts(extraction, requirements)
    answers = inputs.answers.visible()
    evidence.update({f"form:{key}": val for key, val in answers.items()
                     if val is not None and (not isinstance(val, str) or val.strip())})
    has_notes = any(key in evidence for key in ("form:equipment_notes", "form:facility_notes"))
    environment = inputs.environment
    if environment is not None and environment.locality_id != inputs.locality_id:
        environment = None
    if environment is not None:
        evidence.update({f"geo:{key}": value for key, value in environment.model_dump().items()
                         if value is not None})
    condition = direct_evaluation.reported_condition(answers)
    deterministic = {condition.requirement_id: condition}
    pending = {}
    for key, assignment in assignments.items():
        finding = None
        if assignment.alternative_group is None:
            item = requirements[key]
            if item.value == "unknown":
                finding = Finding(key, "uncertain", "not_confirmed",
                                  "The specification is not documented in the available information.",
                                  tuple(f"doc:{key}:{i}" for i in range(len(item.evidence))), "python")
            elif inputs.variant_status != "unknown" or not item.models:
                finding = direct_evaluation.evaluate(key, requirements, answers, environment, blocked)
        if finding is None:
            pending[key] = assignment
        else:
            deterministic[key] = finding

    limitations = ()
    if extraction.retrieval_diagnostics or extraction.diagnostics:
        limitations += ("Some technical documentation could not be fully verified.",)
    if inputs.variant_status == "unknown":
        limitations += ("The exact equipment version is not known. Check the equipment label.",)
    if environment is not None and environment.limitations:
        limitations += environment.limitations

    findings = tuple(deterministic.values())
    diagnostics = ()
    technical_failure = False
    has_documented_input = any(item.value != "unknown" and item.evidence for item in requirements.values())
    if has_documented_input and (pending or has_notes):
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
            "reported_unconfirmed_conflicts": leads,
            "deterministic_findings": [asdict(item) for item in findings],
            "visible_answers": answers,
            "environment": environment.model_dump(mode="json") if environment else None,
            "evidence": {key: value.model_dump(mode="json") if isinstance(value, Evidence) else value
                         for key, value in evidence.items()},
        }
        try:
            raw = contextual_evaluation.evaluate(context)
            findings, diagnostics = contextual_validation.validate_response(
                raw, pending, deterministic, requirements, evidence, extraction.incomplete_options, blocked,
            )
        except (ValueError, RuntimeError, OSError) as error:
            findings += tuple(contextual_validation.unconfirmed_finding(item, requirements) for item in pending.values())
            code = error.code if isinstance(error, contextual_evaluation.ContextualFailure) else type(error).__name__
            diagnostics = (f"contextual_failure:{code}",)
            technical_failure = True

        if any(finding.synthetic for finding in findings):
            technical_failure = True
        if technical_failure:
            limitations += ("Some technical requirements could not be evaluated.",)
        if has_notes and (technical_failure or "invalid_contradiction" in diagnostics):
            limitations += ("The check for conflicts with the additional information was incomplete.",)

    outcome, limitations = result.summarize(findings, assignments, requirements, limitations, technical_failure)
    used = {evidence[ref].document_id for finding in findings
            if finding.applicability != "not_applicable" and not finding.synthetic
            for ref in finding.evidence if isinstance(evidence[ref], Evidence)}
    sources = tuple(source.document_id for source in extraction.sources if source.document_id in used)
    categories = {
        key: tuple(dict.fromkeys(requirements[member].category for member in assignment.members))
        for key, assignment in assignments.items()
    }
    categories[direct_evaluation.REPORTED_CONDITION] = ("equipment_condition_and_service_life",)
    return AssessmentResult(outcome, findings, limitations, diagnostics, inputs, requirements,
                            assignments, evidence, sources, categories)


def _index(extraction):
    """Assign unique requirement IDs, group alternatives and index supporting evidence."""
    groups = defaultdict(list)
    requirements = {}
    evidence = {}
    group_names = {item.alternative_group for item in extraction.requirements}
    reserved = group_names | {direct_evaluation.REPORTED_CONDITION}
    assignments = {}
    for index, item in enumerate(extraction.requirements, 1):
        key = f"R{index}"
        while key in reserved:
            key = f"_{key}"
        requirements[key] = item
        evidence.update({f"doc:{key}:{i}": quote for i, quote in enumerate(item.evidence)})
        if item.alternative_group is None:
            assignments[key] = Assignment(key, (key,))
        else:
            groups[item.alternative_group].append(key)
    assignments.update({key: Assignment(key, tuple(members), key) for key, members in groups.items()})
    return requirements, assignments, evidence


def _documentary_conflicts(extraction, requirements):
    """Identify validated requirements affected by unresolved contradictions in the technical documentation."""
    blocked = {key for key, item in requirements.items() if item.conflict_group is not None}
    leads = []
    for diagnostic in extraction.diagnostics:
        if diagnostic.location != "conflict_group":
            continue
        record = diagnostic.record
        lead_members = set()
        for raw in record["members"]:
            if not isinstance(raw, dict) or not isinstance(raw.get("evidence"), list):
                continue
            for key, item in requirements.items():
                if raw.get("parameter") == item.parameter and any(
                    quote.model_dump() in raw["evidence"] for quote in item.evidence
                ):
                    lead_members.add(key)
        if lead_members:
            blocked.update(lead_members)
            leads.append({"group": record["group"], "validated_members": sorted(lead_members)})
    return blocked, leads
