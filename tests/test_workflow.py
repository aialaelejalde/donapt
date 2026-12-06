"""Tests the complete assessment workflow and its lifecycle."""

from unittest.mock import Mock, call

import pytest

from backend.integrations.public_web import PageResponse
from backend.legal_review.interpreter import PdfReview, WebReview
from backend.workflow import run


PRIMARY = "https://publisher.example/catalog"
DOCUMENT = "https://PUBLISHER.example:443/manual.pdf?edition=1#download"
DOWNLOAD_URL = "https://publisher.example/manual.pdf?edition=1"
PDF = b"%PDF-1.7 synthetic bytes"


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
        call.web(PRIMARY, DOCUMENT),
        call.download(DOCUMENT),
        call.internal(phases.web.return_value, DOWNLOAD_URL, PDF),
    ]
    assert phases.internal.call_args.args[0] is phases.web.return_value
    assert phases.internal.call_args.args[2] is PDF
    assert result.decision == "authorized"
    assert result.pdf is PDF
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

    assert phases.mock_calls == [call.web(PRIMARY, DOCUMENT)]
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

    assert phases.mock_calls == [call.web(PRIMARY, DOCUMENT), call.download(DOCUMENT)]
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
