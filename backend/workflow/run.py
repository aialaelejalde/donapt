"""Coordinates the backend components of the assessment workflow."""

import logging
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import uuid4

from backend.compatibility.assessment import assess
from backend.compatibility.schema import AssessmentInput, AssessmentResult, EnvironmentalData, Outcome
from backend.document_identity.identity import DocumentVariant, identify_document, model_comparison_key
from backend.document_search.collection import (
    AuthorizedDocument,
    CandidateRecord,
    DocumentCollection,
    LegalReviewResult,
)
from backend.document_search.download import download_pdf
from backend.document_search.provenance import DocumentCandidate
from backend.document_search.search import build_document_queries, retain_search_results, search_documents
from backend.environmental_data.climate import load_environment
from backend.integrations.processing_interruption import check_cancelled
from backend.integrations.public_web import (
    PageResponse,
    UnsafeAddress,
    cache_web_requests,
    page_url,
    prepare_https_url,
)
from backend.integrations.temporary_process import SafeWorkerError
from backend.legal_review.interpreter import (
    WebReview,
    interpret_pdf_review,
    interpret_web_review,
    retain_web_generations,
)
from backend.reporting.generator import generate_report
from backend.reporting.report import AssessmentReport
from backend.technical_extraction.extraction import extract_technical_requirements, retain_prepared_extraction
from backend.technical_extraction.validation import UnusableExtractionError, ValidatedExtraction, ValidationDiagnostic
from backend.workflow.inputs import InitialAssessmentInput

_web_review_cache: ContextVar[dict[tuple[str, str], WebReview] | None] = ContextVar(
    "web_review_cache", default=None
)
_web_generation_cache = ContextVar("web_generation_cache", default=None)
_candidate_checkpoint: ContextVar[tuple[CandidateRecord, Path] | None] = ContextVar(
    "candidate_checkpoint", default=None,
)
_LOGGER = logging.getLogger(__name__)
ProcessingStage = Literal["collection", "extraction", "environment", "compatibility", "reporting"]
_REPEATED_MODEL_MESSAGE = "Please enter a more specific model or version, or select “I don't know”."


class AssessmentWorkflow:
    """Keep one assessment's model and resumable document collection."""

    def __init__(
        self, manufacturer: str | InitialAssessmentInput, model: str | None = None, *,
        workspace: Path | None = None, on_stage: Callable[[ProcessingStage], None] | None = None,
    ):
        self.initial_input = manufacturer if isinstance(manufacturer, InitialAssessmentInput) else None
        if isinstance(manufacturer, InitialAssessmentInput):
            if model is not None:
                raise TypeError("The initial assessment input already contains the model.")
            manufacturer, model = manufacturer.manufacturer, manufacturer.model
        elif model is None:
            raise TypeError("The documentary workflow requires a model.")
        self.manufacturer = manufacturer
        self.model = model
        self._workspace = workspace
        self._on_stage = on_stage
        self.variant_status: Literal["not_specified", "specified", "unknown"] = "not_specified"
        self.pending_variants: tuple[DocumentVariant, ...] = ()
        self.search_status: Literal["pending", "completed", "partial", "technical_error"] = "pending"
        self.extraction_status: Literal["pending", "skipped", "completed", "technical_error"] = "pending"
        self.extraction_result: ValidatedExtraction | None = None
        self.extraction_error: str | None = None
        self.extraction_diagnostics: tuple[ValidationDiagnostic, ...] = ()
        self.collection_complete = False
        self.document_collection_incomplete_due_to_error = False
        self.complete = False
        self.environment: EnvironmentalData | None = None
        self.assessment_result: AssessmentResult | None = None
        self.report: AssessmentReport | None = None
        self.outcome: Outcome | None = None
        self.failure_stage: ProcessingStage | None = None
        self._environment_ready = False
        self._prepared_extraction = {}
        self._extraction_documents: tuple[AuthorizedDocument, ...] = ()
        self._pending_candidate: CandidateRecord | None = None
        self._variants: dict[str, tuple[AuthorizedDocument, DocumentVariant]] = {}
        self._accepted_models = {model_comparison_key(model)}
        self._web_cache = {}
        self._search_results: dict[tuple[str, str], list[str]] = {}
        self._legal_cache: dict[tuple[str, str], WebReview] = {}
        self._legal_generations: dict = {}
        self._collection = DocumentCollection(
            manufacturer, model, build_document_queries, search_documents,
        )

    @property
    def documents(self) -> tuple[AuthorizedDocument, ...]:
        """Provide documents for extraction only after collection is complete."""
        if not self.collection_complete:
            raise RuntimeError("Document collection is not complete.")
        return self._collection.matches

    @property
    def identity_failures(self) -> tuple[tuple[DocumentCandidate, str], ...]:
        """Return safe identification errors for candidates in the current model round."""
        return self._collection.identity_failures

    @property
    def variants(self) -> tuple[DocumentVariant, ...]:
        """Return deduplicated documentary refinements for the current model."""
        return tuple(variant for _, variant in self._variants.values())

    @property
    def variant_sources(self) -> tuple[tuple[AuthorizedDocument, DocumentVariant], ...]:
        """Retain the source PDF for each variant's physical page citations."""
        return tuple(self._variants.values())

    def advance(self) -> tuple[DocumentVariant, ...]:
        """Run until a model clarification is needed or the current run ends."""
        if self.pending_variants or self.complete:
            return self.pending_variants
        if not self.collection_complete:
            self._collect()
            if self.pending_variants:
                return self.pending_variants
        if self.extraction_status == "pending":
            self._extract()
        if self.initial_input is not None:
            self._evaluate(self.initial_input)
        self.complete = True
        return ()

    def retry(self, failed_stage: ProcessingStage) -> tuple[DocumentVariant, ...]:
        """Repeat failed work without clearing valid assessment results."""
        stage = self.failure_stage or failed_stage
        if stage == "collection" or (stage == "compatibility" and self.document_collection_incomplete_due_to_error):
            self.collection_complete = False
            self._collection.retry_failed_operations()
            self._legal_cache = {key: value for key, value in self._legal_cache.items()
                                 if value.decision != "technical_unavailable"}
            self._web_cache = {key: value for key, value in self._web_cache.items()
                               if getattr(value, "error", None) in (None, "unsupported_content_type")}
        if stage == "extraction":
            self.extraction_status = "pending"
            self.extraction_error = None
            self.extraction_diagnostics = ()
        if stage != "reporting":
            self.assessment_result = None
            if self.environment is not None and "archive_error" in self.environment.provenance:
                self._environment_ready = False
        self.failure_stage = None
        self.outcome = None
        self.complete = False
        return self.advance()

    def _collect(self) -> None:
        """Continue the current model round until collection finishes or needs a reply."""
        self._enter_stage("collection")
        with (
            cache_web_requests(self._web_cache, cache_binary=self._workspace is None),
            _cache_web_reviews(self._legal_cache, self._legal_generations),
            retain_search_results(self._search_results),
        ):
            while not self._collection.target_reached:
                record = self._pending_candidate or self._collection.next_candidate()
                if record is None:
                    break
                self._pending_candidate = record
                check_cancelled()
                document = self._process_candidate(record)
                self._pending_candidate = None
                check_cancelled()
                if document is None:
                    continue
                for variant in document.identity.variants:
                    key = model_comparison_key(variant.name)
                    if key and key not in self._accepted_models:
                        self._variants.setdefault(key, (document, variant))
                if self.variant_status == "unknown":
                    continue
                if self._variants:
                    self.pending_variants = self.variants
                    return
        if self._collection.target_reached or not self._collection.failed_queries:
            self.search_status = "completed"
        elif self._collection.successful_queries:
            self.search_status = "partial"
        else:
            self.search_status = "technical_error"
        self.document_collection_incomplete_due_to_error = not self._collection.target_reached and bool(
            self._collection.failed_queries or self._collection.has_legal_failures or self.identity_failures
        )
        self.collection_complete = True
        if self.documents != self._extraction_documents:
            self._prepared_extraction.clear()
            self.extraction_result = None
            self.extraction_status = "pending"
            self.extraction_error = None
            self.extraction_diagnostics = ()

    def _extract(self) -> None:
        self._extraction_documents = self.documents
        if not self.documents:
            self.extraction_status = "skipped"
            return
        try:
            self._enter_stage("extraction")
            with retain_prepared_extraction(self._prepared_extraction):
                self.extraction_result = extract_technical_requirements(
                    self.manufacturer, self.model, self.variant_status, self.documents,
                )
        except (ValueError, RuntimeError, OSError) as error:
            self.extraction_error = type(error).__name__
            if isinstance(error, UnusableExtractionError):
                self.extraction_diagnostics = error.diagnostics
            self.extraction_status = "technical_error"
            _LOGGER.warning("Technical extraction failed: %s", self.extraction_error)
        else:
            self.extraction_status = "completed" if self.extraction_result is not None else "skipped"
            if self.extraction_result is not None:
                self._prepared_extraction.clear()

    def _evaluate(self, initial: InitialAssessmentInput) -> None:
        if self.extraction_status == "technical_error":
            self.failure_stage = "extraction"
            self.outcome = "Something went wrong"
            return
        if self.extraction_result is None:
            if self.document_collection_incomplete_due_to_error:
                self.failure_stage = "collection"
                self.outcome = "Something went wrong"
            else:
                self.outcome = "Unable to assess"
            return

        location = initial.location
        stage: ProcessingStage = "environment"
        try:
            if not self._environment_ready:
                self._enter_stage(stage)
                self.environment = load_environment(location, initial.utc_date)
                self._environment_ready = True
            stage = "compatibility"
            if self.assessment_result is None:
                self._enter_stage(stage)
                self.assessment_result = assess(AssessmentInput(
                    manufacturer=self.manufacturer,
                    model=self.model,
                    variant_status=self.variant_status,
                    extraction=self.extraction_result,
                    answers=initial.answers,
                    locality_id=location.locality_id if location is not None else None,
                    environment=self.environment,
                    document_urls=self.extraction_result.document_urls,
                    document_collection_incomplete_due_to_error=self.document_collection_incomplete_due_to_error,
                ))
            data = self.assessment_result.reporting_data
            self.outcome = data.outcome
            if self.outcome == "Something went wrong":
                self.failure_stage = stage
            elif self.outcome != "Unable to assess":
                stage = "reporting"
                self._enter_stage(stage)
                self.report = generate_report(data, initial.local_date)
        except (ValueError, RuntimeError, OSError) as error:
            self.failure_stage = stage
            self.outcome = "Something went wrong"
            _LOGGER.warning("Assessment %s failed: %s", stage, type(error).__name__)

    def respond_to_clarification(
        self, choice: Literal["detected", "other", "unknown"], model: str | None = None
    ) -> tuple[DocumentVariant, ...]:
        """Apply a valid response and resume until the next pause or completion."""
        self.apply_clarification(choice, model)
        return self.advance()

    def apply_clarification(self, choice: Literal["detected", "other", "unknown"], model: str | None = None) -> None:
        if not self.pending_variants:
            raise RuntimeError("No model clarification is pending.")
        if choice == "unknown":
            self.variant_status = "unknown"
        else:
            if choice not in ("detected", "other"):
                raise ValueError("Invalid model clarification choice.")
            if model is None or not model.strip():
                raise ValueError("This field is required.")
            key = model_comparison_key(model)
            if key in self._accepted_models:
                raise ValueError(_REPEATED_MODEL_MESSAGE)
            if choice == "detected" and model not in {variant.name for variant in self.pending_variants}:
                raise ValueError("Select one of the offered model names.")
            self.model = model
            self._accepted_models.add(key)
            self.variant_status = "specified"
            self._variants.clear()
            self._search_results.clear()
            self._collection.change_model(model)
        self._prepared_extraction.clear()
        self._extraction_documents = ()
        self.extraction_status = "pending"
        self.extraction_result = None
        self.pending_variants = ()

    def _enter_stage(self, stage: ProcessingStage) -> None:
        check_cancelled()
        if self._on_stage is not None:
            self._on_stage(stage)

    def _process_candidate(self, record: CandidateRecord) -> AuthorizedDocument | None:
        """Process a candidate by performing or reusing legal and identity reviews."""
        legal = record.legal_review
        if legal is None or legal.decision == "technical_unavailable":
            candidate = record.candidate
            try:
                checkpoint = (record, self._workspace) if self._workspace is not None else None
                token = _candidate_checkpoint.set(checkpoint)
                try:
                    legal = run_legal_review(candidate.document_url, candidate.source_url)
                finally:
                    _candidate_checkpoint.reset(token)
                check_cancelled()
            except UnsafeAddress:
                _LOGGER.info("Skipping candidate whose URL could not be prepared for HTTPS.")
                return None
            except (ValueError, RuntimeError, OSError) as error:
                _LOGGER.warning("Legal review failed: %s", type(error).__name__)
                legal = LegalReviewResult(
                    "technical_unavailable",
                    WebReview("technical_unavailable", None, {}, error_code="legal_review_failed"),
                )
            self._collection.record_legal_review(record, legal)
        if legal.decision != "authorized":
            return None
        failure = None
        if self.model in record.identities and self.model not in record.identity_failures:
            identity = record.identities[self.model]
        else:
            identity = None
            started = monotonic()
            try:
                check_cancelled()
                if self._workspace is not None and legal.pdf:
                    path = self._workspace / f"{uuid4().hex}.pdf"
                    path.write_bytes(legal.pdf)
                    legal = replace(legal, pdf=None, pdf_path=path)
                    record.legal_review = legal
                if not (legal.pdf or legal.pdf_path) or not legal.pdf_review or not legal.pdf_review.pages:
                    raise ValueError("Authorized PDF or page records are missing.")
                identity = identify_document(self.manufacturer, self.model, legal.pdf_review.pages)
            except (ValueError, RuntimeError, OSError) as error:
                if isinstance(error, SafeWorkerError):
                    failure = str(error)
                elif isinstance(error, ValueError):
                    failure = "Invalid identity input or response."
                elif isinstance(error, OSError):
                    failure = "Identity processing could not access a local resource."
                else:
                    failure = "Identity processing failed."
                _LOGGER.warning("Document identification failed: %s", failure)
            finally:
                _LOGGER.info("Document identification took %.3f s; outcome=%s", monotonic() - started,
                             identity.status if identity is not None else "technical_error")
        return self._collection.record_identity(record, identity, failure=failure)


def run_legal_review(document_url: str, primary_url: str | None) -> LegalReviewResult:
    """Run the legal review for one technical document candidate."""
    document_url = prepare_https_url(document_url)
    if primary_url is not None:
        primary_url = prepare_https_url(primary_url)
    web_review = _get_web_review(primary_url, document_url)
    if web_review.decision != "internal_review_required":
        return LegalReviewResult(web_review.decision, web_review)

    check_cancelled()
    started = monotonic()
    checkpoint = _candidate_checkpoint.get()
    record, workspace = checkpoint if checkpoint is not None else (None, None)
    try:
        download = None
        if record is not None and record.pending_pdf_path is not None:
            if record.pending_document_url != document_url:
                _clear_candidate_pdf(record)
            else:
                try:
                    download = PageResponse(document_url, pdf=record.pending_pdf_path.read_bytes())
                except FileNotFoundError:
                    _clear_candidate_pdf(record)
                except OSError:
                    _clear_candidate_pdf(record)
                    raise
        if download is None:
            download = download_pdf(document_url)
    finally:
        _LOGGER.info("PDF download took %.3f s", monotonic() - started)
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

    check_cancelled()
    if record is not None and workspace is not None:
        if record.pending_pdf_path is None:
            record.pending_pdf_path = workspace / f"{uuid4().hex}.pdf"
            try:
                record.pending_pdf_path.write_bytes(download.pdf)
            except OSError:
                _clear_candidate_pdf(record)
                raise
            record.pending_document_url = document_url

        def keep_pages(pages: list[dict]) -> None:
            record.pending_pages = pages

        pdf_review = interpret_pdf_review(
            web_review, download.url, download.pdf, saved_pages=record.pending_pages, keep_pages=keep_pages,
        )
    else:
        pdf_review = interpret_pdf_review(web_review, download.url, download.pdf)
    authorized = pdf_review.decision == "authorized"
    pdf_path = None
    if record is not None:
        if authorized:
            pdf_path = record.pending_pdf_path
            record.pending_pdf_path = None
        if pdf_review.decision != "technical_unavailable":
            _clear_candidate_pdf(record)
    return LegalReviewResult(
        pdf_review.decision,
        web_review,
        pdf_review=pdf_review,
        pdf=download.pdf if authorized and pdf_path is None else None,
        document_url=download.url if authorized else None,
        pdf_path=pdf_path,
    )


def _clear_candidate_pdf(record: CandidateRecord) -> None:
    """Release working PDF data when it no longer applies."""
    if record.pending_pdf_path is not None:
        try:
            record.pending_pdf_path.unlink(missing_ok=True)
        except OSError:
            _LOGGER.warning("Could not remove a pending PDF; evaluation cleanup will retry.")
        record.pending_pdf_path = None
    record.pending_pages = None
    record.pending_document_url = None


@contextmanager
def _cache_web_reviews(cache: dict[tuple[str, str], WebReview], pending=None):
    """Keep web reviews only for the current equipment assessment."""
    token = _web_review_cache.set(cache)
    pending_token = _web_generation_cache.set(pending)
    try:
        yield
    finally:
        _web_generation_cache.reset(pending_token)
        _web_review_cache.reset(token)


def _get_web_review(primary_url: str | None, document_url: str) -> WebReview:
    """Reuse a web decision only for the same source and prepared PDF."""
    cache = _web_review_cache.get()
    if cache is None or primary_url is None:
        return interpret_web_review(primary_url, document_url)

    key = (page_url(primary_url), document_url)
    if key not in cache:
        pending = _web_generation_cache.get()
        if pending is None:
            cache[key] = interpret_web_review(primary_url, document_url)
        else:
            with retain_web_generations(pending.setdefault(key, {})):
                cache[key] = interpret_web_review(primary_url, document_url)
            pending.pop(key, None)
    return cache[key]
