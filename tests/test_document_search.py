"""Tests technical document search and provenance."""

from contextlib import contextmanager
from unittest.mock import Mock, call

import pytest

from backend.document_identity.identity import DocumentIdentity
from backend.document_search import provenance, search
from backend.document_search.collection import DocumentCollection, LegalReviewResult
from backend.document_search.provenance import DocumentCandidate, discover_document_candidates
from backend.integrations.processing_interruption import OperationCancelled, cancellation_scope
from backend.integrations.public_web import PageResponse
from backend.integrations.usage import AssessmentLimit
from backend.legal_review.interpreter import WebReview


PRIMARY = "https://publisher.example/catalog"
MATCH = DocumentIdentity("match", "Manual for the model.", [{"page": 1, "quote": "X100 Manual"}])


def test_collection_uses_latest_identity_to_decide_reevaluation():
    candidates = [DocumentCandidate(f"https://publisher.example/{i}.pdf", PRIMARY, "observed_link") for i in range(3)]
    search_documents = Mock(side_effect=[candidates, [], [], [], []])
    review = LegalReviewResult("authorized", WebReview("authorized", [], {}))
    documents = DocumentCollection("Acme", "X100", search.build_document_queries, search_documents)
    for candidate in candidates[:3]:
        record = documents.next_candidate()
        assert record.candidate == candidate
        documents.record_legal_review(record, review)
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


def test_identity_failure_history_does_not_leak_into_another_model_round():
    candidate = DocumentCandidate("https://publisher.example/manual.pdf", PRIMARY, "observed_link")
    documents = DocumentCollection("Acme", "X100", search.build_document_queries, lambda *_: [candidate])
    record = documents.next_candidate()
    documents.record_legal_review(record, LegalReviewResult("authorized", WebReview("authorized", [], {})))
    assert documents.record_identity(record, None, failure="Counter unavailable.") is None
    assert documents.identity_failures == ((candidate, "Counter unavailable."),)

    documents.change_model("X100-A")
    assert documents.identity_failures == ()
    for status in ("mismatch", "not_confirmed"):
        assert documents.record_identity(record, DocumentIdentity(status, "Evidence reviewed.", [])) is None
        assert documents.identity_failures == ()


def test_collection_resumes_the_query_interrupted_by_the_budget_limit():
    candidate = DocumentCandidate("https://publisher.example/manual.pdf", PRIMARY, "observed_link")
    find = Mock(side_effect=[[], AssessmentLimit(), [candidate]])
    collection = DocumentCollection("Acme", "X100", lambda *_: ("first", "pending"), find)
    with pytest.raises(AssessmentLimit):
        collection.next_candidate()
    assert collection.next_candidate().candidate == candidate
    assert find.call_args_list == [call("first", "X100"), call("pending", "X100"), call("pending", "X100")]


def test_retry_reuses_search_results_after_discovery_fails(monkeypatch):
    url = "https://publisher.example/manual.pdf"
    exa = Mock(return_value=[
        {"url": url, "extra": "not retained"},
        {"url": f"{url}#page=1"},
        {"url": "http://publisher.example/manual.pdf"},
    ])
    candidates = [DocumentCandidate(url, "https://publisher.example", "observed_link")]
    discover = Mock(side_effect=[RuntimeError("Discovery failed"), candidates])

    monkeypatch.setattr(search, "search_exa", exa)
    monkeypatch.setattr(search, "discover_document_candidates", discover)
    saved = {}
    with search.retain_search_results(saved):
        with pytest.raises(RuntimeError, match="Discovery failed"):
            search.search_documents("query", "X100")
    assert saved == {("query", "X100"): [url]}
    with search.retain_search_results(saved):
        assert search.search_documents("query", "X100") == candidates
    exa.assert_called_once_with("query")
    assert discover.call_args_list == [call([url], "X100")] * 2
    assert saved == {}


@pytest.fixture
def web(monkeypatch):
    client = Mock()

    @contextmanager
    def open_web(*, timeout, html_only):
        assert html_only is True
        yield client

    monkeypatch.setattr(provenance, "open_public_web", open_web)
    return client


def test_discovery_keeps_first_document_position_and_first_linking_page(web):
    pdf = "https://cdn.example/edition.pdf?a=1&b=2"
    first = "https://publisher.example/catalog"
    second = "https://publisher.example/library"
    other_edition = "https://cdn.example/edition.pdf?a=2&b=1"
    web.fetch.side_effect = [
        PageResponse(first, html=f'<a href="{other_edition}">Manual</a>'
                     '<a href="https://CDN.example:443/edition.pdf?a=1&b=2#p">Manual</a>'),
        PageResponse(second, html=f'<a href="{pdf}">Manual</a>'),
    ]

    assert discover_document_candidates([pdf, first, second], "X100") == [
        DocumentCandidate(pdf, first, "observed_link"),
        DocumentCandidate(other_edition, first, "observed_link"),
    ]
    assert web.fetch.call_args_list == [call(first), call(second)]


def test_discovery_resolves_links_from_final_url_and_first_base(web, monkeypatch):
    start = "https://publisher.example/start"
    alias = "https://publisher.example/alias"
    final = "https://publisher.example/region/list"
    original_pdf = "https://publisher.example/redirect"
    final_pdf = "https://cdn.example/opaque?edition=2"
    page = PageResponse(final, html=f"""
        <base href="../assets/"><base href="https://wrong.example/">
        <a href="manual%2EPDF?version=1">PDF</a>
        <a href="handler.ASHX">Handler</a>
        <a href="{final_pdf}#page=1">Linked opaque PDF</a>
        <a href="/unknown" type="application/pdf" download="manual.pdf">Other</a>
        <a href="/another-page">More documents</a>
        <a href="https://sub.youtube.com/invalid.pdf">Excluded host</a>
    """)
    web.fetch.side_effect = [
        page,
        page,
        PageResponse(final_pdf, error="unsupported_content_type", content_type="application/pdf"),
    ]
    parse_html = Mock(wraps=provenance.BeautifulSoup)
    monkeypatch.setattr(provenance, "BeautifulSoup", parse_html)

    assert discover_document_candidates([start, alias, original_pdf], "X100") == [
        DocumentCandidate(final_pdf, final, "observed_link"),
        DocumentCandidate("https://publisher.example/assets/manual%2EPDF?version=1", final, "observed_link"),
        DocumentCandidate("https://publisher.example/assets/handler.ASHX", final, "observed_link"),
    ]
    parse_html.assert_called_once()


def test_html_pdf_links_encode_only_literal_path_spaces_before_deduplication(web):
    source = "https://publisher.example/catalog"
    pdf = "https://CDN.example:443/docs/Model%20A%20Rev%2b.pdf?b=%2f&a=1+2"
    web.fetch.return_value = PageResponse(source, html=f"""
        <a href="https://CDN.example:443/docs/Model A%20Rev%2b.pdf?b=%2f&amp;a=1+2">Manual</a>
        <a href="{pdf}">Same manual</a>
        <a href="/docs/Other&#9; Model.pdf">Invalid link</a>
    """)

    assert discover_document_candidates([source], "X100") == [
        DocumentCandidate(pdf, source, "observed_link"),
    ]


def test_discovery_stops_before_next_link_when_cancelled(web, monkeypatch):
    source = "https://publisher.example/catalog"
    web.fetch.return_value = PageResponse(
        source, html='<a href="/first.pdf">First</a><a href="/second.pdf">Second</a>',
    )
    resolve = Mock(wraps=provenance.encode_html_link_path_spaces)
    monkeypatch.setattr(provenance, "encode_html_link_path_spaces", resolve)

    with cancellation_scope(lambda: resolve.called), pytest.raises(OperationCancelled):
        discover_document_candidates([source], "X100")

    resolve.assert_called_once_with("https://publisher.example/first.pdf", "/first.pdf")


def test_discovery_ranks_full_model_before_identifier_and_keeps_tie_order(web):
    page = "https://publisher.example/catalog"
    web.fetch.return_value = PageResponse(page, html="""
        <title>BeneVision N12 documents</title>
        <table>
            <tr><td>N120 or XN12</td><td><a href="/low.pdf">A</a></td></tr>
            <tr><td>N22/N19/N12</td><td><a href="/id.pdf">B</a></td></tr>
            <tr><td><a href="/local.pdf">D</a></td></tr>
            <tr><td><a href="/full-anchor.pdf">BeneVision N-12</a></td></tr>
            <tr><td><a href="/BeneVision%20N12.pdf">C</a></td></tr>
            <tr><td>BeneVision N12</td><td><a href="/local.pdf">E</a></td></tr>
            <tr><td><a href="/low-last.pdf">F</a></td></tr>
        </table>
    """)

    assert [item.document_url.rsplit("/", 1)[-1] for item in discover_document_candidates(
        [page], "BeneVision N12"
    )] == ["local.pdf", "full-anchor.pdf", "BeneVision%20N12.pdf", "id.pdf", "low.pdf", "low-last.pdf"]


def test_discovery_prioritizes_direct_and_matching_pdfs_across_pages(web):
    first = "https://publisher.example/catalog"
    second = "https://publisher.example/library"
    direct = "https://publisher.example/direct.pdf"
    web.fetch.side_effect = [
        PageResponse(first, html=f'<a href="/low-first.pdf">Manual</a><a href="{direct}">Manual</a>'
                     '<a href="/X100.pdf">Manual</a>'),
        PageResponse(second, html='<a href="/full.pdf">Acme X100</a><a href="/low-last.pdf">Manual</a>'),
    ]

    candidates = discover_document_candidates([first, direct, second], "X100")

    assert [candidate.document_url.rsplit("/", 1)[-1] for candidate in candidates] == [
        "X100.pdf", "direct.pdf", "full.pdf", "low-first.pdf", "low-last.pdf",
    ]


@pytest.mark.parametrize(("page", "accepted"), [
    pytest.param(PageResponse("https://cdn.example/support", html="<p>Support</p>"), True, id="same-host-html"),
    pytest.param(PageResponse("https://www.cdn.example/", html="<p>Support</p>"), False, id="different-host"),
    pytest.param(PageResponse("https://cdn.example/", error="http_403"), False, id="access-denied"),
    pytest.param(
        PageResponse("https://cdn.example/", error="unsupported_content_type", content_type="application/pdf"),
        False, id="not-html",
    ),
])
def test_discovery_checks_homepage_once_and_accepts_only_same_host_html(web, page, accepted):
    documents = ["https://cdn.example/one.pdf"]
    if accepted:
        documents.append("https://cdn.example/two.ashx")
    web.fetch.return_value = page

    expected = [DocumentCandidate(url, page.url, "homepage") for url in documents] if accepted else []
    assert discover_document_candidates(documents, "X100") == expected
    web.fetch.assert_called_once_with("https://cdn.example/")


def test_discovery_keeps_valid_links_after_rejected_results(web):
    failed = "https://publisher.example/denied"
    page = "https://publisher.example/catalog"
    excluded = "https://publisher.example/external"
    web.fetch.side_effect = [
        PageResponse(failed, error="http_403", content_type="application/pdf"),
        PageResponse("https://youtube.com/file", error="unsupported_content_type",
                     content_type="application/pdf"),
        PageResponse(page, html='<a href="/manual.pdf">Manual</a>'),
    ]

    assert discover_document_candidates([failed, excluded, page], "X100") == [
        DocumentCandidate("https://publisher.example/manual.pdf", page, "observed_link")
    ]


def test_build_document_queries_keeps_full_model_and_approved_order():
    model = "X-100 Rev B"
    prefix = f"Acme Medical {model}"
    assert search.build_document_queries("Acme Medical", model) == (
        f"{prefix} technical specifications instructions for use operator manual service manual PDF",
        f"{prefix} service manual PDF",
        f"{prefix} technical specifications datasheet PDF",
        f"{prefix} instructions for use operator manual PDF",
    )


def test_search_passes_unique_eligible_urls_in_provider_order(monkeypatch):
    original = "https://PUBLISHER.example:443/Manual?id=1#notes"
    other_query = "https://publisher.example/Manual?id=2"
    other_path = "https://publisher.example/manual?id=1"
    unrelated = "https://not-youtube.com/manual"
    exa = Mock(return_value=[
        {"url": "http://publisher.example/manual.pdf"},
        {"url": original},
        {"url": "https://help.youtube.com/manual"},
        {"url": other_query},
        {"url": "https://publisher.example/Manual?id=1"},
        {"url": other_path},
        {"url": unrelated},
    ])
    candidates = [DocumentCandidate(other_query, "https://publisher.example/", "homepage")]
    discover = Mock(return_value=candidates)
    monkeypatch.setattr(search, "search_exa", exa)
    monkeypatch.setattr(search, "discover_document_candidates", discover)

    assert search.search_documents("query", "X-100") == candidates
    exa.assert_called_once_with("query")
    discover.assert_called_once_with([original, other_query, other_path, unrelated], "X-100")


def test_search_returns_no_candidates_without_discovery_when_all_results_are_excluded(monkeypatch):
    exa = Mock(return_value=[{"url": "https://tiktok.com/manual"}])
    discover = Mock()
    monkeypatch.setattr(search, "search_exa", exa)
    monkeypatch.setattr(search, "discover_document_candidates", discover)

    assert search.search_documents("query", "X-100") == []
    discover.assert_not_called()
