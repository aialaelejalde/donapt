"""
Determines whether a technical document can be used by donapt
based on the validated legal interpretation and approved rules.
"""


def decide_web_review(
    operations: list[dict] | None, *, primary_unavailable: bool = False
) -> str:
    """Decide whether the PDF can be downloaded after the web review.
    Allow the download only if all six operations are ALLOWED.
    """
    if primary_unavailable:
        return "technical_unavailable"
    return _decide_review(operations, "internal_review_required")


def decide_pdf_review(
    web_decision: str,
    operations: list[dict] | None,
    *,
    pdf_text_available: bool,
    pdf_extraction_incomplete: bool = False,
) -> str:
    """Decide whether donapt can use the technical document.
    Authorize its use only if both legal reviews pass and
    the PDF text is available for analysis.
    """
    if web_decision != "internal_review_required":
        return web_decision
    if pdf_extraction_incomplete:
        return "verification_incomplete"
    if not pdf_text_available:
        return "technical_unavailable"
    return _decide_review(operations, "authorized")


def _decide_review(operations: list[dict] | None, allowed_outcome: str) -> str:
    """Determine the overall legal review outcome based on
    the combined statuses of the six operations.
    """
    if not operations:
        return "verification_incomplete"

    statuses = {operation["status"] for operation in operations}
    if "RESTRICTED" in statuses:
        return "restricted"
    if statuses == {"ALLOWED"}:
        return allowed_outcome
    return "verification_incomplete"
