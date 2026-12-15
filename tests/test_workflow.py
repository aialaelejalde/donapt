"""Tests the complete assessment workflow and its lifecycle."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from inspect import getsource
from pathlib import Path
from threading import Barrier, Event
from time import monotonic, sleep
from unittest.mock import Mock, call

import pymupdf
import pytest
import requests

from backend.document_identity import identity as document_identity
from backend.document_identity.identity import DocumentIdentity, DocumentVariant
from backend.document_search import search as document_search
from backend.document_search.collection import DocumentCollection
from backend.document_search.provenance import DocumentCandidate, inspection_failures
from backend.environmental_data import climate
from backend.environmental_data.location import Location, search_locations, select_location
from backend.integrations.openai import count_input_tokens
from backend.integrations.public_web import PageResponse, PublicHttpsAdapter
from backend.integrations.open_meteo import OpenMeteoError
from backend.integrations.temporary_process import SafeWorkerError
from backend.legal_review import interpreter
from backend.legal_review.interpreter import PdfReview, WebReview
from backend.legal_review.validator import OPERATIONS
from backend.reporting import generator
from backend.reporting.pdf import generate_pdf
from backend.technical_extraction import extraction
from backend.technical_extraction.schema import DocumentSource
from backend.technical_extraction.validation import UnusableExtractionError, ValidationDiagnostic, validate_extraction
from backend.workflow import run
from backend.workflow.inputs import prepare_assessment_input
from backend.workflow import lifecycle as lifecycle_module
from backend.workflow.lifecycle import EvaluationLifecycle
from test_compatibility import requirement as compatibility_requirement
from test_legal_review import assessment_rows


PRIMARY = "https://publisher.example/catalog"
DOCUMENT = "https://PUBLISHER.example:443/manu%61l.pdf?edition=1#download"
DOWNLOAD_URL = "https://publisher.example/manual.pdf?edition=1"
PDF = b"%PDF-1.7 synthetic bytes"
PAGES = [{"page": 1, "text": "X100 Manual", "origin": "native", "error": None}]
MATCH = DocumentIdentity("match", "Manual for the model.", [{"page": 1, "quote": "X100 Manual"}])
STARTED_AT = datetime.fromisoformat("2026-12-01T00:15:00+01:00")
run_legal_review_original = run.run_legal_review



@pytest.fixture
def form():
    return {
        "manufacturer": " Acme ", "model": " A-12 ", "equipment_condition": "unknown",
        "country": "es", "locality": " Bilbao ", "electricity_supply": "none",
        "main_source": "grid", "voltage": "bad hidden value", "frequency": "50",
        "backup_power": "yes", "indoor_temperature_control": "unknown",
        "indoor_humidity_control": "no", "clean_water": "yes", "cleaning_disinfection": "yes",
        "sterilization": "no", "technical_maintenance": "yes", "trained_staff": "unknown",
        "equipment_notes": " Note\n", "facility_notes": "",
    }


def test_snapshot_keeps_original_form_and_distinct_dates(form):
    original = form.copy()
    result = prepare_assessment_input(form, started_at=STARTED_AT)
    form["voltage"] = "230"

    assert result.original_form == original
    with pytest.raises(TypeError):
        result.original_form["voltage"] = "changed"
    assert result.manufacturer == "Acme" and result.model == "A-12"
    assert result.local_date.isoformat() == "2026-12-01"
    assert result.utc_date.isoformat() == "2026-11-30"
    assert result.location is None
    assert result.answers.country == "ES"
    assert result.answers.equipment_notes == " Note\n"
    assert not {"main_source", "voltage", "frequency", "backup_power"} & result.answers.visible().keys()
    assert result.answers.voltage is None


def test_visible_electrical_answers_and_selected_location(form):
    location = Location(id=1, name="Bilbao", country_code="ES", country="Spain",
                        latitude=43.26, longitude=-2.93)
    form.update(electricity_supply="unknown", voltage=" 230.5 ", frequency="", backup_power="unknown")
    result = prepare_assessment_input(form, started_at=STARTED_AT, location=location)
    assert result.location is location
    assert result.answers.voltage == 230.5
    assert result.answers.frequency is None
    assert result.answers.backup_power == "unknown"
    with pytest.raises(ValueError, match="selected country"):
        prepare_assessment_input(form | {"country": "FR"}, started_at=STARTED_AT, location=location)


@pytest.mark.parametrize(("field", "value"), [
    ("manufacturer", " "), ("model", ""), ("locality", " "), ("country", "XX"),
    ("country", "ß"),
    ("equipment_condition", ""), ("clean_water", ""), ("main_source", ""), ("backup_power", None),
    ("voltage", "0"), ("voltage", True), ("voltage", "1_000"), ("frequency", "-50"), ("frequency", "NaN"),
])
def test_backend_rejects_invalid_visible_answers(form, field, value):
    form.update(electricity_supply="reliable", voltage="230")
    form[field] = value
    with pytest.raises(ValueError):
        prepare_assessment_input(form, started_at=STARTED_AT)


def test_start_time_requires_explicit_offset(form):
    with pytest.raises(ValueError, match="UTC offset"):
        prepare_assessment_input(form, started_at=STARTED_AT.replace(tzinfo=None))


@pytest.fixture
def integrated_backend(monkeypatch, extraction_stage):
    services = Mock()
    candidate = DocumentCandidate(DOWNLOAD_URL, PRIMARY, "observed_link")
    services.search.side_effect = [[candidate], [], [], []]
    services.legal.return_value = run.LegalReviewResult(
        "authorized", WebReview("internal_review_required", None, {}),
        pdf_review=PdfReview("authorized", pages=PAGES), pdf=PDF, document_url=DOWNLOAD_URL,
    )
    services.identity.return_value = MATCH
    extraction_stage.return_value = replace(
        extraction_stage.return_value,
        requirements=(compatibility_requirement(evidence=[
            {"document_id": "doc_1", "page": 1, "quote": "Use 50 to less than 60 Hz."},
        ]),),
        sources=(DocumentSource(document_id="doc_1", title="Device manual", title_type="descriptive", evidence=[]),),
        document_urls=(("doc_1", DOWNLOAD_URL),),
    )
    services.attach_mock(extraction_stage, "extract")

    def wording(request):
        data = json.loads(request["input"])
        names = data["predefined_public_names"]
        response = {
            "equipment_description": None,
            "assessment_summary": "Review the equipment and facility before donation.",
            "findings": [
                {
                    "finding_ids": [row["requirement_id"]],
                    "name": None if row["requirement_id"] in names else "Equipment requirement",
                    "equipment_requirements": "Follow the manual.",
                    "assessment": "Check the facility supply.",
                }
                for row in data["reporting_data"]["findings"]
            ],
            "recommended_actions": [],
        }
        return {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(response)}]},
        ]}

    services.write.side_effect = wording
    services.environment.side_effect = climate.load_environment
    services.assess.side_effect = run.assess
    services.report.side_effect = run.generate_report
    monkeypatch.setattr(run, "search_documents", services.search)
    monkeypatch.setattr(run, "run_legal_review", services.legal)
    monkeypatch.setattr(run, "identify_document", services.identity)
    monkeypatch.setattr(run, "load_environment", services.environment)
    monkeypatch.setattr(climate, "fetch_archive", services.archive)
    monkeypatch.setattr(run, "assess", services.assess)
    monkeypatch.setattr(run, "generate_report", services.report)
    monkeypatch.setattr(generator.openai, "create_response", services.write)
    return services


def _initial_input(form, *, location=None, frequency="50"):
    return prepare_assessment_input(form | {
        "manufacturer": "Acme", "model": "X100", "electricity_supply": "reliable",
        "equipment_condition": "used_functional",
        "voltage": "230", "frequency": frequency, "equipment_notes": "",
    }, started_at=STARTED_AT, location=location)


def test_full_workflow_sequences_stages_and_uses_effective_model_and_dates(form, integrated_backend):
    services = integrated_backend
    candidates = next(services.search.side_effect)
    services.search.side_effect = [candidates, [], [], [], []]
    services.identity.side_effect = [_match_with_variants("X100-A"), MATCH]
    services.archive.side_effect = OpenMeteoError("Archive unavailable")
    location = Location(id=1, name="Bilbao", country_code="ES", country="Spain",
                        latitude=43.26, longitude=-2.93, elevation=19)
    initial = _initial_input(form, location=location)
    workflow = run.AssessmentWorkflow(initial)
    extract = services.extract.return_value

    def extract_after_collection(*args):
        assert workflow.collection_complete and not workflow.complete
        return extract

    services.extract.side_effect = extract_after_collection
    assert [option.name for option in workflow.advance()] == ["X100-A"]
    assert not workflow.collection_complete and not workflow.complete
    services.extract.assert_not_called()
    services.environment.assert_not_called()
    assert workflow.respond_to_clarification("detected", "X100-A") == ()

    assert workflow.complete and workflow.collection_complete
    assert initial.model == "X100" and workflow.report.model == "X100-A"
    assert workflow.variant_status == "specified"
    assert workflow.report.assessment_date == initial.local_date
    services.legal.assert_called_once()
    services.extract.assert_called_once_with("Acme", "X100-A", "specified", workflow.documents)
    services.environment.assert_called_once_with(location, initial.utc_date)
    _, _, start, end = services.archive.call_args.args
    assert (start.isoformat(), end.isoformat()) == ("2021-11-01", "2026-10-31")
    assert workflow.environment.altitude_m == 19
    assert workflow.environment.outdoor_temperature_c is None
    assert workflow.outcome == "Further assessment required"
    assert [(source.title, source.url) for source in workflow.report.sources] == [("Device manual", DOWNLOAD_URL)]
    calls = [name for name, _, _ in services.mock_calls if name in {"extract", "environment", "assess", "report"}]
    assert calls == ["extract", "environment", "assess", "report"]
    assert workflow.advance() == ()
    services.report.assert_called_once()


@pytest.mark.parametrize(("cause", "outcome"), [
    ("none", "Unable to assess"), ("unverified", "Unable to assess"),
    ("search", "Something went wrong"), ("legal", "Something went wrong"),
    ("identity", "Something went wrong"),
])
def test_full_workflow_distinguishes_documentary_absence_from_failures(form, integrated_backend, cause, outcome):
    services = integrated_backend
    if cause == "none":
        services.search.side_effect = [[], [], [], []]
    elif cause == "search":
        services.search.side_effect = [[], OSError("Search failed"), [], []]
    elif cause in ("legal", "unverified"):
        decision = "technical_unavailable" if cause == "legal" else "verification_incomplete"
        services.legal.return_value = run.LegalReviewResult(decision, WebReview(decision, None, {}))
    else:
        services.identity.side_effect = RuntimeError("Identity failed")

    workflow = run.AssessmentWorkflow(_initial_input(form))
    assert workflow.advance() == ()
    assert workflow.complete and workflow.collection_complete
    assert workflow.outcome == outcome
    assert workflow.document_collection_incomplete_due_to_error == (outcome == "Something went wrong")
    assert workflow.report is None
    services.extract.assert_not_called()
    services.environment.assert_not_called()
    services.report.assert_not_called()


@pytest.mark.parametrize(("partial", "frequency", "outcome"), [
    (False, "50", "No incompatibilities identified"),
    (True, "50", "Further assessment required"),
    (True, "60", "Incompatibilities identified"),
])
def test_full_workflow_does_not_penalize_a_clean_search_with_one_document(
    form, integrated_backend, partial, frequency, outcome,
):
    services = integrated_backend
    if partial:
        candidate = next(services.search.side_effect)[0]
        services.search.side_effect = [[candidate], RuntimeError("Search interrupted"), [], []]
    workflow = run.AssessmentWorkflow(_initial_input(form, frequency=frequency))
    workflow.advance()

    assert len(workflow.documents) == 1
    assert workflow.outcome == outcome
    assert workflow.report is not None
    assert bool(workflow.assessment_result.reporting_data.limitations) == partial
    assert services.assess.call_args.args[0].document_collection_incomplete_due_to_error == partial
    services.archive.assert_not_called()


@pytest.mark.parametrize("stage", ["extraction", "compatibility", "reporting", "no_usable_findings"])
def test_full_workflow_does_not_publish_an_unusable_report(form, integrated_backend, stage):
    services = integrated_backend
    if stage == "extraction":
        services.extract.side_effect = RuntimeError("Extraction failed.")
    elif stage == "compatibility":
        services.assess.side_effect = RuntimeError("Compatibility failed.")
    elif stage == "reporting":
        services.write.side_effect = RuntimeError("Report wording failed.")
    else:
        services.extract.return_value = replace(services.extract.return_value, requirements=())

    workflow = run.AssessmentWorkflow(_initial_input(form))
    workflow.advance()

    assert workflow.complete and workflow.collection_complete
    assert workflow.report is None
    if stage == "no_usable_findings":
        assert workflow.outcome == "Unable to assess" and workflow.failure_stage is None
    else:
        assert workflow.outcome == "Something went wrong" and workflow.failure_stage == stage
    if stage == "reporting":
        assert workflow.assessment_result.reporting_data.outcome == "No incompatibilities identified"
        services.report.assert_called_once()
    else:
        services.report.assert_not_called()


def test_full_workflow_no_usable_findings_after_partial_collection_is_a_technical_error(form, integrated_backend):
    services = integrated_backend
    candidates = next(services.search.side_effect)
    services.search.side_effect = [candidates, RuntimeError("Search interrupted"), [], []]
    services.extract.return_value = replace(services.extract.return_value, requirements=())

    workflow = run.AssessmentWorkflow(_initial_input(form))
    workflow.advance()

    assert workflow.outcome == "Something went wrong"
    assert workflow.assessment_result.reporting_data.outcome == workflow.outcome
    assert workflow.report is None
    services.report.assert_not_called()


@pytest.fixture(autouse=True)
def extraction_stage(monkeypatch):
    unknown = {"value": "unknown", "evidence": []}
    validated = validate_extraction({
        "equipment": {"type": unknown, "description": unknown}, "requirements": [], "sources": [],
    }, {}, model="X100")
    extract = Mock(return_value=validated)
    monkeypatch.setattr(run, "extract_technical_requirements", extract)
    return extract


@pytest.fixture(autouse=True)
def identity_count(monkeypatch):
    counter = Mock(return_value=100)
    monkeypatch.setattr(document_identity, "count_input_tokens", counter)
    return counter


@pytest.fixture
def phases(monkeypatch):
    phases = Mock()
    phases.web.return_value = WebReview("internal_review_required", [], {})
    phases.download.return_value = PageResponse(DOWNLOAD_URL, pdf=PDF)
    monkeypatch.setattr(run, "interpret_web_review", phases.web)
    monkeypatch.setattr(run, "download_pdf", phases.download)
    monkeypatch.setattr(run, "interpret_pdf_review", phases.internal)
    return phases


def test_authorized_candidate_reuses_downloaded_bytes_and_page_records_in_order(phases):
    pages = [{"page": 1, "text": "Manual", "origin": "native", "error": None}]
    phases.internal.return_value = PdfReview("authorized", [], pages=pages)
    result = run.run_legal_review(DOCUMENT, PRIMARY)

    assert phases.mock_calls == [
        call.web(PRIMARY, DOWNLOAD_URL),
        call.download(DOWNLOAD_URL),
        call.internal(phases.web.return_value, DOWNLOAD_URL, PDF),
    ]
    assert phases.internal.call_args.args[0] is phases.web.return_value
    assert phases.internal.call_args.args[2] is PDF
    assert result.decision == "authorized"
    assert result.pdf is PDF
    assert result.document_url == DOWNLOAD_URL
    assert result.pdf_review is phases.internal.return_value
    assert result.pdf_review.pages is pages


@pytest.mark.parametrize(("decision", "error"), [
    ("restricted", None),
    ("verification_incomplete", "source_page_missing"),
    ("technical_unavailable", "http_403"),
])
def test_unfavorable_web_review_stops_before_download(phases, decision, error):
    phases.web.return_value = WebReview(decision, None, {}, error)

    result = run.run_legal_review(DOCUMENT, PRIMARY)

    assert phases.mock_calls == [call.web(PRIMARY, DOWNLOAD_URL)]
    assert result.decision == decision
    assert result.web_review.error == error
    assert result.pdf_review is None
    assert result.pdf is None


@pytest.mark.parametrize(("response", "decision", "error"), [
    (PageResponse(DOWNLOAD_URL, error="redirect_not_followed"),
     "verification_incomplete", "redirect_not_followed"),
    (PageResponse(DOWNLOAD_URL, error="request_timeout"),
     "technical_unavailable", "request_timeout"),
    (PageResponse("https://publisher.example/manual.pdf?edition=2", pdf=PDF),
     "verification_incomplete", "document_url_mismatch"),
])
def test_failed_or_mismatched_download_stops_before_internal_review(phases, response, decision, error):
    phases.download.return_value = response

    result = run.run_legal_review(DOCUMENT, PRIMARY)

    assert phases.mock_calls == [call.web(PRIMARY, DOWNLOAD_URL), call.download(DOWNLOAD_URL)]
    assert result.decision == decision
    assert result.download_error == error
    assert result.pdf_review is None
    assert result.pdf is None


@pytest.mark.parametrize(("decision", "error"), [
    ("restricted", None),
    ("verification_incomplete", "pdf_extraction_incomplete"),
    ("technical_unavailable", "no_readable_text"),
])
def test_unfavorable_internal_review_does_not_return_pdf_or_pages(phases, decision, error):
    phases.internal.return_value = PdfReview(decision, error=error)

    result = run.run_legal_review(DOCUMENT, PRIMARY)

    assert result.decision == decision
    assert result.pdf_review is phases.internal.return_value
    assert result.pdf_review.error == error
    assert result.pdf is None
    assert result.pdf_review.pages is None


def finish_assessment(model="X100"):
    assessment = run.AssessmentWorkflow("Acme", model)
    assert assessment.advance() == ()
    assert assessment.complete
    return assessment


def test_document_collection_stops_at_three_and_keeps_legal_and_identity_results(monkeypatch, extraction_stage):
    candidates = [
        DocumentCandidate(f"https://publisher.example/manual-{index}.pdf", PRIMARY, "observed_link")
        for index in range(6)
    ]
    search = Mock(return_value=candidates)
    pages = [{"page": 1, "text": "Manual", "origin": "ocr", "error": None}]
    granted = run.LegalReviewResult(
        "authorized", WebReview("internal_review_required", [], {}),
        pdf_review=PdfReview("authorized", [], pages=pages), pdf=PDF,
    )
    review = Mock(return_value=granted)
    monkeypatch.setattr(run, "search_documents", search)
    monkeypatch.setattr(run, "run_legal_review", review)
    identify = Mock(return_value=MATCH)
    monkeypatch.setattr(run, "identify_document", identify)

    assessment = finish_assessment("X100 Rev B")
    assert assessment.search_status == "completed"
    authorized = assessment.documents

    search.assert_called_once_with(run.build_document_queries("Acme", "X100 Rev B")[0], "X100 Rev B")
    assert review.call_args_list == [
        call(candidate.document_url, candidate.source_url) for candidate in candidates[:3]
    ]
    assert identify.call_args_list == [call("Acme", "X100 Rev B", pages)] * 3
    assert [document.candidate for document in authorized] == candidates[:3]
    assert all(document.legal_review is granted for document in authorized)
    assert all(document.identity is MATCH for document in authorized)
    extraction_stage.assert_called_once_with("Acme", "X100 Rev B", "not_specified", authorized)
    assert assessment.extraction_status == "completed"
    assert assessment.extraction_result is extraction_stage.return_value
    assert assessment.advance() == ()
    extraction_stage.assert_called_once()


def test_document_collection_caps_reviews_and_does_not_carry_over_candidates(monkeypatch):
    batches = [
        [
            DocumentCandidate(f"https://publisher.example/{batch}-{index}.pdf", PRIMARY, "observed_link")
            for index in range(12)
        ]
        for batch in range(4)
    ]
    duplicate = DocumentCandidate(
        "https://PUBLISHER.example:443/0-%30.pdf#notes", "https://publisher.example/other", "observed_link"
    )
    resurfaced = batches[0][5]
    invalid = DocumentCandidate("https://publisher.example:bad/invalid.pdf", PRIMARY, "observed_link")
    search = Mock(side_effect=[batches[0], [duplicate, invalid, resurfaced, *batches[1]], *batches[2:]])
    review = Mock(return_value=run.LegalReviewResult("restricted", WebReview("restricted", None, {})))
    monkeypatch.setattr(run, "search_documents", search)
    monkeypatch.setattr(run, "run_legal_review", review)

    assert finish_assessment().documents == ()

    assert search.call_args_list == [
        call(query, "X100") for query in run.build_document_queries("Acme", "X100")
    ]
    assert review.call_args_list == [
        call(candidate.document_url, candidate.source_url)
        for candidate in [*batches[0][:5], resurfaced, *batches[1][:4], *batches[2][:5], *batches[3][:5]]
    ]


def test_document_collection_reviews_and_downloads_each_prepared_url_once(
    monkeypatch, caplog,
):
    bad = DocumentCandidate("https://*.example/manual.pdf", PRIMARY, "observed_link")
    candidate = DocumentCandidate(DOCUMENT, PRIMARY, "observed_link")
    duplicate = DocumentCandidate(DOWNLOAD_URL, PRIMARY, "observed_link")
    monkeypatch.setattr(run, "search_documents", Mock(return_value=[bad, candidate, duplicate]))
    web = Mock(return_value=WebReview("internal_review_required", [], {}))
    monkeypatch.setattr(run, "interpret_web_review", web)
    monkeypatch.setattr(run, "interpret_pdf_review", Mock(return_value=PdfReview("authorized", pages=PAGES)))
    monkeypatch.setattr(run, "identify_document", Mock(return_value=MATCH))
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/pdf"
    response._content = PDF
    response._content_consumed = True
    send = Mock(return_value=response)
    monkeypatch.setattr(PublicHttpsAdapter, "send", send)

    with caplog.at_level("INFO", logger=DocumentCollection.__module__):
        authorized = finish_assessment().documents

    assert "invalid document or source URL" in caplog.text
    assert [item.candidate for item in authorized] == [candidate]
    web.assert_called_once_with(PRIMARY, DOWNLOAD_URL)
    send.assert_called_once()
    assert send.call_args.args[0].url == DOWNLOAD_URL


def test_document_collection_keeps_authorized_results_after_search_failure(monkeypatch, caplog):
    first = DocumentCandidate(DOWNLOAD_URL, PRIMARY, "observed_link")
    second = DocumentCandidate("https://publisher.example/second.pdf", PRIMARY, "observed_link")
    unavailable = DocumentCandidate("https://publisher.example/third.pdf", PRIMARY, "observed_link")
    exa = Mock(side_effect=[
        [{"url": first.document_url}],
        RuntimeError("Exa request failed."),
        [],
        [{"url": second.document_url}, {"url": unavailable.document_url}],
    ])
    discover = Mock(side_effect=[[first], [second, unavailable]])
    granted = run.LegalReviewResult(
        "authorized", WebReview("internal_review_required", [], {}),
        pdf_review=PdfReview("authorized", [], pages=PAGES), pdf=PDF,
    )
    review = Mock(side_effect=[
        granted, granted,
        run.LegalReviewResult("technical_unavailable", WebReview("technical_unavailable", None, {})),
    ])
    monkeypatch.setattr(document_search, "search_exa", exa)
    monkeypatch.setattr(document_search, "discover_document_candidates", discover)
    monkeypatch.setattr(run, "run_legal_review", review)
    identify = Mock(return_value=MATCH)
    monkeypatch.setattr(run, "identify_document", identify)

    assessment = finish_assessment()
    assert assessment.search_status == "partial"
    assert assessment.documents == (
        run.AuthorizedDocument(first, granted, MATCH),
        run.AuthorizedDocument(second, granted, MATCH),
    )
    assert identify.call_args_list == [call("Acme", "X100", PAGES)] * 2
    assert "Document search query 2 failed: RuntimeError" in caplog.text
    assert exa.call_args_list == [call(query) for query in run.build_document_queries("Acme", "X100")]
    assert discover.call_count == 2
    assert review.call_args_list == [
        call(candidate.document_url, candidate.source_url) for candidate in (first, second, unavailable)
    ]


@pytest.mark.parametrize(("successful_queries", "expected"), [
    (0, "technical_error"), (1, "partial"), (4, "completed"),
])
def test_empty_search_outcome_distinguishes_failed_queries(monkeypatch, successful_queries, expected):
    exa = Mock(side_effect=[[]] * successful_queries + [RuntimeError("Exa unavailable.")] * (4 - successful_queries))
    monkeypatch.setattr(document_search, "search_exa", exa)

    assessment = finish_assessment()

    assert assessment.search_status == expected
    assert assessment.documents == ()
    assert exa.call_args_list == [call(query) for query in run.build_document_queries("Acme", "X100")]


@pytest.mark.parametrize(("fallback", "review_count"), [
    pytest.param(False, 1, id="catalog"),
    pytest.param(True, 1, id="homepage"),
    pytest.param(False, 5, id="catalog-with-no-review-slots-left"),
])
def test_collection_retry_refreshes_only_failed_inspection_and_keeps_review_budget(
    monkeypatch, integrated_backend, fallback, review_count,
):
    unavailable_url = "https://other.example/" if fallback else "https://other.example/library"
    recovered_pdf = "https://other.example/manual.pdf"
    result_url = recovered_pdf if fallback else unavailable_url
    exa = Mock(side_effect=[[{"url": PRIMARY}, {"url": result_url}], [], [], []])
    services = integrated_backend
    restricted = run.LegalReviewResult("restricted", WebReview("restricted", None, {}))
    services.legal.side_effect = [services.legal.return_value, *([restricted] * (review_count - 1)),
                                  services.legal.return_value]
    monkeypatch.setattr(run, "search_documents", document_search.search_documents)
    monkeypatch.setattr(document_search, "search_exa", exa)

    def reply(status, content):
        response = requests.Response()
        response.status_code = status
        response.headers["Content-Type"] = "text/html"
        response._content = content.encode()
        response._content_consumed = True
        return response

    catalog = "".join(f'<a href="/manual-{index}.pdf">Manual</a>' for index in range(review_count))
    send = Mock(side_effect=[
        reply(200, catalog),
        reply(503, ""),
        reply(200, f'<a href="{recovered_pdf}">Manual</a>'),
    ])
    monkeypatch.setattr(PublicHttpsAdapter, "send", send)
    assessment = run.AssessmentWorkflow("Acme", "X100")

    assert assessment.advance() == ()
    has_review_slots = review_count < 5
    assert assessment.search_status == ("partial" if has_review_slots else "completed")
    assert assessment.document_collection_incomplete_due_to_error is has_review_slots
    first, = assessment.documents
    assert services.legal.call_count == review_count

    assert assessment.retry("collection") == ()

    assert assessment.documents[0] is first
    assert assessment.search_status == "completed"
    assert not assessment.document_collection_incomplete_due_to_error
    assert exa.call_count == 4
    expected_requests = [PRIMARY, unavailable_url]
    if has_review_slots:
        expected_requests.append(unavailable_url)
        assert services.legal.call_count == 2
        assert assessment.documents[1].candidate.document_url == recovered_pdf
    else:
        assert services.legal.call_count == 5
        assert assessment.documents == (first,)
    assert [args.args[0].url for args in send.call_args_list] == expected_requests


def test_collection_retries_legal_and_identity_failures_but_not_inspection_at_review_limit(integrated_backend):
    services = integrated_backend
    candidates = [
        DocumentCandidate(f"https://publisher.example/manual-{index}.pdf", PRIMARY, "observed_link")
        for index in range(5)
    ]

    first_query = run.build_document_queries("Acme", "X100")[0]

    def search(query, model):
        if query != first_query:
            return []
        failures = inspection_failures.get()
        assert failures is not None
        failures.add("http_503")
        return candidates

    successful_review = services.legal.return_value
    services.search.side_effect = search
    services.legal.side_effect = [
        run.LegalReviewResult("technical_unavailable", WebReview("technical_unavailable", None, {})),
        successful_review,
        *([run.LegalReviewResult("restricted", WebReview("restricted", None, {}))] * 3),
        successful_review,
    ]
    services.identity.side_effect = [RuntimeError("Identity unavailable"), MATCH, MATCH]
    assessment = run.AssessmentWorkflow("Acme", "X100")

    assert assessment.advance() == ()
    assert assessment.search_status == "completed"
    assert assessment.document_collection_incomplete_due_to_error

    assert assessment.retry("collection") == ()

    assert services.search.call_count == 4
    assert services.legal.call_args_list == [
        call(item.document_url, item.source_url) for item in [*candidates, candidates[0]]
    ]
    assert services.identity.call_count == 3
    assert [item.candidate for item in assessment.documents] == candidates[:2]
    assert not assessment.document_collection_incomplete_due_to_error


def test_document_collection_shares_html_but_not_failed_review_between_pdfs(monkeypatch):
    results = [{"url": PRIMARY}]
    exa = Mock(side_effect=[results, results, [], []])
    monkeypatch.setattr(document_search, "search_exa", exa)
    page = requests.Response()
    page.status_code = 200
    page.headers["Content-Type"] = "text/html"
    page._content = b'<a href="/first.pdf">First</a><a href="/second.pdf">Second</a>'
    page._content_consumed = True
    send = Mock(return_value=page)
    monkeypatch.setattr(PublicHttpsAdapter, "send", send)
    gpt = Mock(return_value={"status": "failed"})
    monkeypatch.setattr(interpreter, "create_response", gpt)
    download = Mock()
    monkeypatch.setattr(run, "download_pdf", download)

    assert finish_assessment().documents == ()

    assert [request.args[0].url for request in send.call_args_list] == [PRIMARY]
    assert gpt.call_count == 2
    download.assert_not_called()


def test_document_collection_preserves_review_order_across_evaluations(monkeypatch, phases):
    first = DocumentCandidate(DOWNLOAD_URL, PRIMARY, "observed_link")
    second = DocumentCandidate(
        "https://publisher.example/second.pdf", f"{PRIMARY}#manuals", "observed_link"
    )
    other_source = DocumentCandidate(
        "https://publisher.example/third.pdf", f"{PRIMARY}?region=other", "observed_link"
    )
    search = Mock(side_effect=[[first, other_source], [second], [], []] * 2)
    monkeypatch.setattr(run, "search_documents", search)
    passed = WebReview("internal_review_required", [], {PRIMARY: {"text": "Download terms"}})
    restricted = WebReview("restricted", None, {})
    phases.web.side_effect = [passed, restricted, passed] * 2
    second_pdf = b"%PDF-1.7 another document"
    phases.download.side_effect = [
        PageResponse(first.document_url, pdf=PDF),
        PageResponse(second.document_url, pdf=second_pdf),
    ] * 2
    phases.internal.return_value = PdfReview("authorized", pages=PAGES)
    monkeypatch.setattr(run, "identify_document", Mock(return_value=MATCH))

    for _ in range(2):
        authorized = finish_assessment().documents
        assert [document.candidate for document in authorized] == [first, second]
        assert all(document.legal_review.web_review is passed for document in authorized)

    assert phases.web.call_args_list == [
        call(first.source_url, first.document_url),
        call(other_source.source_url, other_source.document_url),
        call(run.prepare_https_url(second.source_url), second.document_url),
    ] * 2
    assert phases.download.call_args_list == [
        call(first.document_url), call(second.document_url),
    ] * 2
    assert phases.internal.call_args_list == [
        call(passed, first.document_url, PDF),
        call(passed, second.document_url, second_pdf),
    ] * 2


def test_identity_rejections_and_errors_use_legal_slots_but_do_not_stop_collection(monkeypatch, caplog):
    candidates = [
        DocumentCandidate(f"https://publisher.example/identity-{i}.pdf", PRIMARY, "observed_link")
        for i in range(7)
    ]
    search = Mock(side_effect=[RuntimeError("Exa unavailable."), candidates[:5], candidates[5:], []])
    granted = run.LegalReviewResult(
        "authorized", WebReview("internal_review_required", [], {}),
        pdf_review=PdfReview("authorized", pages=PAGES), pdf=PDF,
    )
    identify = Mock(side_effect=[
        DocumentIdentity("mismatch", "Other model.", [{"page": 1, "quote": "Other model"}]),
        RuntimeError("OpenAI request timed out."),
        DocumentIdentity("not_confirmed", "Insufficient evidence.", []),
        ValueError("Invalid identity evidence."),
        MATCH, MATCH, MATCH,
    ])
    review = Mock(return_value=granted)
    monkeypatch.setattr(run, "search_documents", search)
    monkeypatch.setattr(run, "run_legal_review", review)
    monkeypatch.setattr(run, "identify_document", identify)

    assessment = finish_assessment()
    assert assessment.search_status == "completed"
    documents = assessment.documents

    assert [document.candidate for document in documents] == candidates[4:]
    assert search.call_count == 3
    assert identify.call_count == review.call_count == 7
    assert "Identity processing failed." in caplog.text
    assert "Invalid identity input or response." in caplog.text


def test_authorized_pdf_flows_to_real_identity_stage_without_redownload(monkeypatch, phases):
    candidate = DocumentCandidate(DOWNLOAD_URL, PRIMARY, "observed_link")
    monkeypatch.setattr(run, "search_documents", Mock(side_effect=[[candidate], [], [], []]))
    phases.internal.return_value = PdfReview("authorized", [], pages=PAGES)
    payload = {"status": "match", "reason": MATCH.reason, "evidence": MATCH.evidence, "variants": []}
    gpt = Mock(return_value={"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps(payload)}]},
    ]})
    monkeypatch.setattr(document_identity, "create_response", gpt)

    documents = finish_assessment().documents

    assert len(documents) == 1
    assert documents[0].identity == MATCH
    assert documents[0].legal_review.pdf is PDF
    assert documents[0].legal_review.pdf_review.pages is PAGES
    phases.download.assert_called_once_with(DOWNLOAD_URL)
    gpt.assert_called_once()
    assert json.loads(gpt.call_args.args[0]["input"]) == {
        "manufacturer": "Acme", "model": "X100", "pages": [{"page": 1, "text": "X100 Manual"}],
    }


@pytest.fixture
def collection(monkeypatch):
    candidates = [
        DocumentCandidate(f"https://publisher.example/variant-{i}.pdf", PRIMARY, "observed_link")
        for i in range(8)
    ]
    granted = run.LegalReviewResult(
        "authorized", WebReview("internal_review_required", [], {}),
        pdf_review=PdfReview("authorized", [], pages=PAGES), pdf=PDF,
    )
    search = Mock()
    review = Mock(return_value=granted)
    identify = Mock()
    monkeypatch.setattr(run, "search_documents", search)
    monkeypatch.setattr(run, "run_legal_review", review)
    monkeypatch.setattr(run, "identify_document", identify)
    return candidates, search, review, identify


def _match_with_variants(*names):
    return DocumentIdentity("match", MATCH.reason, MATCH.evidence,
                            tuple(DocumentVariant(name, MATCH.evidence) for name in names))


def test_clarification_has_priority_on_third_match_and_unknown_releases_handoff(collection):
    candidates, search, review, identify = collection
    search.return_value = candidates
    identify.side_effect = [MATCH, MATCH, _match_with_variants("X100-A")]
    assessment = run.AssessmentWorkflow("Acme", "X100")

    assert [option.name for option in assessment.advance()] == ["X100-A"]
    assert assessment.advance() == assessment.pending_variants
    with pytest.raises(RuntimeError, match="not complete"):
        _ = assessment.documents
    assert review.call_count == identify.call_count == 3

    assert assessment.respond_to_clarification("unknown") == ()
    assert assessment.variant_status == "unknown"
    assert assessment.model == "X100"
    assert [result.candidate for result in assessment.documents] == candidates[:3]
    search.assert_called_once()
    assert review.call_count == identify.call_count == 3


def test_unknown_resumes_query_cursor_and_keeps_later_variant_evidence(collection):
    candidates, search, review, identify = collection
    search.side_effect = [candidates[:6], candidates[6:], [], []]
    absent = DocumentIdentity("not_confirmed", "Not enough evidence.", [])
    identify.side_effect = [
        _match_with_variants("X100-A", "x100 / a", "X-100"),
        absent, absent, absent, absent, _match_with_variants("X100-B"), MATCH,
    ]
    assessment = run.AssessmentWorkflow("Acme", "X100")

    assert [option.name for option in assessment.advance()] == ["X100-A"]
    assert review.call_count == 1
    assert assessment.respond_to_clarification("unknown") == ()

    assert [result.candidate for result in assessment.documents] == [
        candidates[0], candidates[6], candidates[7],
    ]
    assert [variant.name for variant in assessment.variants] == ["X100-A", "X100-B"]
    assert [document.candidate for document, _ in assessment.variant_sources] == [
        candidates[0], candidates[6],
    ]
    assert [entry.args[0] for entry in review.call_args_list] == [
        candidate.document_url for candidate in [*candidates[:5], *candidates[6:]]
    ]
    assert search.call_count == 2
    assert identify.call_args_list == [call("Acme", "X100", PAGES)] * 7


def test_model_update_reevaluates_prior_matches_and_uncertain_documents_then_restarts(collection):
    candidates, search, review, identify = collection
    search.side_effect = [[], candidates[:5], [*candidates[:4], *candidates[5:]], [], [], []]
    variant = DocumentVariant("X100-A", MATCH.evidence)
    absent = DocumentIdentity("not_confirmed", "Not enough evidence.", [], (variant,))
    mismatch = DocumentIdentity("mismatch", "Other model.", MATCH.evidence, (variant,))
    identify.side_effect = [
        mismatch, absent, MATCH, _match_with_variants("X100-A"),
        MATCH, absent, MATCH, MATCH,
    ]
    assessment = run.AssessmentWorkflow("Acme", "X100")

    assert assessment.advance() == (variant,)
    assert identify.call_count == 4
    for model, error in (("  ", "This field is required"), ("x/100", "more specific model")):
        with pytest.raises(ValueError, match=error):
            assessment.respond_to_clarification("other", model)
        assert assessment.model == "X100"
        assert assessment.variant_status == "not_specified"
        assert assessment.pending_variants == (variant,)
        assert identify.call_count == 4

    assert assessment.respond_to_clarification("detected", "X100-A") == ()
    assert assessment.variant_status == "specified"
    assert assessment.model == "X100-A"
    assert [document.candidate for document in assessment.documents] == [
        candidates[1], candidates[3], candidates[5],
    ]
    assert identify.call_args_list == [
        *([call("Acme", "X100", PAGES)] * 4),
        *([call("Acme", "X100-A", PAGES)] * 4),
    ]
    assert search.call_args_list[-1] == call(run.build_document_queries("Acme", "X100-A")[0], "X100-A")
    assert review.call_args_list == [
        call(candidate.document_url, candidate.source_url) for candidate in [*candidates[:4], candidates[5]]
    ]


def test_successive_refinements_reject_all_previously_accepted_names(collection):
    candidates, search, review, identify = collection
    search.return_value = [candidates[0]]
    identify.side_effect = [
        _match_with_variants("X100-A"),
        _match_with_variants("X100", "X100-A1"),
        _match_with_variants("x / 100", "X100-A", "X100-A1", "X100-A1B"),
    ]
    assessment = run.AssessmentWorkflow("Acme", "X100")

    assert [option.name for option in assessment.advance()] == ["X100-A"]
    assert [option.name for option in assessment.respond_to_clarification("detected", "X100-A")] == ["X100-A1"]
    pending = assessment.respond_to_clarification("other", "X100-A1")
    assert [option.name for option in pending] == ["X100-A1B"]
    for choice in ("other", "detected"):
        for model in ("X100", "x100 / a", "X 100-A1"):
            with pytest.raises(ValueError) as error:
                assessment.respond_to_clarification(choice, model)
            assert str(error.value) == "Please enter a more specific model or version, or select “I don't know”."
            assert assessment.model == "X100-A1"
            assert assessment.variant_status == "specified"
            assert assessment.pending_variants == pending
    search.assert_called_once()
    review.assert_called_once()
    assert identify.call_count == 3


@pytest.mark.parametrize(("choice", "third_match"), [
    pytest.param("other", MATCH, id="manual-model"),
    pytest.param("detected", _match_with_variants("X100-A1"), id="new-clarification"),
])
def test_collection_stops_at_three_revalidated_matches_without_new_search(collection, choice, third_match):
    candidates, search, review, identify = collection
    search.return_value = candidates[:5]
    absent = DocumentIdentity("not_confirmed", "Not enough evidence.", [])
    identify.side_effect = [absent] * 4 + [
        _match_with_variants("X100-A"), MATCH, MATCH, third_match,
    ]
    assessment = run.AssessmentWorkflow("Acme", "X100")

    assert [option.name for option in assessment.advance()] == ["X100-A"]
    pending = assessment.respond_to_clarification(choice, "X100-A")
    if third_match.variants:
        assert [option.name for option in pending] == ["X100-A1"]
        assert not assessment.complete
        assert assessment.respond_to_clarification("unknown") == ()
    else:
        assert not pending

    assert assessment.complete
    assert [document.candidate for document in assessment.documents] == candidates[:3]
    search.assert_called_once()
    assert review.call_count == 5
    assert identify.call_args_list[5:] == [call("Acme", "X100-A", PAGES)] * 3


def test_older_cached_match_does_not_override_latest_reevaluation_eligibility(collection):
    candidates, search, review, _ = collection
    search.side_effect = [candidates[:3], [], [], [], []]
    documents = DocumentCollection("Acme", "X100", run.build_document_queries, search)
    for candidate in candidates[:3]:
        record = documents.next_candidate()
        assert record.candidate == candidate
        documents.record_legal_review(record, review.return_value)
        documents.record_identity(record, MATCH)

    documents.change_model("X100-A")
    for outcome in (
        DocumentIdentity("mismatch", "Other model.", MATCH.evidence),
        None,
        DocumentIdentity("not_confirmed", "Not enough evidence.", []),
    ):
        record = documents.next_candidate()
        assert record.identities["X100"] == MATCH
        documents.record_identity(record, outcome)

    documents.change_model("X100")
    eligible = documents.next_candidate()
    assert eligible.candidate == candidates[2]
    assert eligible.identities["X100"] == MATCH
    documents.record_identity(eligible, eligible.identities["X100"])
    assert documents.next_candidate() is None
    assert [document.candidate for document in documents.matches] == [candidates[2]]


@pytest.fixture
def target_specific_legal_sources(monkeypatch):
    alternate_source = f"{PRIMARY}?region=other"
    restricted_url = f"{DOWNLOAD_URL.rsplit('=', 1)[0]}=2"
    allowed_notice = "Commercial downloading and AI analysis of edition 1 are permitted."
    restricted_notice = "Commercial downloading and AI analysis of edition 2 are prohibited."
    alternate_notice = "Commercial downloading and AI analysis of edition 1 are prohibited here."
    manual = "Acme X100 manual. X100-A is a documented manufacturing configuration."
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((50, 50), manual)
        pdf_bytes = pdf.tobytes()
    trace = Mock()
    search = Mock()
    monkeypatch.setattr(document_search, "search_exa", search)

    def send(_adapter, request, **kwargs):
        response = requests.Response()
        response.url = request.url
        response.status_code = 200
        response._content_consumed = True
        if request.url in (PRIMARY, alternate_source):
            trace.page(request.url)
            notice = alternate_notice if request.url == alternate_source else f"{allowed_notice}</p><p>{restricted_notice}"
            response.headers["Content-Type"] = "text/html"
            response._content = (
                f'<a href="{DOWNLOAD_URL}">X100 edition 1</a>'
                f'<a href="{restricted_url}">X100 edition 2</a><p>{notice}</p>'
            ).encode()
        else:
            assert request.url == DOWNLOAD_URL
            trace.download(request.url)
            response.headers["Content-Type"] = "application/pdf"
            response._content = pdf_bytes
        return response

    def reply(value):
        return {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]},
        ]}

    def review(payload):
        if isinstance(payload["input"], list):
            context = json.loads(payload["input"][0]["content"])
            source, target = context["primary"]["url"], context["target_document"]
            trace.web(source, target)
            prohibition = (
                alternate_notice if source == alternate_source else
                restricted_notice if target == restricted_url else None
            )
        else:
            pdf_data = json.loads(payload["input"])["pdf"]
            trace.internal(pdf_data["url"])
            assert pdf_data["pages"][0]["text"].strip() == manual
            prohibition = None
        operations = []
        for operation in OPERATIONS:
            blocked = prohibition and operation in ("DOWNLOAD", "AI_PROCESSING")
            operations.append({
                "operation": operation, "status": "RESTRICTED" if blocked else "ALLOWED",
                "explanation": "Apply the notice for the requested PDF.",
                "evidence": [{"quote": prohibition, "source_url": source}] if blocked else [],
            })
        return reply({"operations": operations})

    def identify(payload):
        data = json.loads(payload["input"])
        trace.identity(data["model"])
        quote = {"page": 1, "quote": manual}
        return reply({
            "status": "match", "reason": "Applicable manual.", "evidence": [quote],
            "variants": [{"name": "X100-A", "evidence": [quote]}] if data["model"] == "X100" else [],
        })

    monkeypatch.setattr(PublicHttpsAdapter, "send", send)
    monkeypatch.setattr(interpreter, "create_response", review)
    monkeypatch.setattr(document_identity, "create_response", identify)
    return trace, search, restricted_url, alternate_source


@pytest.mark.parametrize("restricted_first", [False, True])
def test_web_review_caches_each_pdf_separately_and_reuses_source_html(
    target_specific_legal_sources, restricted_first,
):
    trace, search, restricted_url, _ = target_specific_legal_sources
    order = [restricted_url, DOWNLOAD_URL] if restricted_first else [DOWNLOAD_URL, restricted_url]
    search.return_value = [{"url": url} for url in [*order, PRIMARY]]
    assessment = run.AssessmentWorkflow("Acme", "X100-A")

    assert assessment.advance() == ()

    assert assessment.complete
    assert [document.candidate.document_url for document in assessment.documents] == [DOWNLOAD_URL]
    assert trace.web.call_args_list == [call(PRIMARY, url) for url in order]
    trace.page.assert_called_once_with(PRIMARY)
    trace.download.assert_called_once_with(DOWNLOAD_URL)
    trace.internal.assert_called_once_with(DOWNLOAD_URL)
    trace.identity.assert_called_once_with("X100-A")


def test_web_review_reuses_only_same_normalized_source_and_prepared_pdf(target_specific_legal_sources):
    trace, _, _, alternate_source = target_specific_legal_sources
    with run.cache_web_requests(), run._cache_web_reviews({}):
        first = run.run_legal_review(DOCUMENT, PRIMARY)
        repeated = run.run_legal_review(DOWNLOAD_URL, PRIMARY + "#manuals")
        separate = run.run_legal_review(DOWNLOAD_URL, alternate_source)

    assert first.decision == repeated.decision == "authorized"
    assert repeated.web_review is first.web_review
    assert separate.decision == "restricted"
    assert separate.web_review is not first.web_review
    assert trace.web.call_args_list == [call(PRIMARY, DOWNLOAD_URL), call(alternate_source, DOWNLOAD_URL)]
    assert trace.page.call_args_list == [call(PRIMARY), call(alternate_source)]
    assert trace.download.call_args_list == [call(DOWNLOAD_URL)] * 2
    assert trace.internal.call_args_list == [call(DOWNLOAD_URL)] * 2


def test_web_review_stays_document_specific_across_clarifications_and_assessments(
    target_specific_legal_sources, identity_count, extraction_stage,
):
    trace, search, restricted_url, _ = target_specific_legal_sources
    search.return_value = [{"url": url} for url in [DOWNLOAD_URL, restricted_url, PRIMARY]]
    first = run.AssessmentWorkflow("Acme", "X100")
    second = run.AssessmentWorkflow("Acme", "X100")

    for assessment in (first, second):
        assert [variant.name for variant in assessment.advance()] == ["X100-A"]
        assert assessment.extraction_status == "pending"
    extraction_stage.assert_not_called()
    assert trace.web.call_args_list == [call(PRIMARY, DOWNLOAD_URL)] * 2

    assert first.respond_to_clarification("detected", "X100-A") == ()
    assert second.respond_to_clarification("unknown") == ()

    for assessment in (first, second):
        assert assessment.complete
        assert [document.candidate.document_url for document in assessment.documents] == [DOWNLOAD_URL]
    assert trace.web.call_args_list == [
        call(PRIMARY, DOWNLOAD_URL), call(PRIMARY, DOWNLOAD_URL),
        call(PRIMARY, restricted_url), call(PRIMARY, restricted_url),
    ]
    assert trace.page.call_args_list == [call(PRIMARY)] * 2
    assert trace.download.call_args_list == [call(DOWNLOAD_URL)] * 2
    assert trace.internal.call_args_list == [call(DOWNLOAD_URL)] * 2
    assert trace.identity.call_args_list == [call("X100"), call("X100"), call("X100-A")]
    assert identity_count.call_count == 3
    assert extraction_stage.call_args_list == [
        call("Acme", "X100-A", "specified", first.documents),
        call("Acme", "X100", "unknown", second.documents),
    ]


def test_identity_count_failure_is_not_a_mismatch_or_an_extraction_failure(
    monkeypatch, phases, identity_count, extraction_stage, caplog,
):
    candidate = DocumentCandidate(DOWNLOAD_URL, PRIMARY, "observed_link")
    monkeypatch.setattr(run, "search_documents", Mock(side_effect=[[candidate], [], [], []]))
    phases.internal.return_value = PdfReview("authorized", [], pages=PAGES)
    identity_count.side_effect = SafeWorkerError("Counter unavailable.")
    generate = Mock()
    monkeypatch.setattr(document_identity, "create_response", generate)

    assessment = finish_assessment()

    assert assessment.documents == ()
    assert assessment.extraction_status == "skipped"
    assert assessment.extraction_error is None
    assert assessment.identity_failures == ((candidate, "Counter unavailable."),)
    assert "Document identification failed: Counter unavailable." in caplog.text
    identity_count.assert_called_once()
    generate.assert_not_called()
    extraction_stage.assert_not_called()


@pytest.mark.parametrize("error", [
    TimeoutError("deadline exceeded"),
    UnusableExtractionError([ValidationDiagnostic("requirements[0]", "Quote is not literal", {})]),
])
def test_workflow_retains_partial_search_and_does_not_retry_failed_extraction(
    monkeypatch, phases, extraction_stage, error,
):
    candidate = DocumentCandidate(DOWNLOAD_URL, PRIMARY, "observed_link")
    monkeypatch.setattr(run, "search_documents", Mock(side_effect=[[candidate], RuntimeError(), [], []]))
    phases.internal.return_value = PdfReview("authorized", [], pages=PAGES)
    monkeypatch.setattr(run, "identify_document", Mock(return_value=MATCH))
    extraction_stage.side_effect = error

    assessment = finish_assessment()

    assert assessment.search_status == "partial"
    assert len(assessment.documents) == 1
    assert assessment.extraction_status == "technical_error"
    assert assessment.extraction_result is None
    assert assessment.extraction_error == str(error)
    assert assessment.extraction_diagnostics == getattr(error, "diagnostics", ())
    assert assessment.advance() == ()
    extraction_stage.assert_called_once()


def test_identity_failure_history_does_not_leak_into_another_model_round():
    candidate = DocumentCandidate(DOWNLOAD_URL, PRIMARY, "observed_link")
    documents = DocumentCollection("Acme", "X100", run.build_document_queries, lambda *_: [candidate])
    record = documents.next_candidate()
    documents.record_legal_review(record, run.LegalReviewResult("authorized", WebReview("authorized", [], {})))
    assert documents.record_identity(record, None, failure="Counter unavailable.") is None
    assert documents.identity_failures == ((candidate, "Counter unavailable."),)

    documents.change_model("X100-A")
    assert documents.identity_failures == ()
    for status in ("mismatch", "not_confirmed"):
        assert documents.record_identity(record, DocumentIdentity(status, "Evidence reviewed.", [])) is None
        assert documents.identity_failures == ()


def test_workflow_runs_real_extraction_only_for_authorized_match(monkeypatch, identity_count, form):
    denied_url = "https://publisher.example/denied.pdf"
    candidates = [DocumentCandidate(url, PRIMARY, "observed_link") for url in (denied_url, DOWNLOAD_URL)]
    monkeypatch.setattr(run, "search_documents", Mock(side_effect=[candidates, [], [], []]))
    with pymupdf.open() as pdf:
        pdf.new_page()
        document = pdf.tobytes()

    def legal(url, _source):
        web = WebReview("internal_review_required", None, {})
        if url == denied_url:
            operations = [{"operation": operation, "status": "RESTRICTED" if operation == "AI_PROCESSING" else "ALLOWED"}
                          for operation in OPERATIONS]
            return run.LegalReviewResult("restricted", web, pdf_review=PdfReview("restricted", operations))
        return run.LegalReviewResult(
            "authorized", web, pdf_review=PdfReview("authorized", pages=PAGES), pdf=document, document_url=url,
        )

    monkeypatch.setattr(run, "run_legal_review", legal)
    monkeypatch.setattr(run, "extract_technical_requirements", extraction.extract_technical_requirements)
    counter = Mock(return_value=100)
    monkeypatch.setattr(extraction, "count_input_tokens", counter)
    identity = {"status": "match", "reason": MATCH.reason, "evidence": MATCH.evidence, "variants": []}
    unknown = {"value": "unknown", "evidence": []}
    assessment_payload = {
        "equipment": {"type": unknown, "description": unknown}, "requirements": [], "sources": [],
    }

    def reply(content):
        return {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(content)}]},
        ]}

    identify = Mock(return_value=reply(identity))
    generate = Mock(return_value=reply(assessment_payload))
    monkeypatch.setattr(document_identity, "create_response", identify)
    monkeypatch.setattr(extraction, "run_timed", generate)

    report = Mock()
    monkeypatch.setattr(run, "generate_report", report)
    assessment = run.AssessmentWorkflow(_initial_input(form))
    assert assessment.advance() == ()

    assert assessment.complete and assessment.outcome == "Unable to assess"
    report.assert_not_called()
    assert assessment.extraction_status == "completed"
    assert assessment.extraction_error is None
    assert assessment.extraction_result.document_urls == (("doc_1", DOWNLOAD_URL),)
    assert all(item.value == "unknown" for item in assessment.extraction_result.requirements)
    assert [doc.candidate.document_url for doc in assessment.documents] == [DOWNLOAD_URL]
    identity_count.assert_called_once_with(identify.call_args.args[0])
    payload = generate.call_args.args[2]
    counter.assert_called_once_with(payload)
    generate.assert_called_once()
    assert json.loads(payload["input"])["documents"] == [
        {"document_id": "doc_1", "pages": [{"page": 1, "text": "X100 Manual"}]},
    ]


@pytest.fixture
def lifecycle(tmp_path):
    clock = Mock(return_value=100.0)
    root = tmp_path / "evaluations"
    manager = EvaluationLifecycle(root, clock=clock)
    try:
        yield manager, clock, root
    finally:
        manager.close()


def _wait_for(check):
    deadline = monotonic() + 15
    while monotonic() < deadline:
        result = check()
        if result:
            return result
        sleep(0.01)
    pytest.fail("The evaluation did not reach the expected condition.")


def _wait_state(manager, session, evaluation, state):
    def matching():
        snapshot = manager.snapshot(session, evaluation)
        return snapshot if snapshot.state == state else None

    return _wait_for(matching)


def test_lifecycle_observes_five_stages_and_cleans_document_files_after_reporting(
    lifecycle, form, integrated_backend,
):
    manager, _, root = lifecycle
    services = integrated_backend
    ready = Event()
    observed = []
    initial = _initial_input(form)
    session = "owner"
    original_search = list(services.search.side_effect)

    def track(stage, operation):
        def run_operation(*args, **kwargs):
            assert ready.wait(15)
            observed.append(manager.snapshot(session, evaluation.id).stage)
            if stage == "extraction":
                document, = args[3]
                assert document.legal_review.pdf is None
                assert document.legal_review.pdf_path.parent == workspace
                assert document.legal_review.read_pdf() == PDF
            return operation(*args, **kwargs)

        return run_operation

    searches = iter(original_search)
    services.search.side_effect = track("collection", lambda *_: next(searches))
    for service, stage in ((services.extract, "extraction"), (services.environment, "environment"),
                           (services.assess, "compatibility"), (services.report, "reporting")):
        operation = service.side_effect
        if stage == "extraction":
            result = service.return_value
            operation = lambda *args: result
        service.side_effect = track(stage, operation)

    evaluation = manager.start(session, initial)
    workspace = root / f"assessment-{evaluation.id}"
    ready.set()
    completed = _wait_state(manager, session, evaluation.id, "completed")

    stages = list(dict.fromkeys(observed))
    assert stages == ["collection", "extraction", "environment", "compatibility", "reporting"]
    assert completed.report is not None
    assert not workspace.exists()
    with pytest.raises(RuntimeError, match="not available for review"):
        manager.review(session, evaluation.id)


def test_lifecycle_clarification_is_session_bound_and_consumed_once(lifecycle, form, integrated_backend):
    manager, _, _ = lifecycle
    services = integrated_backend
    services.identity.return_value = _match_with_variants("X100-A")
    evaluation = manager.start("owner", _initial_input(form))
    paused = _wait_state(manager, "owner", evaluation.id, "awaiting_clarification")
    assert paused.model_options == ("X100-A",)
    assert paused.clarification_id
    with pytest.raises(KeyError):
        manager.answer("other", evaluation.id, paused.clarification_id, "unknown")
    with pytest.raises(RuntimeError, match="active evaluation"):
        manager.start("owner", _initial_input(form))
    with pytest.raises(ValueError):
        manager.answer("owner", evaluation.id, paused.clarification_id, "detected", "not offered")
    assert manager.snapshot("owner", evaluation.id) == paused
    barrier = Barrier(2)

    def answer():
        barrier.wait(timeout=15)
        try:
            return manager.answer("owner", evaluation.id, paused.clarification_id, "unknown").state
        except RuntimeError:
            return "duplicate"

    with ThreadPoolExecutor(2) as pool:
        replies = [pool.submit(answer) for _ in range(2)]
        assert sorted(reply.result(timeout=15) for reply in replies) == ["duplicate", "running"]
    completed = _wait_state(manager, "owner", evaluation.id, "completed")
    assert completed.clarification_id is None and completed.report.model == "X100"
    services.extract.assert_called_once()


@pytest.mark.parametrize("stop", ["cancel", "abandon"])
def test_lifecycle_stops_after_inflight_extraction_and_cleans_safely(lifecycle, form, integrated_backend, stop):
    manager, clock, root = lifecycle
    services = integrated_backend
    entered, release = Event(), Event()
    initial = _initial_input(form)

    def blocked_extract(*args):
        entered.set()
        assert release.wait(15)
        assert args[3][0].legal_review.read_pdf() == PDF
        return services.extract.return_value

    services.extract.side_effect = blocked_extract
    evaluation = manager.start("owner", initial)
    workspace = root / f"assessment-{evaluation.id}"
    try:
        assert entered.wait(15)
        assert list(workspace.glob("*.pdf"))
        clock.return_value += 7200
        manager.expire()
        assert manager.snapshot("owner", evaluation.id).state == "running"
        with pytest.raises(KeyError):
            manager.snapshot("other", evaluation.id)
        stopped = (manager.cancel("owner", evaluation.id, attempt_id=evaluation.attempt_id)
                   if stop == "cancel" else manager.abandon("owner", evaluation.id))
        assert stopped.state == ("cancelled" if stop == "cancel" else "abandoned")
        assert workspace.exists()
        with pytest.raises(RuntimeError, match="active evaluation"):
            manager.start("owner", initial)
    finally:
        release.set()
    _wait_for(lambda: not workspace.exists())
    services.environment.assert_not_called()
    services.report.assert_not_called()
    if stop == "cancel":
        assert manager.review("owner", evaluation.id) == initial.original_form
    else:
        with pytest.raises(KeyError):
            manager.snapshot("owner", evaluation.id)


def test_lifecycle_discards_late_report_and_does_not_affect_another_session(lifecycle, form, integrated_backend):
    manager, _, root = lifecycle
    services = integrated_backend
    entered, release = Event(), Event()
    candidate = next(services.search.side_effect)[0]
    services.search.side_effect = lambda *_: [candidate]
    original_report = services.report.side_effect

    def late_report(data, date):
        report = original_report(data, date)
        if data.model == "X100":
            entered.set()
            assert release.wait(15)
        return report

    services.report.side_effect = late_report
    one = manager.start("one", _initial_input(form))
    two = manager.start("two", replace(_initial_input(form), model="X200"))
    first_path = root / f"assessment-{one.id}"
    try:
        assert entered.wait(15)
        manager.cancel("one", one.id, attempt_id=one.attempt_id)
        completed = _wait_state(manager, "two", two.id, "completed")
        assert completed.report.model == "X200"
        assert first_path.exists()
    finally:
        release.set()
    _wait_for(lambda: not first_path.exists())
    assert manager.snapshot("one", one.id).report is None
    assert manager.snapshot("two", two.id).report is completed.report


def test_lifecycle_cancelled_clarification_discards_documents_but_keeps_form(lifecycle, form, integrated_backend):
    manager, _, root = lifecycle
    integrated_backend.identity.return_value = _match_with_variants("X100-A")
    initial = _initial_input(form)
    evaluation = manager.start("owner", initial)
    paused = _wait_state(manager, "owner", evaluation.id, "awaiting_clarification")
    workspace = root / f"assessment-{evaluation.id}"
    assert list(workspace.glob("*.pdf"))

    cancelled = manager.cancel("owner", evaluation.id, attempt_id=evaluation.attempt_id)

    assert cancelled.state == "cancelled" and cancelled.clarification_id is None
    assert manager.review("owner", evaluation.id) == initial.original_form
    assert not workspace.exists()
    with pytest.raises(RuntimeError, match="no longer pending"):
        manager.answer("owner", evaluation.id, paused.clarification_id, "unknown")
    integrated_backend.extract.assert_not_called()


def test_lifecycle_cancellation_prevents_report_provider_retry(lifecycle, form, integrated_backend):
    manager, _, root = lifecycle
    entered, release = Event(), Event()

    def failed_request(_request):
        entered.set()
        assert release.wait(15)
        raise RuntimeError("The first request failed.")

    integrated_backend.write.side_effect = failed_request
    evaluation = manager.start("owner", _initial_input(form))
    try:
        assert entered.wait(15)
        assert manager.cancel("owner", evaluation.id, attempt_id=evaluation.attempt_id).state == "cancelled"
    finally:
        release.set()
    workspace = root / f"assessment-{evaluation.id}"
    _wait_for(lambda: not workspace.exists())
    integrated_backend.write.assert_called_once()
    assert manager.snapshot("owner", evaluation.id).report is None


@pytest.mark.parametrize(("state", "lifetime"), [
    ("awaiting_clarification", 1800), ("failed", 1800), ("unable_to_assess", 1800), ("completed", 3600),
])
def test_lifecycle_expiration_counts_only_explicit_activity(lifecycle, form, integrated_backend, state, lifetime):
    manager, clock, root = lifecycle
    services = integrated_backend
    if state == "awaiting_clarification":
        services.identity.return_value = _match_with_variants("X100-A")
    elif state == "failed":
        services.write.side_effect = RuntimeError("Report wording failed.")
    elif state == "unable_to_assess":
        services.search.side_effect = [[], [], [], []]
    evaluation = manager.start("owner", _initial_input(form))
    snapshot = _wait_state(manager, "owner", evaluation.id, state)
    workspace = root / f"assessment-{evaluation.id}"
    assert workspace.exists() == (state in ("awaiting_clarification", "failed"))

    clock.return_value += lifetime - 1
    if state in ("failed", "unable_to_assess"):
        assert manager.review("owner", evaluation.id) == _initial_input(form).original_form
    else:
        assert manager.touch("owner", evaluation.id) == snapshot
    clock.return_value += lifetime - 1
    assert manager.snapshot("owner", evaluation.id) == snapshot
    clock.return_value += 1
    manager.expire()
    with pytest.raises(KeyError):
        manager.snapshot("owner", evaluation.id)
    assert not workspace.exists()


def test_server_startup_cleans_only_managed_residual_workspaces(tmp_path):
    from backend.app import start_backend

    residual = tmp_path / ("assessment-" + "0" * 32)
    residual.mkdir()
    (residual / "old.pdf").write_bytes(PDF)
    unrelated = tmp_path / "keep"
    unrelated.mkdir()
    manager = start_backend(tmp_path)
    try:
        assert not residual.exists()
        assert unrelated.is_dir()
    finally:
        manager.close()


@pytest.mark.parametrize(("stage", "calls"), [
    ("extract", (2, 1, 1, 1)),
    ("environment", (1, 2, 1, 1)),
    ("assess", (1, 1, 2, 1)),
    ("report", (1, 1, 1, 2)),
])
def test_try_again_replays_only_failed_stage_and_dependents(lifecycle, form, integrated_backend, stage, calls):
    manager, _, _ = lifecycle
    services = integrated_backend
    operation = getattr(services, stage)
    original = operation.side_effect

    def fail_once(*args):
        if operation.call_count == 1:
            raise RuntimeError("Simulated failure")
        return original(*args) if original is not None else operation.return_value

    operation.side_effect = fail_once
    initial = _initial_input(form)
    entry = manager.start("owner", initial)
    failed = _wait_state(manager, "owner", entry.id, "failed")
    assert manager.review("owner", entry.id) == initial.original_form
    submitted = replace(initial, local_date=initial.local_date.replace(day=2), utc_date=initial.local_date)
    if stage == "report":
        restarted = manager.start("owner", submitted, attempt_id=failed.attempt_id)
    else:
        restarted = manager.retry("owner", entry.id, submitted, attempt_id=failed.attempt_id)
    assert restarted.id == entry.id and restarted.attempt_id != failed.attempt_id
    completed = _wait_state(manager, "owner", entry.id, "completed")
    assert completed.report.assessment_date == initial.local_date
    assert services.environment.call_args.args[1] == initial.utc_date
    assert tuple(getattr(services, name).call_count for name in ("extract", "environment", "assess", "report")) == calls
    assert services.search.call_count == 4
    services.legal.assert_called_once()
    services.identity.assert_called_once()
    assert manager.retry("owner", entry.id).report is completed.report
    assert services.report.call_count == calls[-1]


def test_retry_collection_replays_only_failed_queries_and_candidate_operations(lifecycle, form, integrated_backend):
    manager, _, _ = lifecycle
    services = integrated_backend
    first = DocumentCandidate("https://publisher.example/first.pdf", PRIMARY, "observed_link")
    second = DocumentCandidate("https://publisher.example/second.pdf", PRIMARY, "observed_link")
    services.search.side_effect = [[], RuntimeError("Unavailable query"), [first, second], [], []]
    authorized = services.legal.return_value
    unavailable = run.LegalReviewResult("technical_unavailable", WebReview("technical_unavailable", None, {}))
    services.legal.side_effect = [authorized, unavailable, authorized]
    services.identity.side_effect = [RuntimeError("Identity unavailable"), MATCH, MATCH]
    entry = manager.start("owner", _initial_input(form))
    failed = _wait_state(manager, "owner", entry.id, "failed")
    assert failed.stage == "collection"
    initial_calls = list(services.search.call_args_list)

    manager.retry("owner", entry.id, attempt_id=failed.attempt_id)
    _wait_state(manager, "owner", entry.id, "completed")

    assert services.search.call_args_list == [*initial_calls, initial_calls[1]]
    assert [args.args[0] for args in services.legal.call_args_list] == [
        first.document_url, second.document_url, second.document_url,
    ]
    assert services.identity.call_count == 3
    assert len(services.extract.call_args.args[3]) == 2
    assert not services.assess.call_args.args[0].document_collection_incomplete_due_to_error


def test_retry_legal_reuses_saved_pdf_and_pages_then_releases_workspace(
    lifecycle, form, integrated_backend, monkeypatch,
):
    manager, _, root = lifecycle
    services = integrated_backend
    monkeypatch.setattr(run, "run_legal_review", run_legal_review_original)
    web = Mock(return_value=WebReview("internal_review_required", assessment_rows(), {}))
    download = Mock(return_value=PageResponse(DOWNLOAD_URL, pdf=PDF))
    pages = Mock(return_value=PAGES)
    legal_output = {"operations": assessment_rows()}
    generate = Mock(side_effect=[RuntimeError("PDF generation failed"), {
        "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(legal_output)}]},
        ],
    }])
    monkeypatch.setattr(run, "interpret_web_review", web)
    monkeypatch.setattr(run, "download_pdf", download)
    monkeypatch.setattr(interpreter, "extract_pdf_pages", pages)
    monkeypatch.setattr(interpreter, "create_response", generate)

    entry = manager.start("owner", _initial_input(form))
    failed = _wait_state(manager, "owner", entry.id, "failed")
    workspace = root / f"assessment-{entry.id}"
    pending_path, = workspace.glob("*.pdf")
    assert pending_path.read_bytes() == PDF
    services.identity.assert_not_called()
    manager.retry("owner", entry.id, attempt_id=failed.attempt_id)
    _wait_state(manager, "owner", entry.id, "completed")
    web.assert_called_once()
    download.assert_called_once()
    pages.assert_called_once()
    assert generate.call_count == 2
    services.identity.assert_called_once()
    document, = services.extract.call_args.args[3]
    assert document.legal_review.pdf_path == pending_path
    assert document.legal_review.pdf is None
    assert not workspace.exists()


def test_retry_collection_changes_extraction_input_but_keeps_independent_environment(
    lifecycle, form, integrated_backend,
):
    manager, _, _ = lifecycle
    services = integrated_backend
    first = DocumentCandidate("https://publisher.example/first.pdf", PRIMARY, "observed_link")
    second = DocumentCandidate("https://publisher.example/second.pdf", PRIMARY, "observed_link")
    services.search.side_effect = [[first, second], [], [], []]
    services.identity.side_effect = [MATCH, RuntimeError("Identity unavailable"), MATCH]
    valid = services.extract.return_value
    services.extract.side_effect = [replace(valid, requirements=()), valid]
    entry = manager.start("owner", _initial_input(form))
    failed = _wait_state(manager, "owner", entry.id, "failed")

    manager.retry("owner", entry.id, attempt_id=failed.attempt_id)
    _wait_state(manager, "owner", entry.id, "completed")

    assert [len(attempt.args[3]) for attempt in services.extract.call_args_list] == [1, 2]
    assert services.legal.call_count == 2 and services.identity.call_count == 3
    services.environment.assert_called_once()
    assert services.assess.call_count == 2


@pytest.mark.parametrize("change", ["space", "type", "hidden", "location"])
def test_retry_starts_clean_if_exact_form_or_location_changes(lifecycle, form, integrated_backend, change):
    manager, _, root = lifecycle
    services = integrated_backend
    candidate = next(services.search.side_effect)[0]
    services.search.side_effect = lambda *_: [candidate]
    services.extract.side_effect = RuntimeError("Extraction failed")
    location = Location(id=1, name="Bilbao", country_code="ES", country="Spain",
                        latitude=43.26, longitude=-2.93, elevation=19)
    original_form = form | {"frequency": 50}
    initial = prepare_assessment_input(original_form, started_at=STARTED_AT, location=location)
    entry = manager.start("owner", initial)
    failed = _wait_state(manager, "owner", entry.id, "failed")
    if change == "space":
        original_form["model"] = "  A-12 "
    elif change == "type":
        original_form["frequency"] = 50.0
    elif change == "hidden":
        original_form["voltage"] = "Another hidden value"
    else:
        location = location.model_copy(update={"id": 2})
    edited = prepare_assessment_input(original_form, started_at=STARTED_AT, location=location)
    restarted = manager.retry("owner", entry.id, edited, attempt_id=failed.attempt_id)
    assert restarted.id != entry.id
    _wait_state(manager, "owner", restarted.id, "failed")
    assert not (root / f"assessment-{entry.id}").exists()
    assert services.legal.call_count == services.identity.call_count == services.extract.call_count == 2


def test_retry_coalesces_duplicate_requests_and_recovers_after_connection_loss(lifecycle, form, integrated_backend):
    manager, _, _ = lifecycle
    services = integrated_backend
    entered, release = Event(), Event()

    def fail_with_gate(*args):
        if services.report.call_count == 2:
            entered.set()
            assert release.wait(15)
        raise RuntimeError("Simulated reporting failure")

    services.report.side_effect = fail_with_gate
    entry = manager.start("owner", _initial_input(form))
    failed = _wait_state(manager, "owner", entry.id, "failed")
    barrier = Barrier(2)

    def retry():
        barrier.wait(timeout=15)
        return manager.retry("owner", entry.id, attempt_id=failed.attempt_id)

    try:
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(retry) for _ in range(2)]
            first, second = [future.result(timeout=15) for future in futures]
        assert first.attempt_id == second.attempt_id != failed.attempt_id
        assert entered.wait(15)
        assert manager.retry("owner", entry.id).attempt_id == first.attempt_id
    finally:
        release.set()
    next_failure = _wait_state(manager, "owner", entry.id, "failed")
    assert manager.retry("owner", entry.id, attempt_id=failed.attempt_id) == next_failure
    assert services.report.call_count == 2
    services.extract.assert_called_once()


def test_retry_preserves_the_effective_model_and_does_not_repeat_clarification(
    lifecycle, form, integrated_backend,
):
    manager, _, _ = lifecycle
    services = integrated_backend
    candidates = next(services.search.side_effect)
    services.search.side_effect = [candidates, [], [], [], []]
    services.identity.side_effect = [_match_with_variants("X100-A"), MATCH]
    result = services.extract.return_value
    services.extract.side_effect = [RuntimeError("Extraction failed"), result]
    initial = _initial_input(form)
    entry = manager.start("owner", initial)
    paused = _wait_state(manager, "owner", entry.id, "awaiting_clarification")
    manager.answer("owner", entry.id, paused.clarification_id, "detected", "X100-A")
    failed = _wait_state(manager, "owner", entry.id, "failed")

    manager.retry("owner", entry.id, initial, attempt_id=failed.attempt_id)
    completed = _wait_state(manager, "owner", entry.id, "completed")

    assert completed.model_options == () and completed.report.model == "X100-A"
    assert [attempt.args[1] for attempt in services.extract.call_args_list] == ["X100-A", "X100-A"]
    services.legal.assert_called_once()


@pytest.mark.parametrize("reason", ["cancelled", "abandoned", "expired"])
def test_discarded_evaluations_do_not_reuse_results(lifecycle, form, integrated_backend, reason):
    manager, clock, root = lifecycle
    services = integrated_backend
    candidate = next(services.search.side_effect)[0]
    services.search.side_effect = lambda *_: [candidate]
    services.identity.return_value = _match_with_variants("X100-A")
    initial = _initial_input(form)
    entry = manager.start("owner", initial)
    paused = _wait_state(manager, "owner", entry.id, "awaiting_clarification")
    old_workspace = root / f"assessment-{entry.id}"
    assert old_workspace.exists()
    if reason == "cancelled":
        manager.cancel("owner", entry.id, attempt_id=entry.attempt_id)
        restarted = manager.retry("owner", entry.id, initial, attempt_id=paused.attempt_id)
    else:
        if reason == "expired":
            clock.return_value += 1800
            manager.expire()
        else:
            manager.abandon("owner", entry.id)
        with pytest.raises(KeyError):
            manager.retry("owner", entry.id, initial, attempt_id=paused.attempt_id)
        restarted = manager.start("owner", initial)
    assert restarted.id != entry.id and not old_workspace.exists()
    _wait_state(manager, "owner", restarted.id, "awaiting_clarification")
    assert services.legal.call_count == services.identity.call_count == 2


def test_start_replays_once_and_does_not_restart_an_expired_evaluation(lifecycle, form, integrated_backend):
    manager, clock, _ = lifecycle
    initial = _initial_input(form)
    entry = manager.start("owner", initial, start_key="first")
    completed = _wait_state(manager, "owner", entry.id, "completed")

    assert manager.start("owner", initial, start_key="first") == completed
    with pytest.raises(ValueError, match="different data"):
        manager.start("owner", _initial_input(form, frequency="60"), start_key="first")

    clock.return_value += 3600
    with pytest.raises(KeyError):
        manager.start("owner", initial, start_key="first")
    with pytest.raises(KeyError):
        manager.start("owner", initial, start_key="stale", attempt_id=completed.attempt_id)
    integrated_backend.report.assert_called_once()


def test_stale_cancel_does_not_stop_a_new_attempt(lifecycle, form, integrated_backend):
    manager, _, _ = lifecycle
    started, release = Event(), Event()
    report = integrated_backend.report.side_effect

    def report_on_retry(*args):
        if integrated_backend.report.call_count == 1:
            raise RuntimeError("Report wording failed")
        started.set()
        assert release.wait(15)
        return report(*args)

    integrated_backend.report.side_effect = report_on_retry
    entry = manager.start("owner", _initial_input(form))
    failed = _wait_state(manager, "owner", entry.id, "failed")
    retried = manager.retry("owner", entry.id, attempt_id=failed.attempt_id)
    try:
        assert started.wait(15)
        result = manager.cancel("owner", entry.id, attempt_id=failed.attempt_id)
        assert result.state == "running" and result.attempt_id == retried.attempt_id
    finally:
        release.set()
    _wait_state(manager, "owner", entry.id, "completed")


def test_review_restores_confirmed_location_and_resumes_same_evaluation(lifecycle, form, integrated_backend):
    manager, _, _ = lifecycle
    location = Location(id=1, name="Bilbao", country_code="ES", country="Spain",
                        latitude=43.26, longitude=-2.93, elevation=19)
    initial = _initial_input(form, location=location)
    integrated_backend.archive.side_effect = OpenMeteoError("Archive unavailable")
    report = integrated_backend.report.side_effect

    def report_on_retry(*args):
        if integrated_backend.report.call_count == 1:
            raise RuntimeError("Report wording failed")
        return report(*args)

    integrated_backend.report.side_effect = report_on_retry
    entry = manager.start("owner", initial)
    failed = _wait_state(manager, "owner", entry.id, "failed")
    raw, confirmed_location = manager.review_details("owner", entry.id)
    assert raw == initial.original_form and confirmed_location == location
    submitted = prepare_assessment_input(raw, started_at=STARTED_AT, location=confirmed_location)
    current = manager.start("owner", submitted, attempt_id=failed.attempt_id, start_key="review")
    assert current.id == entry.id
    _wait_state(manager, "owner", entry.id, "completed")
    integrated_backend.environment.assert_called_once()
    integrated_backend.extract.assert_called_once()


def test_retry_recovers_a_legal_failure_seen_again_after_model_clarification(
    lifecycle, form, integrated_backend,
):
    manager, _, _ = lifecycle
    services = integrated_backend
    failed_candidate = DocumentCandidate("https://publisher.example/failed.pdf", PRIMARY, "observed_link")
    variant_candidate = next(services.search.side_effect)[0]
    services.search.side_effect = [[failed_candidate, variant_candidate], [failed_candidate], [], [], []]
    authorized = services.legal.return_value
    unavailable = run.LegalReviewResult("technical_unavailable", WebReview("technical_unavailable", None, {}))
    services.legal.side_effect = [unavailable, authorized, authorized]
    services.identity.side_effect = [
        _match_with_variants("X100-A"), DocumentIdentity("mismatch", "Different model.", []), MATCH,
    ]
    entry = manager.start("owner", _initial_input(form))
    paused = _wait_state(manager, "owner", entry.id, "awaiting_clarification")
    manager.answer("owner", entry.id, paused.clarification_id, "detected", "X100-A")
    failed = _wait_state(manager, "owner", entry.id, "failed")
    assert services.legal.call_count == 2

    manager.retry("owner", entry.id, attempt_id=failed.attempt_id)
    completed = _wait_state(manager, "owner", entry.id, "completed")
    assert completed.report.model == "X100-A"
    assert services.legal.call_args.args[0] == failed_candidate.document_url
    assert services.legal.call_count == 3 and services.search.call_count == 5


def test_temporary_directory_is_protected_during_shutdown(tmp_path, form, integrated_backend):
    root = tmp_path / "work"
    manager = EvaluationLifecycle(root)
    entered, release = Event(), Event()
    original = integrated_backend.extract.return_value

    def extract(*args):
        entered.set()
        assert release.wait(15)
        return original

    integrated_backend.extract.side_effect = extract
    entry = manager.start("owner", _initial_input(form))
    workspace = root / f"assessment-{entry.id}"
    with ThreadPoolExecutor(1) as pool:
        try:
            assert entered.wait(15)
            stopping = pool.submit(manager.close)
            _wait_state(manager, "owner", entry.id, "abandoned")
            with pytest.raises(RuntimeError, match="already in use"):
                EvaluationLifecycle(root)
            assert workspace.is_dir() and not stopping.done()
        finally:
            release.set()
        stopping.result(timeout=15)
    assert not workspace.exists()
    reopened = EvaluationLifecycle(root)
    reopened.close()


def test_cleanup_retries_transient_file_error(lifecycle, form, integrated_backend, monkeypatch):
    manager, _, root = lifecycle
    integrated_backend.identity.return_value = _match_with_variants("X100-A")
    entry = manager.start("owner", _initial_input(form))
    paused = _wait_state(manager, "owner", entry.id, "awaiting_clarification")
    workspace = root / f"assessment-{entry.id}"
    original = lifecycle_module.rmtree
    cleanup = Mock()

    def remove(path):
        cleanup(path)
        if cleanup.call_count == 1:
            raise PermissionError("File still in use")
        original(path)

    monkeypatch.setattr(lifecycle_module, "rmtree", remove)
    manager.cancel("owner", entry.id, attempt_id=paused.attempt_id)
    assert workspace.exists()
    manager.expire()
    assert not workspace.exists()
    assert cleanup.call_args_list == [call(workspace), call(workspace)]


def _journey_transport(_adapter, request, **_kwargs):
    """Return HTTP fixtures in both the test process and its workers."""
    import io
    import json
    import os
    from pathlib import Path
    from urllib.parse import parse_qs, urlsplit

    import requests

    root = Path(os.environ["DONAPT_JOURNEY_FIXTURES"])
    fixtures = json.loads((root / "responses.json").read_text(encoding="utf-8"))
    url = urlsplit(request.url)
    content_type = "application/json"
    label = url.path
    if url.hostname == "publisher.example":
        if url.path == "/catalog":
            content_type = "text/html"
            body = b'<a href="/manual.pdf?edition=1">X100 technical manual PDF</a>'
        else:
            assert request.url == "https://publisher.example/manual.pdf?edition=1"
            content_type = "application/pdf"
            body = (root / "manual.pdf").read_bytes()
    else:
        if url.hostname == "api.exa.ai":
            assert json.loads(request.body)["query"].startswith("Acme X100")
            output = {"results": [{"url": "https://publisher.example/catalog"}]}
            label = "discovery"
        elif url.hostname == "geocoding-api.open-meteo.com":
            output = fixtures["location"]
            label = "location"
        elif url.hostname == "archive-api.open-meteo.com":
            assert parse_qs(url.query)["end_date"] == ["2026-10-31"]
            output = fixtures["climate"]
            label = "archive"
        elif url.path == "/v1/responses/input_tokens":
            output = {"input_tokens": 1000}
            label = "token_count"
        else:
            assert url.hostname == "api.openai.com" and url.path == "/v1/responses"
            payload = json.loads(request.body)
            label = payload["text"]["format"]["name"]
            if label == "report_generation":
                report_input = json.loads(payload["input"])
                assert "document_urls" not in report_input["reporting_data"]
                data = {
                    "equipment_description": None,
                    "assessment_summary": "Check the facility supply before donation.",
                    "findings": [
                        {"finding_ids": [key],
                         "name": None if key in report_input["predefined_public_names"] else "Supply check",
                              "equipment_requirements": "Follow the manual.", "assessment": "Verify the supply."}
                        for key in report_input["public_categories"]
                    ],
                    "recommended_actions": [],
                }
            else:
                data = fixtures[label]
            output = {"status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": json.dumps(data)}]},
            ]}
        body = json.dumps(output).encode()
    with (root / "calls.txt").open("a", encoding="utf-8") as calls:
        calls.write(label + "\n")
    response = requests.Response()
    response.status_code = 200
    response.url = request.url
    response.headers["Content-Type"] = content_type
    response.raw = io.BytesIO(body)
    return response


def test_offline_journey_runs_production_modules_from_form_to_pdf(form, monkeypatch, tmp_path, request):
    root = tmp_path / "evaluations"
    manager = EvaluationLifecycle(root)
    request.addfinalizer(manager.close)
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 60), "X100 Manual")
        page.insert_text((40, 86), "Use 50 to less than 60 Hz.")
        pdf.save(tmp_path / "manual.pdf")
    unknown = {"value": "unknown", "evidence": []}
    title_evidence = [{"document_id": "doc_1", "page": 1, "quote": "X100 Manual"}]
    fixtures = {
        "location": {"results": [
            {"id": 1, "name": "Bilbao", "country_code": "ES", "country": "Spain",
             "latitude": 43.26, "longitude": -2.93, "elevation": 19},
        ]},
        "climate": {
            "timezone": "GMT", "utc_offset_seconds": 0,
            "hourly_units": {"temperature_2m": "°C", "relative_humidity_2m": "%"},
            "hourly": {"time": ["2021-11-01T00:00"], "temperature_2m": [20], "relative_humidity_2m": [55]},
        },
        "legal_review": {"operations": assessment_rows()},
        "document_identity": {"status": "match", "reason": MATCH.reason, "evidence": MATCH.evidence, "variants": []},
        "technical_extraction": {
            "equipment": {"type": unknown, "description": unknown},
            "sources": [{"document_id": "doc_1", "title": "X100 Manual", "title_type": "original",
                         "evidence": title_evidence}],
            "requirements": [compatibility_requirement(evidence=[
                {"document_id": "doc_1", "page": 1, "quote": "Use 50 to less than 60 Hz."},
            ]).model_dump(mode="json")],
        },
        "compatibility_evaluation": {"evaluations": [], "deterministic_revisions": []},
    }
    (tmp_path / "responses.json").write_text(json.dumps(fixtures), encoding="utf-8")
    startup = tmp_path / "startup"
    startup.mkdir()
    existing_path = os.environ["PYTHONPATH"]
    guard = Path(existing_path.split(os.pathsep)[0], "sitecustomize.py").read_text(encoding="utf-8")
    (startup / "sitecustomize.py").write_text(
        guard + "\n" + getsource(_journey_transport)
        + "\nimport requests\nrequests.adapters.HTTPAdapter.send = _journey_transport\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(startup) + os.pathsep + existing_path)
    monkeypatch.setenv("DONAPT_JOURNEY_FIXTURES", str(tmp_path))
    monkeypatch.setenv("EXA_API_KEY", "offline")
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", _journey_transport)
    monkeypatch.setattr(run, "extract_technical_requirements", extraction.extract_technical_requirements)
    monkeypatch.setattr(document_identity, "count_input_tokens", count_input_tokens)
    assess = Mock(wraps=run.assess)
    monkeypatch.setattr(run, "assess", assess)

    options = search_locations("Bilbao", "ES")
    location = select_location(options, 1)
    initial = _initial_input(form | {"locality": "Bilbao"}, location=location)
    initial = prepare_assessment_input(
        initial.original_form | {"equipment_notes": "Facility supply checked."},
        started_at=STARTED_AT, location=location,
    )
    started = manager.start("owner", initial, start_key="journey")
    finished = _wait_state(manager, "owner", started.id, "completed")
    assess.assert_called_once()
    assessment_input = assess.call_args.args[0]
    assert assessment_input.environment.outdoor_temperature_c == (20, 20)
    assert assessment_input.environment.outdoor_humidity_pct == (55, 55)
    report = finished.report
    assert report.location == "Bilbao, Spain" and report.assessment_date == initial.local_date
    assert report.outcome == "Further assessment required"
    assert [(source.title, source.url) for source in report.sources] == [("X100 Manual", DOWNLOAD_URL)]
    assert any(finding.name == "Supply frequency" and finding.status == "Compatible"
               for category in report.categories for finding in category.findings)
    assert not list(root.glob("assessment-*"))

    calls = (tmp_path / "calls.txt").read_text(encoding="utf-8").splitlines()
    filename, content = generate_pdf(report)
    assert filename == "donapt_Acme_X100_2026-12-01.pdf"
    with pymupdf.open(stream=content, filetype="pdf") as pdf:
        assert any(report.outcome in page.get_text() for page in pdf)
        assert any(link.get("uri") == DOWNLOAD_URL for page in pdf for link in page.get_links())
    assert calls == (tmp_path / "calls.txt").read_text(encoding="utf-8").splitlines()
    assert calls.count("legal_review") == 2 and calls.count("discovery") == 4
    assert [name for name in calls if name in {
        "location", "document_identity", "technical_extraction", "archive", "compatibility_evaluation",
        "report_generation",
    }] == ["location", "document_identity", "technical_extraction", "archive",
           "compatibility_evaluation", "report_generation"]
