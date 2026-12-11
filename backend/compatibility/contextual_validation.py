"""
Validate contextual evaluations and contradictions, handle missing
or invalid results and update the affected deterministic evaluations.
"""


from collections import defaultdict
from dataclasses import replace

from pydantic import ValidationError

from backend.compatibility.schema import ContextualDiagnostic, Contradiction, Evaluation, Finding


def unconfirmed_finding(assignment):
    return Finding(
        assignment.requirement_id, "uncertain", "not_confirmed",
        "This requirement could not be confirmed.", (), "gpt", synthetic=True,
    )


def validate_response(raw, pending, deterministic, requirements, evidence, incomplete):
    """Review each section independently so a bad section cannot erase a valid one."""
    diagnostics = []
    response = raw if isinstance(raw, dict) else {}
    if response.keys() - {"evaluations", "contradictions"}:
        diagnostics.append(ContextualDiagnostic("response", None, "Unexpected response fields"))

    findings = _validate_evaluations(
        response.get("evaluations"), pending, requirements, evidence, incomplete, diagnostics,
    )
    corrected, originals, unidentified = _validate_contradictions(
        response.get("contradictions"), deterministic, evidence, diagnostics,
    )
    return (*findings, *corrected), tuple(diagnostics), originals, unidentified


def _validate_evaluations(rows, pending, requirements, evidence, incomplete, diagnostics):
    if not isinstance(rows, list):
        diagnostics.append(ContextualDiagnostic("evaluations", None, "Expected an evaluations list"))
        return tuple(unconfirmed_finding(assignment) for assignment in pending.values())

    documentary = {
        key: {f"doc:{key}:{index}" for index in range(len(item.evidence))}
        for key, item in requirements.items()
    }
    conflict_groups = defaultdict(list)
    for key, item in requirements.items():
        if item.conflict_group is not None:
            conflict_groups[item.conflict_group].append(key)
    shared = {key for key in evidence if key.startswith(("form:", "geo:"))}
    accepted = defaultdict(list)
    rejected = set()
    for row in rows:
        key = _reference_id(row)
        try:
            item = Evaluation.model_validate(row)
            if key not in pending:
                raise ValueError("ID is not assigned for contextual evaluation")
            _check_evaluation(item, pending[key], requirements, documentary, conflict_groups, shared, incomplete)
        except (ValidationError, ValueError) as error:
            diagnostics.append(ContextualDiagnostic("evaluations", key, _rejection_reason(error)))
            rejected.add(key)
            continue
        accepted[key].append(item)

    findings = []
    for key, assignment in pending.items():
        rows = accepted[key]
        signatures = {(item.applicability, item.status, item.reason, item.compatible_option) for item in rows}
        if len(signatures) != 1:
            if rows or key not in rejected:
                reason = "Conflicting evaluations" if rows else "Missing evaluation"
                diagnostics.append(ContextualDiagnostic("evaluations", key, reason))
            findings.append(unconfirmed_finding(assignment))
            continue
        item = rows[0]
        references = tuple(dict.fromkeys(ref for row in rows for ref in row.evidence))
        findings.append(Finding(key, item.applicability, item.status, item.reason,
                                references, "gpt", item.compatible_option))
    return tuple(findings)


def _check_evaluation(item, assignment, requirements, documentary, conflict_groups, shared, incomplete):
    members = [requirements[key] for key in assignment.members]
    conflict_members = {
        key for member in members if member.conflict_group is not None
        for key in conflict_groups[member.conflict_group]
    }
    allowed_documents = set().union(*(documentary[key] for key in (*assignment.members, *conflict_members)))
    refs = set(item.evidence)
    if not refs <= allowed_documents | shared:
        raise ValueError("Evidence reference is unknown or outside the assignment")
    if allowed_documents and not refs & allowed_documents:
        raise ValueError("Missing documentary evidence for the assignment")
    if item.applicability == "not_applicable" and (item.status is not None or not refs):
        raise ValueError("Non-applicable evaluation needs evidence and no status")
    if item.applicability == "uncertain" and item.status != "not_confirmed":
        raise ValueError("Uncertain applicability requires Not confirmed")
    if item.applicability == "applicable" and item.status is None and not all(
        member.obligation == "informative" for member in members
    ):
        raise ValueError("Null status requires descriptive specifications")
    if item.status in {"compatible", "incompatible", "potential_risk"} and not refs:
        raise ValueError("Conclusive evaluation lacks evidence")
    if item.status == "incompatible":
        if not any(member.obligation == "required" for member in members):
            raise ValueError("Incompatible requires a mandatory requirement")
        if not refs & shared:
            raise ValueError("Incompatible lacks facility or equipment evidence")

    if assignment.alternative_group is None:
        if item.compatible_option is not None:
            raise ValueError("An individual evaluation cannot select an option")
        if conflict_members and (
            item.status != "not_confirmed" or any(not refs & documentary[key] for key in conflict_members)
        ):
            raise ValueError("A documentary conflict requires Not confirmed and evidence for each member")
        return

    group = assignment.alternative_group
    if item.status == "compatible":
        option = item.compatible_option
        selected = [key for key in assignment.members if requirements[key].alternative_option == option]
        if option is None or not selected or (group, option) in incomplete:
            raise ValueError("Compatible group requires a complete option from that group")
        if any(key in conflict_members for key in selected):
            raise ValueError("Selected option contains a documentary conflict")
        if not any(refs & documentary[key] for key in selected):
            raise ValueError("Missing evidence for the selected option")
    elif item.compatible_option is not None:
        raise ValueError("Only a compatible group can select an option")
    if item.status == "incompatible":
        options_with_evidence = {
            requirements[key].alternative_option for key in assignment.members
            if requirements[key].obligation == "required" and refs & documentary[key]
        }
        if (options_with_evidence != {member.alternative_option for member in members}
                or any(group == incomplete_group for incomplete_group, _ in incomplete)
                or conflict_members):
            raise ValueError("Not all alternatives have evidence of a mandatory requirement that can be assessed")


def _validate_contradictions(rows, deterministic, evidence, diagnostics):
    if not isinstance(rows, list):
        diagnostics.append(ContextualDiagnostic("contradictions", None, "Expected a contradictions list"))
        return tuple(deterministic.values()), (), True

    accepted = defaultdict(list)
    affected = set()
    unidentified = False
    for row in rows:
        key = _reference_id(row)
        try:
            item = Contradiction.model_validate(row)
            if key not in deterministic:
                raise ValueError("ID is not a deterministic finding")
            original = deterministic[key]
            refs = set(item.evidence)
            notes = refs & {"form:equipment_notes", "form:facility_notes"}
            fields = refs & set(original.evidence)
            if not refs <= evidence.keys():
                raise ValueError("Unknown evidence reference")
            if (not notes or not any(ref.startswith("form:") for ref in fields)
                    or not refs <= set(original.evidence) | notes):
                raise ValueError("Expected the affected form answer and the conflicting notes")
        except (ValidationError, ValueError) as error:
            diagnostics.append(ContextualDiagnostic("contradictions", key, _rejection_reason(error)))
            if key in deterministic:
                affected.add(key)
            else:
                unidentified = True
            continue
        accepted[key].append(item)

    findings = []
    originals = []
    for key, original in deterministic.items():
        conflicts = accepted[key]
        if not conflicts and key not in affected:
            findings.append(original)
            continue
        originals.append(original)
        reasons = [item.reason for item in conflicts]
        if key in affected:
            reasons.append("A possible conflict with the additional information could not be checked for this finding.")
        refs = (*original.evidence, *(ref for item in conflicts for ref in item.evidence))
        findings.append(replace(
            original, status="not_confirmed", reason=" ".join(dict.fromkeys(reasons)),
            evidence=tuple(dict.fromkeys(refs)), evaluated_by="gpt",
        ))
    return tuple(findings), tuple(originals), unidentified


def _reference_id(row):
    value = row.get("requirement_id") if isinstance(row, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def _rejection_reason(error):
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(map(str, issue['loc'])) or 'row'}: {issue['type']}"
            for issue in error.errors(include_input=False, include_context=False, include_url=False)
        )
    return str(error)
