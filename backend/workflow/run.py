"""Coordinates the backend components of the assessment workflow."""

from dataclasses import dataclass

from backend.document_search.download import download_pdf
from backend.integrations.public_web import page_url
from backend.legal_review.interpreter import (
    PdfReview,
    WebReview,
    interpret_pdf_review,
    interpret_web_review,
)


@dataclass(frozen=True)
class LegalReviewResult:

    decision: str
    web_review: WebReview
    download_error: str | None = None
    pdf_review: PdfReview | None = None
    pdf: bytes | None = None


def run_legal_review(document_url: str, primary_url: str | None) -> LegalReviewResult:
    """Run the legal review for one technical document candidate."""
    web_review = interpret_web_review(primary_url, document_url)
    if web_review.decision != "internal_review_required":
        return LegalReviewResult(web_review.decision, web_review)

    download = download_pdf(document_url)
    if download.error is not None or not download.pdf:
        decision = (
            "verification_incomplete"
            if download.error == "redirect_not_followed"
            else "technical_unavailable"
        )
        return LegalReviewResult(
            decision, web_review, download_error=download.error or "expected_pdf"
        )
    if download.url != page_url(document_url):
        return LegalReviewResult(
            "verification_incomplete", web_review, download_error="document_url_mismatch"
        )

    pdf_review = interpret_pdf_review(web_review, download.url, download.pdf)
    return LegalReviewResult(
        pdf_review.decision,
        web_review,
        pdf_review=pdf_review,
        pdf=download.pdf if pdf_review.decision == "authorized" else None,
    )
