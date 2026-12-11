"""
Validate contextual evaluations and contradictions, handle missing
or invalid results and update the affected deterministic evaluations.
"""


from collections import defaultdict
from dataclasses import replace

from pydantic import ValidationError

from backend.compatibility.schema import Contradiction, Evaluation, Finding


def unconfirmed_finding(assignment, requirements):
    """Create a Not confirmed finding for a missing or invalid evaluation."""
    return Finding(
        assignment.requirement_id, "uncertain", "not_confirmed",
        "This requirement could not be confirmed.",
        tuple(f"doc:{key}:{i}" for key in assignment.members
              for i in range(len(requirements[key].evidence))),
        "gpt", synthetic=True,
    )


def validate_response(raw, pending, deterministic, requirements, evidence, incomplete, blocked):
    """Validate contextual results and consolidate them with deterministic findings."""
    if not isinstance(raw, dict) or raw.keys() != {"evaluations", "contradictions"} or not all(
        isinstance(raw[key], list) for key in raw
    ):
        raise ValueError("Invalid compatibility response envelope.")

    accepted = defaultdict(list)
    diagnostics = []
    shared = {key for key in evidence if not key.startswith("doc:")}
    for row in raw["evaluations"]:
        try:
            item = Evaluation.model_validate(row)
            assignment = pending[item.requirement_id]
            members = [requirements[key] for key in assignment.members]
            allowed = shared | set(_documentary_references(assignment, requirements))
            if not set(item.evidence) <= allowed:
                raise ValueError("Invalid evaluation evidence")
            if item.applicability == "not_applicable" and item.status is not None:
                raise ValueError("Non-applicable evaluation has a status")
            if item.applicability == "uncertain" and item.status != "not_confirmed":
                raise ValueError("Uncertain applicability requires Not confirmed")
            if item.applicability == "applicable" and item.status is None and not all(
                member.obligation == "informative" for member in members
            ):
                raise ValueError("Null status requires descriptive specifications")
            if item.status in {"compatible", "incompatible", "potential_risk"} and not item.evidence:
                raise ValueError("Conclusive evaluation lacks evidence")
            if item.status == "incompatible" and not any(member.obligation == "required" for member in members):
                raise ValueError("Incompatible requires a mandatory requirement")
            if item.compatible_option is not None or (
                assignment.alternative_group is not None and item.status == "compatible"
            ):
                if (assignment.alternative_group is None or item.status != "compatible"
                    or item.compatible_option is None
                    or not any(member.alternative_option == item.compatible_option for member in members)
                    or (assignment.alternative_group, item.compatible_option) in incomplete
                    or any(key in blocked for key in assignment.members
                           if requirements[key].alternative_option == item.compatible_option)):
                    raise ValueError("Invalid compatible alternative option")
            if assignment.alternative_group is None and assignment.members[0] in blocked:
                if item.status != "not_confirmed":
                    raise ValueError("Unresolved documentary discrepancy")
            if item.status == "incompatible" and assignment.alternative_group is not None:
                options = {member.alternative_option for member in members if member.obligation == "required"}
                all_options = {member.alternative_option for member in members}
                if options != all_options or any(
                    group == assignment.alternative_group for group, _ in incomplete
                ) or any(key in blocked for key in assignment.members):
                    raise ValueError("Not all alternatives can be ruled out")
        except (ValidationError, ValueError, KeyError):
            diagnostics.append("invalid_contextual_evaluation")
            continue
        accepted[item.requirement_id].append(item)

    findings = []
    for key, assignment in pending.items():
        rows = accepted[key]
        signatures = {(item.applicability, item.status, item.reason, item.compatible_option) for item in rows}
        if len(signatures) != 1:
            diagnostics.append("conflicting_evaluations" if rows else "missing_evaluation")
            findings.append(unconfirmed_finding(assignment, requirements))
            continue
        item = rows[0]
        references = tuple(dict.fromkeys(ref for row in rows for ref in row.evidence))
        if item.applicability != "not_applicable":
            references = tuple(dict.fromkeys((*references, *_documentary_references(assignment, requirements))))
        findings.append(Finding(key, item.applicability, item.status, item.reason,
                                references, "gpt", item.compatible_option))

    contradictions = defaultdict(list)
    for row in raw["contradictions"]:
        try:
            item = Contradiction.model_validate(row)
            original = deterministic[item.requirement_id]
            refs = set(item.evidence)
            notes = refs & {"form:equipment_notes", "form:facility_notes"}
            fields = refs & set(original.evidence)
            if (not refs <= evidence.keys()
                or not any(evidence[ref].strip() for ref in notes)
                or not any(ref.startswith("form:") for ref in fields)
                or not refs <= set(original.evidence) | notes):
                raise ValueError("Contradiction must reference the affected answer and supplied notes")
        except (ValidationError, ValueError, KeyError):
            diagnostics.append("invalid_contradiction")
            continue
        contradictions[item.requirement_id].append(item)

    for key, original in deterministic.items():
        conflicts = contradictions[key]
        if conflicts:
            original = replace(
                original, status="not_confirmed",
                reason=" ".join(dict.fromkeys(item.reason for item in conflicts)),
                evidence=tuple(dict.fromkeys((*original.evidence, *(ref for item in conflicts for ref in item.evidence)))),
            )
        findings.append(original)
    return tuple(findings), tuple(diagnostics)


def _documentary_references(assignment, requirements):
    """Return evidence references for the assigned requirements and related documentary contradictions."""
    members = set(assignment.members)
    groups = {requirements[key].conflict_group for key in members} - {None}
    return tuple(
        f"doc:{key}:{i}" for key, requirement in requirements.items()
        if key in members or requirement.conflict_group in groups
        for i in range(len(requirement.evidence))
    )
