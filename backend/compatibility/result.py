"""
Combines individual compatibility findings and determines
the overall assessment outcome.
"""


from backend.technical_extraction.catalogue import CATEGORIES


def summarize(findings, assignments, requirements, limitations, technical_failure):
    """Determine the overall compatibility outcome based on individual findings and assessment limitations."""
    usable = False
    checked = set()
    for finding in findings:
        assignment = assignments.get(finding.requirement_id)
        if assignment is None or finding.synthetic:
            continue
        members = [requirements[key] for key in assignment.members]
        documented = [member for member in members if member.value != "unknown" and member.evidence]
        if finding.status is not None:
            usable |= bool(documented) and finding.applicability != "not_applicable"
        if finding.status is not None or finding.applicability == "not_applicable":
            checked.update(member.category for member in documented)

    if not usable:
        return ("Something went wrong" if technical_failure else "Unable to assess"), limitations
    if set(CATEGORIES) - checked:
        limitations += ("Some technical categories could not be confirmed from the available information.",)
    if any(item.status == "incompatible" and item.applicability == "applicable" for item in findings):
        return "Incompatibilities identified", limitations
    if limitations or any(item.status in {"potential_risk", "not_confirmed"} for item in findings):
        return "Further assessment required", limitations
    return "No incompatibilities identified", limitations
