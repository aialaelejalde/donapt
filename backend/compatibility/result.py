"""
Combines individual compatibility findings and determines
the overall assessment outcome.
"""


def summarize(findings, assignments, requirements, limitations, technical_failure):
    """Determine the overall compatibility outcome based on individual findings and assessment limitations."""
    usable = any(
        not finding.synthetic
        and finding.status is not None
        and finding.applicability != "not_applicable"
        and any(requirements[key].value != "unknown" and requirements[key].evidence
                and requirements[key].obligation != "informative"
                for key in assignments[finding.requirement_id].members)
        for finding in findings if finding.requirement_id in assignments
    )
    if not usable:
        return "Something went wrong" if technical_failure else "Unable to assess"
    if any(item.status == "incompatible" and item.applicability == "applicable" for item in findings):
        return "Incompatibilities identified"
    if limitations or any(item.status in {"potential_risk", "not_confirmed"} for item in findings):
        return "Further assessment required"
    return "No incompatibilities identified"
