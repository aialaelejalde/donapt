"""Manage document collection and reuse during an assessment."""

import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from backend.document_identity.identity import DocumentIdentity
from backend.document_search.provenance import DocumentCandidate, inspection_failures
from backend.integrations.firestore import StoreUnavailable
from backend.integrations.processing_interruption import check_cancelled
from backend.integrations.public_web import UnsafeAddress, prepare_https_url, validated_https_hostname
from backend.integrations.usage import AssessmentLimit
from backend.legal_review.interpreter import PdfReview, WebReview
from backend.settings import MATCHED_DOCUMENT_TARGET, MAX_REVIEWS_PER_QUERY


_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class LegalReviewResult:
    """Keep the legal decision and the PDF only when processing is authorized."""

    decision: str
    web_review: WebReview
    download_error: str | None = None
    pdf_review: PdfReview | None = None
    pdf: bytes | None = None
    document_url: str | None = None
    pdf_path: Path | None = None

    def read_pdf(self) -> bytes | None:
        return self.pdf_path.read_bytes() if self.pdf_path is not None else self.pdf


@dataclass(frozen=True)
class AuthorizedDocument:
    """Keep an authorized, identity-matched document and its evidence."""

    candidate: DocumentCandidate
    legal_review: LegalReviewResult
    identity: DocumentIdentity


@dataclass
class CandidateRecord:
    """Keep a candidate and all recorded outcomes for that document."""

    candidate: DocumentCandidate
    prepared_document_url: str
    legal_review: LegalReviewResult | None = None
    identities: dict[str, DocumentIdentity | None] = field(default_factory=dict)
    last_identity: DocumentIdentity | None = None
    identity_failures: dict[str, str] = field(default_factory=dict)
    pending_pdf_path: Path | None = None
    pending_pages: list[dict] | None = None
    pending_document_url: str | None = None


class DocumentCollection:
    """Keep a single assessment's ordered search cursor and review history."""

    def __init__(
        self,
        manufacturer: str,
        model: str,
        build_queries: Callable[[str, str], tuple[str, ...]],
        search: Callable[[str, str], list[DocumentCandidate]],
    ):
        self._manufacturer = manufacturer
        self._build_queries = build_queries
        self._search = search
        self._reviewed: dict[str, CandidateRecord] = {}
        self.change_model(model)

    def change_model(self, model: str) -> None:
        """Reset query budgets and queue prior eligible documents before new searches."""
        self._model = model
        self._matches: list[AuthorizedDocument] = []
        self._queries = iter(enumerate(self._build_queries(self._manufacturer, model), 1))
        self._failed_searches: dict[int, str] = {}
        self._retry_searches: deque[tuple[int, str]] = deque()
        self._round_records: dict[str, CandidateRecord] = {}
        self._retry_candidates: deque[CandidateRecord] = deque()
        self._candidates: deque[DocumentCandidate] = deque()
        self._submissions_by_query: dict[int, int] = {}
        self._query_number = 0
        self._successful_queries: set[int] = set()
        self._reevaluate = deque(
            record for record in self._reviewed.values()
            if record.legal_review is not None
            and record.legal_review.decision == "authorized"
            and record.last_identity is not None
            and record.last_identity.status in ("match", "not_confirmed")
        )

    @property
    def matches(self) -> tuple[AuthorizedDocument, ...]:
        """Return the matches collected for the current model."""
        return tuple(self._matches)

    @property
    def successful_queries(self) -> int:
        """Count queries that completed or returned usable candidates."""
        return len(self._successful_queries)

    @property
    def failed_queries(self) -> int:
        """Count queries with a failure that can still be retried."""
        return len(self._failed_searches)

    @property
    def identity_failures(self) -> tuple[tuple[DocumentCandidate, str], ...]:
        """Return technical identification failures for the current model."""
        return tuple(
            (record.candidate, record.identity_failures[self._model])
            for record in self._reviewed.values() if self._model in record.identity_failures
        )

    @property
    def target_reached(self) -> bool:
        """Report whether enough matching documents have been collected."""
        return len(self._matches) >= MATCHED_DOCUMENT_TARGET

    @property
    def has_legal_failures(self) -> bool:
        """Check whether a candidate in this round still has a technical legal error."""
        return any(record.legal_review is not None and record.legal_review.decision == "technical_unavailable"
                   for record in self._round_records.values())

    def retry_failed_operations(self) -> None:
        """Queue failed queries and candidate operations without resetting the search budget."""
        self._retry_searches.extend(self._failed_searches.items())
        self._failed_searches.clear()
        self._retry_candidates.extend(
            record for record in self._round_records.values()
            if self._model in record.identity_failures
            or (record.legal_review is not None and record.legal_review.decision == "technical_unavailable")
        )

    def next_candidate(self) -> CandidateRecord | None:
        """Return a retry, an earlier document to check again, or a new candidate."""
        if self._retry_candidates:
            return self._retry_candidates.popleft()
        if self._reevaluate:
            record = self._reevaluate.popleft()
            self._round_records[record.prepared_document_url] = record
            return record
        while True:
            check_cancelled()
            if not self._candidates or self._submissions_by_query.get(self._query_number, 0) >= MAX_REVIEWS_PER_QUERY:
                self._candidates.clear()
                query = self._retry_searches.popleft() if self._retry_searches else next(self._queries, None)
                if query is None:
                    return None
                try:
                    self._run_query(query)
                except (AssessmentLimit, StoreUnavailable):
                    self._retry_searches.appendleft(query)
                    raise
                continue
            candidate = self._candidates.popleft()
            try:
                key = prepare_https_url(candidate.document_url)
                validated_https_hostname(candidate.source_url)
            except UnsafeAddress:
                _LOGGER.info("Skipping candidate with an invalid document or source URL.")
                continue
            reviewed = self._reviewed.get(key)
            if reviewed is None:
                record = CandidateRecord(candidate, key)
                self._round_records[key] = record
                return record
            if reviewed.legal_review is not None and reviewed.legal_review.decision == "technical_unavailable":
                self._round_records.setdefault(key, reviewed)

    def record_legal_review(self, record: CandidateRecord, result: LegalReviewResult) -> None:
        """Count a new legal submission and retain its result regardless of outcome."""
        if record.legal_review is None:
            count = self._submissions_by_query.get(self._query_number, 0) + 1
            self._submissions_by_query[self._query_number] = count
            if count == MAX_REVIEWS_PER_QUERY:
                self._failed_searches.pop(self._query_number, None)
        record.legal_review = result
        self._reviewed[record.prepared_document_url] = record

    def record_identity(
        self, record: CandidateRecord, identity: DocumentIdentity | None, *, failure: str | None = None,
    ) -> AuthorizedDocument | None:
        """Store the latest outcome and count a match for the current model."""
        legal = record.legal_review
        if legal is None or legal.decision != "authorized":
            raise ValueError("Cannot record identity for an unauthorized document.")
        record.identities[self._model] = identity
        if failure is not None:
            record.identity_failures[self._model] = failure
        elif identity is not None:
            record.identity_failures.pop(self._model, None)
        record.last_identity = identity
        if identity is None or identity.status != "match":
            return None
        match = AuthorizedDocument(record.candidate, legal, identity)
        self._matches.append(match)
        return match

    def _run_query(self, query: tuple[int, str]) -> None:
        """Run a search query and keep candidates from successful source checks."""
        self._query_number, query_text = query
        started = monotonic()
        failures: set[str] = set()
        token = inspection_failures.set(failures)
        try:
            candidates = self._search(query_text, self._model)
        except (RuntimeError, ValueError, OSError) as error:
            failures.add(type(error).__name__)
        else:
            self._candidates.extend(candidates)
            if candidates or not failures:
                self._successful_queries.add(self._query_number)
        finally:
            inspection_failures.reset(token)
            _LOGGER.info("Document search query %d took %.3f s", self._query_number, monotonic() - started)
        if failures:
            self._failed_searches[self._query_number] = query_text
            _LOGGER.warning("Document search query %d failed: %s", self._query_number, ", ".join(sorted(failures)))
