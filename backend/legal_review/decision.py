"""
Determines whether a technical document can be used by donapt
based on the validated legal interpretation and approved rules.
"""


def decide_web_review(
    operations: list[dict] | None, *, primary_unavailable: bool = False
) -> str:
    """Require an internal review when all six operations are allowed."""
    if primary_unavailable:
        return "technical_unavailable"
    return _decide_review(operations, "internal_review_required")


def decide_pdf_review(
    web_decision: str,
    operations: list[dict] | None,
) -> str:
    """Keep the web decision unless it requires an internal review."""
    if web_decision != "internal_review_required":
        return web_decision
    return _decide_review(operations, "authorized")


def _decide_review(operations: list[dict] | None, allowed_outcome: str) -> str:
    """Determine the legal review outcome from the validated operations."""
    if not operations:
        return "verification_incomplete"

    statuses = {operation["status"] for operation in operations}
    if "RESTRICTED" in statuses:
        return "restricted"
    if statuses == {"ALLOWED"}:
        return allowed_outcome
    return "verification_incomplete"
