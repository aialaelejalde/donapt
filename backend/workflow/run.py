"""Coordinates the backend components of the assessment workflow."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from backend.document_identity.identity import DocumentIdentity, identify_document
from backend.document_search.download import download_pdf
from backend.document_search.provenance import DocumentCandidate, url_deduplication_key
from backend.document_search.search import build_document_queries, search_documents
from backend.integrations.public_web import (
    UnsafeAddress,
    cache_web_requests,
    page_url,
    prepare_https_url,
    validated_https_hostname,
)
from backend.legal_review.interpreter import (
    PdfReview,
    WebReview,
    interpret_pdf_review,
    interpret_web_review,
)
from backend.settings import MATCHED_DOCUMENT_TARGET, MAX_REVIEWS_PER_QUERY

_LOGGER = logging.getLogger(__name__)
_web_review_cache: ContextVar[dict[str, WebReview] | None] = ContextVar(
    "web_review_cache", default=None
)


@dataclass(frozen=True)
class LegalReviewResult:

    decision: str
    web_review: WebReview
    download_error: str | None = None
    pdf_review: PdfReview | None = None
    pdf: bytes | None = None


@dataclass(frozen=True)
class AuthorizedDocument:
    """Keep an authorized, identity-matched document and its evidence."""

    candidate: DocumentCandidate
    legal_review: LegalReviewResult
    identity: DocumentIdentity


def run_legal_review(document_url: str, primary_url: str | None) -> LegalReviewResult:
    """Run the legal review for one technical document candidate."""
    document_url = prepare_https_url(document_url)
    if primary_url is not None:
        primary_url = prepare_https_url(primary_url)
    web_review = _get_web_review(primary_url, document_url)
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
    if download.url != document_url:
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


@contextmanager
def _cache_web_reviews():
    """Keep web reviews only for the current equipment assessment."""
    cache = {}
    token = _web_review_cache.set(cache)
    try:
        yield
    finally:
        cache.clear()
        _web_review_cache.reset(token)


@cache_web_requests()
@_cache_web_reviews()
def collect_authorized_documents(
    manufacturer: str, model: str, variant: str | None = None
) -> list[AuthorizedDocument]:
    """Collect up to three authorized documents with validated matching identities."""
    authorized_documents = []
    submitted_urls = set()
    queries = build_document_queries(manufacturer, model, variant)
    for query_number, query in enumerate(queries, start=1):
        try:
            candidates = search_documents(query, model)
        except (RuntimeError, ValueError) as error:
            _LOGGER.warning("Document search query %d failed: %s", query_number, error)
            continue

        submitted_count = 0
        for candidate in candidates:
            try:
                validated_https_hostname(candidate.document_url)
                validated_https_hostname(candidate.source_url)
            except (UnsafeAddress, ValueError):
                _LOGGER.info("Skipping candidate with an invalid document or source URL.")
                continue
            document_key = url_deduplication_key(candidate.document_url)
            if document_key in submitted_urls:
                continue

            try:
                review = run_legal_review(candidate.document_url, candidate.source_url)
            except UnsafeAddress:
                _LOGGER.info("Skipping candidate whose URL could not be prepared for HTTPS.")
                continue
            submitted_urls.add(document_key)
            submitted_count += 1
            if review.decision == "authorized":
                try:
                    if not review.pdf or not review.pdf_review or not review.pdf_review.pages:
                        raise ValueError("Authorized PDF or page records are missing.")
                    identity = identify_document(manufacturer, model, review.pdf_review.pages)
                except (ValueError, RuntimeError, OSError) as error:
                    _LOGGER.warning("Document identification failed for query %d candidate %d: %s",
                                    query_number, submitted_count, error)
                else:
                    if identity.status == "match":
                        authorized_documents.append(AuthorizedDocument(candidate, review, identity))
                        if len(authorized_documents) == MATCHED_DOCUMENT_TARGET:
                            return authorized_documents
            if submitted_count == MAX_REVIEWS_PER_QUERY:
                break

    return authorized_documents


def _get_web_review(primary_url: str | None, document_url: str) -> WebReview:
    """Perform a web legal review or reuse a cached one."""
    cache = _web_review_cache.get()
    if cache is None or primary_url is None:
        return interpret_web_review(primary_url, document_url)

    source_key = page_url(primary_url)
    if source_key not in cache:
        cache[source_key] = interpret_web_review(primary_url, document_url)
    return cache[source_key]
