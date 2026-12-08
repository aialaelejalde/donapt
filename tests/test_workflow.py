"""Tests the complete assessment workflow and its lifecycle."""

import json
from unittest.mock import Mock, call

import pytest
import requests

from backend.document_identity import identity as document_identity
from backend.document_identity.identity import DocumentIdentity
from backend.document_search import search as document_search
from backend.document_search.provenance import DocumentCandidate
from backend.integrations.public_web import PageResponse, PublicHttpsAdapter
from backend.legal_review import interpreter
from backend.legal_review.interpreter import PdfReview, WebReview
from backend.workflow import run


PRIMARY = "https://publisher.example/catalog"
DOCUMENT = "https://PUBLISHER.example:443/manu%61l.pdf?edition=1#download"
DOWNLOAD_URL = "https://publisher.example/manual.pdf?edition=1"
PDF = b"%PDF-1.7 synthetic bytes"
PAGES = [{"page": 1, "text": "X100 Manual", "origin": "native", "error": None}]
MATCH = DocumentIdentity("match", "Manual for the model.", [{"page": 1, "quote": "X100 Manual"}])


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


def test_document_collection_stops_at_three_and_keeps_legal_and_identity_results(monkeypatch):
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

    authorized = run.collect_authorized_documents("Acme", "X100", "Rev B")

    search.assert_called_once_with(
        "Acme X100 Rev B technical specifications instructions for use operator manual service manual PDF",
        "X100",
    )
    assert review.call_args_list == [
        call(candidate.document_url, candidate.source_url) for candidate in candidates[:3]
    ]
    assert identify.call_args_list == [call("Acme", "X100", pages)] * 3
    assert [document.candidate for document in authorized] == candidates[:3]
    assert all(document.legal_review is granted for document in authorized)
    assert all(document.identity is MATCH for document in authorized)


def test_document_collection_caps_reviews_and_does_not_carry_over_candidates(monkeypatch):
    batches = [
        [
            DocumentCandidate(f"https://publisher.example/{batch}-{index}.pdf", PRIMARY, "observed_link")
            for index in range(12)
        ]
        for batch in range(4)
    ]
    duplicate = DocumentCandidate(
        "https://PUBLISHER.example:443/0-0.pdf#notes", "https://publisher.example/other", "observed_link"
    )
    resurfaced = batches[0][5]
    invalid = DocumentCandidate("https://publisher.example:bad/invalid.pdf", PRIMARY, "observed_link")
    search = Mock(side_effect=[batches[0], [duplicate, invalid, resurfaced, *batches[1]], *batches[2:]])
    review = Mock(return_value=run.LegalReviewResult("restricted", WebReview("restricted", None, {})))
    monkeypatch.setattr(run, "search_documents", search)
    monkeypatch.setattr(run, "run_legal_review", review)

    assert run.collect_authorized_documents("Acme", "X100") == []

    assert search.call_args_list == [
        call(query, "X100") for query in run.build_document_queries("Acme", "X100")
    ]
    assert review.call_args_list == [
        call(candidate.document_url, candidate.source_url)
        for candidate in [*batches[0][:5], resurfaced, *batches[1][:4], *batches[2][:5], *batches[3][:5]]
    ]


def test_document_collection_skips_unpreparable_url_and_requests_only_the_reviewed_url(
    monkeypatch, caplog,
):
    bad = DocumentCandidate("https://*.example/manual.pdf", PRIMARY, "observed_link")
    candidate = DocumentCandidate(DOCUMENT, PRIMARY, "observed_link")
    monkeypatch.setattr(run, "search_documents", Mock(return_value=[bad, candidate]))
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

    with caplog.at_level("INFO", logger=run.__name__):
        authorized = run.collect_authorized_documents("Acme", "X100")

    assert "URL could not be prepared" in caplog.text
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

    assert run.collect_authorized_documents("Acme", "X100") == [
        run.AuthorizedDocument(first, granted, MATCH),
        run.AuthorizedDocument(second, granted, MATCH),
    ]
    assert identify.call_args_list == [call("Acme", "X100", PAGES)] * 2
    assert "Document search query 2 failed: Exa request failed." in caplog.text
    assert exa.call_args_list == [call(query) for query in run.build_document_queries("Acme", "X100")]
    assert discover.call_count == 2
    assert review.call_args_list == [
        call(candidate.document_url, candidate.source_url) for candidate in (first, second, unavailable)
    ]


def test_document_collection_reuses_failed_web_review_without_downloading(monkeypatch):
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

    assert run.collect_authorized_documents("Acme", "X100") == []

    assert [request.args[0].url for request in send.call_args_list] == [PRIMARY]
    gpt.assert_called_once()
    download.assert_not_called()


def test_document_collection_reuses_web_evidence_but_reviews_each_pdf(monkeypatch, phases):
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
    phases.web.side_effect = [passed, restricted] * 2
    second_pdf = b"%PDF-1.7 another document"
    phases.download.side_effect = [
        PageResponse(first.document_url, pdf=PDF),
        PageResponse(second.document_url, pdf=second_pdf),
    ] * 2
    phases.internal.return_value = PdfReview("authorized", pages=PAGES)
    monkeypatch.setattr(run, "identify_document", Mock(return_value=MATCH))

    for _ in range(2):
        authorized = run.collect_authorized_documents("Acme", "X100")
        assert [document.candidate for document in authorized] == [first, second]
        assert all(document.legal_review.web_review is passed for document in authorized)

    assert phases.web.call_args_list == [
        call(first.source_url, first.document_url),
        call(other_source.source_url, other_source.document_url),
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
    search = Mock(side_effect=[candidates[:5], candidates[5:], [], []])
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

    documents = run.collect_authorized_documents("Acme", "X100")

    assert [document.candidate for document in documents] == candidates[4:]
    assert search.call_count == 2
    assert identify.call_count == review.call_count == 7
    assert "OpenAI request timed out." in caplog.text
    assert "Invalid identity evidence." in caplog.text


def test_authorized_pdf_flows_to_real_identity_stage_without_redownload(monkeypatch, phases):
    candidate = DocumentCandidate(DOWNLOAD_URL, PRIMARY, "observed_link")
    monkeypatch.setattr(run, "search_documents", Mock(side_effect=[[candidate], [], [], []]))
    phases.internal.return_value = PdfReview("authorized", [], pages=PAGES)
    payload = {"status": "match", "reason": MATCH.reason, "evidence": MATCH.evidence}
    gpt = Mock(return_value={"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps(payload)}]},
    ]})
    monkeypatch.setattr(document_identity, "create_response", gpt)

    documents = run.collect_authorized_documents("Acme", "X100", "Rev B")

    assert len(documents) == 1
    assert documents[0].identity == MATCH
    assert documents[0].legal_review.pdf is PDF
    assert documents[0].legal_review.pdf_review.pages is PAGES
    phases.download.assert_called_once_with(DOWNLOAD_URL)
    gpt.assert_called_once()
    assert json.loads(gpt.call_args.args[0]["input"]) == {
        "manufacturer": "Acme", "model": "X100", "pages": [{"page": 1, "text": "X100 Manual"}],
    }
