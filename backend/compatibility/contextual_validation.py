"""
Validate contextual evaluations and contradictions, handle missing
or invalid results and update the affected deterministic evaluations.
"""


from collections import defaultdict
from dataclasses import replace

from pydantic import ValidationError

from backend.compatibility.schema import ContextualDiagnostic, DeterministicRevision, Evaluation, Finding

NOTE_REFS = frozenset({"form:equipment_notes", "form:facility_notes"})


def unconfirmed_finding(assignment):
    return Finding(
        assignment.requirement_id, "uncertain", "not_confirmed",
        "This requirement could not be confirmed.", (), "gpt", synthetic=True,
    )


def validate_response(raw, pending, deterministic, requirements, evidence, incomplete):
    """Review each section independently so a bad section cannot erase a valid one."""
    diagnostics = []
    response = raw if isinstance(raw, dict) else {}
    if response.keys() - {"evaluations", "deterministic_revisions"}:
        diagnostics.append(ContextualDiagnostic("response", None, "Unexpected response fields"))

    findings = _validate_evaluations(
        response.get("evaluations"), pending, requirements, evidence, incomplete, diagnostics,
    )
    corrected, originals, unidentified = _validate_revisions(
        response.get("deterministic_revisions"), deterministic, requirements, evidence, diagnostics,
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
    known = _known_conditions(evidence)
    accepted = defaultdict(list)
    rejected = set()
    for row in rows:
        key = _reference_id(row)
        try:
            item = Evaluation.model_validate(row)
            if key not in pending:
                raise ValueError("ID is not assigned for contextual evaluation")
            _check_evaluation(item, pending[key], requirements, documentary, conflict_groups, evidence, known, incomplete)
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


def _check_evaluation(item, assignment, requirements, documentary, conflict_groups, evidence, known, incomplete):
    members = [requirements[key] for key in assignment.members]
    conflict_members = {
        key for member in members if member.conflict_group is not None
        for key in conflict_groups[member.conflict_group]
    }
    assignment_documents = set().union(*(documentary[key] for key in assignment.members))
    refs = set(item.evidence)
    if not refs <= evidence.keys():
        raise ValueError("Unknown evidence reference")
    if assignment_documents and not refs & assignment_documents:
        raise ValueError("Missing documentary evidence for the assignment")
    _check_state(item)
    if conflict_members and item.applicability != "not_applicable" and item.status != "compatible":
        if any(not refs & documentary[key] for key in conflict_members):
            raise ValueError("A documentary conflict requires evidence for each member")
        if item.status != "not_confirmed":
            raise ValueError("An applicable or uncertain documentary conflict requires Not confirmed")
    if item.applicability == "applicable" and item.status is None:
        warning = (assignment.alternative_group is None and not conflict_members
                   and members[0].obligation == "required" and bool(assignment_documents))
        if not warning and not all(member.obligation == "informative" for member in members):
            raise ValueError("Null status requires descriptive specifications or an individual mandatory warning")
    if item.status == "incompatible":
        if not any(member.obligation == "required" for member in members):
            raise ValueError("Incompatible requires a mandatory requirement")
        if not refs & known:
            raise ValueError("Incompatible lacks evidence of a known facility or equipment condition")

    if assignment.alternative_group is None:
        if item.compatible_option is not None:
            raise ValueError("An individual evaluation cannot select an option")
        if conflict_members and item.status == "compatible":
            raise ValueError("An applicable documentary conflict requires Not confirmed")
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
        if any(not refs & documentary[key] for key in selected if requirements[key].obligation == "required"):
            raise ValueError("Missing documentary evidence for a mandatory requirement of the selected option")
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


def _check_state(item):
    if item.applicability == "not_applicable" and (item.status is not None or not item.evidence):
        raise ValueError("Non-applicable evaluation needs evidence and no status")
    if item.applicability == "uncertain" and item.status != "not_confirmed":
        raise ValueError("Uncertain applicability requires Not confirmed")
    if item.status in {"compatible", "incompatible", "potential_risk"} and not item.evidence:
        raise ValueError("Conclusive evaluation lacks evidence")


def _known_conditions(evidence):
    return {
        key for key, value in evidence.items()
        if key == "geo:altitude_m" or (
            key.startswith("form:") and key not in {"form:country", "form:locality"}
            and value not in (None, "", "unknown", "used_unknown_functionality")
        )
    }


def _validate_revisions(rows, deterministic, requirements, evidence, diagnostics):
    notes = NOTE_REFS & evidence.keys()
    section = "deterministic_revisions"
    if not isinstance(rows, list):
        diagnostics.append(ContextualDiagnostic(section, None, "Expected a deterministic revisions list"))
        return tuple(deterministic.values()), (), bool(notes)
    if not notes:
        if rows:
            diagnostics.append(ContextualDiagnostic(section, None, "Deterministic revisions require notes"))
        return tuple(deterministic.values()), (), False

    accepted = defaultdict(list)
    affected = set()
    unidentified = False
    known = _known_conditions(evidence)
    for row in rows:
        key = _reference_id(row)
        try:
            item = DeterministicRevision.model_validate(row)
            if key not in deterministic:
                raise ValueError("ID is not a deterministic finding")
            requirement = requirements.get(key)
            if requirement is None and item.applicability != "applicable":
                raise ValueError("Reported equipment condition must remain applicable")
            if requirement is not None and requirement.value == "unknown":
                diagnostics.append(ContextualDiagnostic(section, key, "Undocumented requirements cannot be revised"))
                continue
            original = deterministic[key]
            refs = set(item.evidence)
            if not refs <= evidence.keys():
                raise ValueError("Unknown evidence reference")
            if not refs & notes:
                raise ValueError("Missing evidence from additional information")
            documentary = {f"doc:{key}:{i}" for i in range(len(requirement.evidence))} if requirement else set()
            if documentary and not refs & documentary:
                raise ValueError("Missing documentary evidence for the assignment")
            _check_state(item)
            mandatory = requirement is not None and requirement.obligation == "required"
            if item.status == "incompatible" and (not mandatory or not refs & known):
                raise ValueError("Incompatible requires a mandatory requirement and a known condition")
            if item.applicability == "applicable" and item.status is None and not (mandatory and documentary):
                raise ValueError("Null status requires an individual mandatory warning")
            if (item.applicability, item.status) == (original.applicability, original.status):
                diagnostics.append(ContextualDiagnostic(section, key, "The revision does not change the evaluation"))
                continue
        except (ValidationError, ValueError) as error:
            diagnostics.append(ContextualDiagnostic(section, key, _rejection_reason(error)))
            if key in deterministic:
                affected.add(key)
            else:
                unidentified = True
            continue
        accepted[key].append(item)

    findings = []
    originals = []
    for key, original in deterministic.items():
        revisions = accepted[key]
        if not revisions and key not in affected:
            findings.append(original)
            continue
        originals.append(original)
        signatures = {(item.applicability, item.status, item.reason) for item in revisions}
        if len(signatures) > 1:
            diagnostics.append(ContextualDiagnostic(section, key, "Conflicting deterministic revisions"))
        if key in affected or len(signatures) != 1:
            findings.append(replace(
                original, status="not_confirmed",
                reason="A possible conflict with the additional information could not be checked for this finding.",
                evaluated_by="gpt",
            ))
            continue
        item = revisions[0]
        findings.append(replace(
            original, applicability=item.applicability, status=item.status, reason=item.reason,
            evidence=tuple(dict.fromkeys(ref for revision in revisions for ref in revision.evidence)),
            evaluated_by="gpt",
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
