"""Tests legal information collection, interpretation, validation and decisions."""

import json
from copy import deepcopy
from unittest.mock import Mock

import pymupdf
import pytest

from backend.integrations import pdf_extraction
from backend.integrations.openai import OpenAIRequestError
from backend.integrations.pdf_extraction import extract_pdf_pages
from backend.integrations.public_web import PageResponse
from backend.legal_review import collector, interpreter
from backend.legal_review.collector import collect_legal_information
from backend.legal_review.page_selection import select_legal_pages
from backend.legal_review.validator import OPERATIONS, validate_assessment


PRIMARY = "https://publisher.example/manuals/device"
DOCUMENT = "https://publisher.example/manuals/device.pdf"


def assessment_rows(**first):
    rows = [
        {"operation": operation, "status": "ALLOWED", "explanation": "Reviewed.", "evidence": []}
        for operation in OPERATIONS
    ]
    rows[0].update(first)
    return rows


@pytest.mark.parametrize(("status", "quote", "expected_error"), [
    ("ALLOWED", None, None),
    ("UNCERTAIN", None, "Uncertain operations require at least one citation"),
    ("UNCERTAIN", "Personal use only.", None),
    ("RESTRICTED", None, "require at least one citation"),
    ("ALLOWED", "Different text.", "does not match"),
])
def test_accepts_valid_evidence_and_rejects_missing_or_unmatched_quotes(status, quote, expected_error):
    rows = assessment_rows(status=status)
    if quote is not None:
        rows[0]["evidence"] = [{"quote": quote, "source_url": PRIMARY}]
    assessment = {"operations": rows}
    sources = {PRIMARY: "Personal use only."}

    if expected_error is None:
        assert validate_assessment(assessment, sources) == rows
    else:
        with pytest.raises(ValueError, match=expected_error):
            validate_assessment(assessment, sources)


def test_rejects_a_blank_explanation_even_with_a_valid_quote():
    with pytest.raises(ValueError, match="needs an explanation"):
        validate_assessment({"operations": assessment_rows(
            status="UNCERTAIN", explanation=" ", evidence=[{"quote": "Terms.", "source_url": PRIMARY}],
        )}, {PRIMARY: "Terms."})


def test_rejects_a_duplicate_operation_even_with_six_rows():
    rows = assessment_rows(operation=OPERATIONS[-1])

    with pytest.raises(ValueError, match="Unknown or repeated operation"):
        validate_assessment({"operations": rows}, {})


@pytest.mark.parametrize("internal", [False, True], ids=["web", "pdf"])
def test_returns_the_original_source_quote_when_whitespace_differs(internal):
    original = "Personal\n  use only."
    citation = {"quote": "Personal use only.", "source_url": PRIMARY}
    sources = {PRIMARY: "Note: " + original}
    kwargs = {}
    if internal:
        citation.update(source_url=DOCUMENT, page=2)
        sources = {}
        kwargs = {"pdf_url": DOCUMENT, "pdf_pages": {2: "Note: " + original}}
    rows = assessment_rows(evidence=[citation])

    validated = validate_assessment({"operations": rows}, sources, **kwargs)

    assert validated[0]["evidence"] == [{**citation, "quote": original}]
    assert rows[0]["evidence"][0]["quote"] == "Personal use only."


@pytest.mark.parametrize(("left", "right"), [
    ("Without prior", "written permission"),
    ("\u672a\u7ecf\u4e66\u9762", "\u8bb8\u53ef"),
    ("\u8457\u4f5c", "\u6a29"),
], ids=["english", "chinese", "japanese"])
def test_includes_the_page_after_a_clause_split_at_the_edge(left, right):
    pages = [{"page": number, "text": "Manual text."} for number in range(1, 21)]
    pages[3]["text"] = left
    pages[4]["text"] = right

    assert [page["page"] for page in select_legal_pages(pages)] == [
        1, 2, 3, 4, 5, 6, 16, 17, 18, 19, 20,
    ]


@pytest.fixture
def website(monkeypatch):
    pages, calls = {}, []

    def fetch(self, url):
        calls.append(url)
        content = pages[url]
        return content if isinstance(content, PageResponse) else PageResponse(url, html=content)

    monkeypatch.setattr("backend.integrations.public_web.PublicWeb.fetch", fetch)
    return pages, calls


def test_exposes_readable_html_and_keeps_the_manual_out_of_navigation(website):
    pages, calls = website
    privacy = "https://publisher.example/privacy"
    pages[PRIMARY] = """
        <h1>Equipment manuals</h1>
        <p>All <em>rights</em> reserved.</p>
        <p><a href="device.pdf?dl=1">Download</a> the manual.</p>
        <table><tr><td>Model A</td><td>Model B</td></tr></table>
        <a href="/privacy#scope">Privacy</a><a href="/privacy">Privacy policy</a>
        <a href="/products">Products</a>
        <script>hidden script</script>
    """

    with collect_legal_information(PRIMARY, DOCUMENT) as review:
        assert calls == [PRIMARY]
        assert "All rights reserved." in review.primary.text
        assert "Model A\nModel B" in review.primary.text
        assert "hidden script" not in review.primary.text
        assert "Download the manual." in review.primary.text

        links = {link["url"]: link for link in review.primary.links}
        download = links[DOCUMENT + "?dl=1"]
        assert "id" not in download
        assert download["download_contexts"][0]["text"] == "Download the manual."
        assert links[privacy]["labels"] == ["Privacy", "Privacy policy"]
        assert set(review.available_link_ids()) == {
            links[privacy]["id"], links["https://publisher.example/products"]["id"]
        }


def test_keeps_the_manual_offer_when_its_html_path_contains_spaces(website):
    pages, calls = website
    document = "https://publisher.example/Model%20A%20Rev%2b.pdf?b=%2f&a=1+2"
    pages[PRIMARY] = """
        <p><a href="/Model A%20Rev%2b.pdf?b=%2f&amp;a=1+2">Download manual</a></p>
        <a href="/Model&#9; A%20Rev%2b.pdf?b=%2f&amp;a=1+2">Malformed link</a>
        <a href="/Model A%20Rev%2b.pdf?b=bad value">Malformed query</a>
        <a href="/Other Manual.pdf">Unrelated PDF</a>
    """

    with collect_legal_information(PRIMARY, document) as review:
        (offer,) = review.primary.links
        assert offer["url"] == document
        assert offer["target_document"] is True
        assert offer["labels"] == ["Download manual"]
        assert review.available_link_ids() == []
        assert calls == [PRIMARY]


def test_reads_only_known_ids_and_keeps_earlier_links_available(website):
    pages, calls = website
    terms = "https://publisher.example/terms"
    license_url = "https://licensor.example/license"
    pages.update({
        PRIMARY: '<a href="/terms">Terms</a><a href="/privacy">Privacy</a>',
        terms: f'<a href="{license_url}">License</a>',
        license_url: '<p>License text.</p><a href="/more">More</a>',
    })

    with collect_legal_information(PRIMARY, DOCUMENT) as review:
        terms_id, privacy_id = review.available_link_ids()
        first, unknown, repeated = review.read_pages([terms_id, "3", terms_id])
        assert first["depth"] == 2
        assert unknown["error"] == "unknown_link_id"
        assert repeated["error"] == "already_visited"
        (license_id,) = [link["id"] for link in first["links"]]
        assert review.available_link_ids() == [privacy_id, license_id]

        (license_page,) = review.read_pages([license_id])
        assert license_page["depth"] == 3
        (more_id,) = [link["id"] for link in license_page["links"]]
        assert review.read_pages([more_id])[0]["error"] == "depth_limit"
        assert review.available_link_ids() == [privacy_id]
    assert calls == [PRIMARY, terms, license_url]


def test_counts_failed_fetches_but_not_visited_aliases_toward_the_page_limit(website, monkeypatch):
    monkeypatch.setattr(collector, "LEGAL_MAX_PAGES", 3)
    pages, calls = website
    urls = [f"https://publisher.example/terms/{number}" for number in range(4)]
    pages[PRIMARY] = "".join(f'<p><a href="{url}">Terms</a></p>' for url in urls)
    pages.update({url: "<p>Example terms.</p>" for url in urls})
    pages[urls[0]] = PageResponse(urls[0], error="http_503")
    pages[urls[1]] = PageResponse(urls[2], html="<p>Redirected terms.</p>")

    with collect_legal_information(PRIMARY, DOCUMENT) as review:
        reads = review.read_pages(review.available_link_ids())
        assert [row["error"] for row in reads] == [
            "http_503", None, "already_visited", "page_limit"
        ]
        assert review.available_link_ids() == []
    assert calls == [PRIMARY, *urls[:2]]


@pytest.mark.parametrize(("response", "error"), [
    (PageResponse(PRIMARY, html="<script>hidden</script>"), "no_readable_text"),
    (PageResponse(PRIMARY, pdf=b"%PDF-test"), "pdf_extraction_failed"),
])
def test_reports_why_the_primary_source_has_no_readable_text(website, response, error):
    pages, _ = website
    pages[PRIMARY] = response
    with collect_legal_information(PRIMARY, DOCUMENT) as review:
        assert review.primary.error == error
        assert review.primary.text is None


@pytest.fixture
def legal_pdf():
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), "First page.")
        document.new_page()
        document.new_page().insert_text((72, 72), "Personal use only.")
        return document.tobytes()


def test_recovers_only_the_failed_page_when_a_linked_pdf_is_seen_again(website, legal_pdf, monkeypatch):
    load_page = pymupdf.Document.__getitem__
    loaded = []

    def fail_middle_page(document, index):
        loaded.append(index)
        if index == 1 and loaded.count(index) == 1:
            raise RuntimeError("Cannot read middle page.")
        return load_page(document, index)

    monkeypatch.setattr(pymupdf.Document, "__getitem__", fail_middle_page)
    pages, calls = website
    terms_url = "https://publisher.example/terms.pdf"
    final_url = "https://publisher.example/legal/terms.pdf"
    mirror_url = "https://publisher.example/mirror.pdf"
    pages[PRIMARY] = '<a href="/terms.pdf">Terms</a><a href="/mirror.pdf">Mirror</a>'
    pages[terms_url] = pages[mirror_url] = PageResponse(final_url, pdf=legal_pdf)

    with collect_legal_information(PRIMARY, DOCUMENT) as review:
        source, recovered = review.read_pages(review.available_link_ids())
        assert source["url"] == final_url
        assert source["depth"] == 2
        assert source["error"] == "pdf_extraction_incomplete"
        assert [(page["page"], page["text"], page["error"]) for page in source["pages"]] == [
            (1, "First page.", None),
            (2, None, "page_extraction_failed"),
            (3, "Personal use only.", None),
        ]
    assert calls == [PRIMARY, terms_url, mirror_url]
    assert loaded == [0, 1, 2, 1]
    assert recovered["error"] is None
    assert recovered["pages"][0] == source["pages"][0]
    assert recovered["pages"][2] == source["pages"][2]

    rows = assessment_rows(
        status="RESTRICTED",
        evidence=[{"quote": "Personal use only.", "source_url": final_url}],
    )
    texts = {final_url: [page["text"] for page in source["pages"] if page["text"] is not None]}
    assert validate_assessment({"operations": rows}, texts) == rows
    rows[0]["evidence"][0]["quote"] = "First page. Personal use only."
    with pytest.raises(ValueError, match="does not match"):
        validate_assessment({"operations": rows}, texts)


def test_reuses_extracted_linked_pdf_when_two_links_redirect_to_the_same_url(website, monkeypatch):
    pages, _ = website
    target = "https://publisher.example/legal.pdf"
    pages[PRIMARY] = '<a href="/terms">Terms</a><a href="/mirror">Mirror</a>'
    pages["https://publisher.example/terms"] = PageResponse(target, pdf=b"linked PDF")
    pages["https://publisher.example/mirror"] = PageResponse(target, pdf=b"linked PDF")
    extracted = [{"page": 1, "text": "Personal use only.", "error": None}]
    extract = Mock(return_value=extracted)
    monkeypatch.setattr(collector, "extract_pdf_pages", extract)

    with collect_legal_information(PRIMARY, DOCUMENT) as review:
        first, mirror = review.read_pages(review.available_link_ids())

    assert first["pages"] == mirror["pages"] == tuple(extracted)
    assert mirror["error"] is None
    extract.assert_called_once_with(b"linked PDF")


@pytest.mark.parametrize("primary_fails", [True, False], ids=["primary", "linked"])
def test_reports_source_read_failure_for_initial_and_linked_fetches(monkeypatch, primary_fails):
    def fetch(_, url):
        if primary_fails or url != PRIMARY:
            raise OSError("Source unavailable.")
        return PageResponse(url, html='<a href="/terms">Terms</a>')

    monkeypatch.setattr("backend.integrations.public_web.PublicWeb.fetch", fetch)
    generate = Mock(return_value={"status": "completed", "output": [{
        "type": "function_call", "name": "read_pages", "call_id": "read",
        "arguments": '{"link_ids":["1"]}',
    }]})
    monkeypatch.setattr(interpreter, "create_response", generate)

    result = interpreter.interpret_web_review(PRIMARY, DOCUMENT)

    assert result.decision == "technical_unavailable"
    assert result.error_code == "source_read_failed"
    assert result.error == "Source unavailable."
    assert generate.call_count == (0 if primary_fails else 1)


def test_does_not_fetch_the_target_pdf_as_the_primary_source(website):
    _, calls = website
    with collect_legal_information(DOCUMENT + "?dl=1", DOCUMENT) as review:
        assert review.primary.error == "source_page_missing"
    assert not calls


def test_restricts_web_review_using_a_linked_pdf_quote(website, monkeypatch):
    pages, visits = website
    terms = "https://publisher.example/terms"
    privacy = "https://publisher.example/privacy"
    license_url = "https://publisher.example/licence"
    license_alias = "https://publisher.example/licence-mirror"
    primary_alias = "https://publisher.example/landing"
    privacy_alias = "https://publisher.example/privacy-mirror"
    pages.update({
        PRIMARY: (f'<p><a href="{DOCUMENT}">Manual download.</a></p>'
                  '<a href="/terms">Terms</a><a href="/privacy">Privacy</a>'),
        terms: (
            '<a href="/licence">Licence</a><a href="/licence-mirror">Mirror</a>'
            '<a href="/landing">Landing</a><a href="/privacy-mirror">Privacy mirror</a>'
        ),
        privacy: PageResponse(privacy, error="http_403"),
        license_url: PageResponse(license_url, pdf=b"linked legal PDF"),
        license_alias: PageResponse(license_url, error="http_503"),
        primary_alias: PageResponse(PRIMARY, html="<p>Later copy of the primary page.</p>"),
        privacy_alias: PageResponse(privacy, html="<p>Recovered privacy policy.</p>"),
    })
    linked_pages = [
        {"page": 1, "text": "Personal use only.", "origin": "ocr", "error": None},
        {"page": 2, "text": None, "origin": None, "error": "ocr_timeout"},
    ]
    monkeypatch.setattr(collector, "extract_pdf_pages", lambda _: linked_pages)
    reasoning = {"type": "reasoning", "id": "rs_first", "summary": [], "encrypted_content": "opaque"}

    def respond(payload):
        if request.call_count == 1:
            assert [tool["name"] for tool in payload["tools"]] == ["read_pages"]
            ids = json.loads(payload["input"][0]["content"])["available_link_ids"]
            return {"status": "completed", "output": [{
                **reasoning,
            }, {
                "type": "function_call", "name": "read_pages", "call_id": "first",
                "arguments": json.dumps({"link_ids": ids}),
            }]}
        if request.call_count == 2:
            assert [tool["name"] for tool in payload["tools"]] == ["read_pages"]
            assert payload["input"][1] == reasoning
            previous = json.loads(payload["input"][-1]["output"])
            assert len(previous["results"][0]["links"]) == 4
            ids = previous["available_link_ids"]
            assert len(ids) == 4
            return {"status": "completed", "output": [{
                "type": "function_call", "name": "read_pages", "call_id": "second",
                "arguments": json.dumps({"link_ids": ids}),
            }]}
        assert payload["tools"] == []
        assert payload["input"][1] == reasoning
        assert [(item["type"], item["call_id"]) for item in payload["input"][2:]] == [
            ("function_call", "first"), ("function_call_output", "first"),
            ("function_call", "second"), ("function_call_output", "second"),
        ]
        evidence = json.loads(payload["input"][0]["content"])
        assert evidence["target_document"] == DOCUMENT and evidence["primary_url"] == PRIMARY
        assert "available_link_ids" not in evidence
        supplied = {source["url"]: source for source in evidence["web_sources"]}
        assert set(supplied) == {PRIMARY, terms, privacy, license_url}
        assert all(not {"id", "depth", "links"} & source.keys() for source in supplied.values())
        assert supplied[PRIMARY]["text"].startswith("Manual download.")
        [download] = supplied[PRIMARY]["download_links"]
        assert download["download_contexts"][0]["text"] == "Manual download."
        assert supplied[privacy]["text"] == "Recovered privacy policy."
        assert {link["url"] for group in evidence["web_references"] for link in group["links"]} >= {license_url, terms}
        for item in payload["input"][3::2]:
            receipt = json.loads(item["output"])
            assert set(receipt) == {"results"}
            assert all(result.keys() <= {"url", "error"} for result in receipt["results"])
        assert {"url": privacy, "error": "http_403"} in json.loads(payload["input"][3]["output"])["results"]
        linked = supplied[license_url]
        assert linked["pages"] == linked_pages
        rows = assessment_rows(
            status="RESTRICTED",
            evidence=[{"quote": "Personal use only.", "source_url": license_url}],
        )
        return {"status": "completed", "output": [{
            "type": "message",
            "content": [{"type": "output_text", "text": json.dumps({"operations": rows})}],
        }]}

    request = Mock(side_effect=respond)
    monkeypatch.setattr(interpreter, "create_response", request)
    review = interpreter.interpret_web_review(PRIMARY, DOCUMENT)

    assert review.decision == "restricted"
    assert review.sources[PRIMARY]["depth"] == 1
    assert "Manual download." in review.sources[PRIMARY]["text"]
    assert review.sources[privacy]["error"] is None
    assert review.sources[privacy]["text"] == "Recovered privacy policy."
    assert review.sources[license_url]["pages"] == tuple(linked_pages)
    assert review.sources[license_url]["error"] == "pdf_extraction_incomplete"
    assert visits == [PRIMARY, terms, privacy, license_url, license_alias, primary_alias, privacy_alias]
    assert request.call_count == 3


@pytest.mark.parametrize(("primary_url", "error", "decision"), [
    (None, "source_page_missing", "verification_incomplete"),
    (PRIMARY, "http_403", "technical_unavailable"),
])
def test_stops_web_review_without_readable_primary_text(
    website, monkeypatch, primary_url, error, decision
):
    pages, visits = website
    pages[PRIMARY] = PageResponse(PRIMARY, error="http_403")

    def unexpected_request(_):
        pytest.fail("No GPT request is allowed without a primary source.")

    monkeypatch.setattr(interpreter, "create_response", unexpected_request)
    review = interpreter.interpret_web_review(primary_url, DOCUMENT)
    assert review.decision == decision
    assert review.error == error
    if primary_url is None:
        assert review.sources == {}
        assert not visits
    else:
        assert review.sources[primary_url]["error"] == error
        assert visits == [primary_url]


@pytest.mark.parametrize(("response", "error_code"), [
    ({"status": "incomplete", "output": []}, "response_invalid"),
    ({"status": "completed", "output": [{
        "type": "message",
        "content": [{"type": "output_text", "text": json.dumps({
            "operations": assessment_rows(status="UNCERTAIN"),
        })}],
    }]}, "assessment_invalid"),
    ({"status": "completed", "output": [{
        "type": "message", "content": [{"type": "refusal"}],
    }]}, "response_invalid"),
    ({"status": "completed", "output": [{
        "type": "function_call", "name": "read_pages", "call_id": "unexpected",
        "arguments": '{"link_ids":["1"]}',
    }]}, "response_invalid"),
], ids=["incomplete", "invalid-evidence", "refusal", "unexpected-tool"])
def test_returns_technical_unavailable_for_an_invalid_web_response(website, monkeypatch, response, error_code):
    pages, visits = website
    pages[PRIMARY] = "<p>Manual page with no links.</p>"
    monkeypatch.setattr(interpreter, "create_response", lambda _: response)
    review = interpreter.interpret_web_review(PRIMARY, DOCUMENT)
    assert review.decision == "technical_unavailable"
    assert review.error_code == error_code
    assert review.operations is None
    assert visits == [PRIMARY]


@pytest.mark.parametrize(("status", "page", "expected"), [
    ("ALLOWED", 3, "authorized"),
    ("RESTRICTED", 3, "restricted"),
    ("UNCERTAIN", 3, "verification_incomplete"),
    ("RESTRICTED", 1, "technical_unavailable"),
])
def test_pdf_interpreter_reviews_all_short_pdf_pages_and_web_sources_once(
    legal_pdf, monkeypatch, status, page, expected
):
    get_text = pymupdf.Page.get_text
    monkeypatch.setattr(
        pymupdf.Page, "get_text",
        lambda page, *args, **kwargs: "" if page.number == 2 else get_text(page, *args, **kwargs),
    )
    monkeypatch.setattr(
        pdf_extraction, "recognize_text", lambda *args, **kwargs: ("Personal use only.", None)
    )
    unavailable_url = "https://publisher.example/terms"
    exception_url = "https://publisher.example/supplement.pdf"
    reference = {"url": exception_url, "labels": ["Supplement 4"]}
    download = {
        "url": DOCUMENT, "labels": ["Manual"], "target_document": True,
        "download_contexts": [{"label": "Manual", "heading": "Device", "text": "Manual download."}],
    }
    exception = "Internal assessment is permitted for the target manual."
    sources = {
        PRIMARY: {"url": PRIMARY, "text": "Manual download.", "links": [download, {**reference, "id": "7"}],
                  "depth": 1, "error": None},
        unavailable_url: {"url": unavailable_url, "text": None, "links": [], "depth": 2, "error": "http_403"},
        exception_url: {
            "url": exception_url, "text": None, "links": [], "depth": 2, "id": "7",
            "pages": [{"page": 1, "text": exception, "origin": "native", "error": None},
                      {"page": 2, "text": None, "origin": None, "error": "ocr_timeout"}],
            "error": "pdf_extraction_incomplete",
        },
    }
    other_url = "https://publisher.example/catalog"
    sources[other_url] = {"url": other_url, "text": "Reference for this catalog.", "depth": 2,
                          "links": [{**reference, "id": "7"}], "error": None}
    original = deepcopy(sources)
    preliminary = validate_assessment({"operations": assessment_rows(
        explanation="The download page was reviewed.",
        evidence=[{"quote": "Manual download.", "source_url": PRIMARY}],
    )}, {PRIMARY: "Manual download."})
    web_review = interpreter.WebReview("internal_review_required", preliminary, sources)
    rows = assessment_rows(status=status, evidence=[
        {"quote": "Personal use only.", "source_url": DOCUMENT, "page": page},
        {"quote": "First page.", "source_url": DOCUMENT, "page": 1},
        {"quote": "Manual download.", "source_url": PRIMARY, "page": None},
    ])
    if status == "ALLOWED":
        rows[0]["explanation"] = "The supplement documents an exception to the general restriction."
        rows[0]["evidence"].append({"quote": exception, "source_url": exception_url, "page": None})
    respond = Mock(return_value={
        "status": "completed", "output": [{
            "type": "message",
            "content": [{"type": "output_text", "text": json.dumps({"operations": rows})}],
        }],
    })

    monkeypatch.setattr(interpreter, "create_response", respond)
    extracted = []

    def record_extraction(pdf):
        pages = extract_pdf_pages(pdf)
        extracted.append(pages)
        return pages

    extract = Mock(side_effect=record_extraction)
    monkeypatch.setattr(interpreter, "extract_pdf_pages", extract)
    review = interpreter.interpret_pdf_review(web_review, DOCUMENT, legal_pdf)

    extract.assert_called_once_with(legal_pdf)
    assert review.decision == expected
    assert review.operations == (rows if page == 3 else None)
    assert review.pages is (extracted[0] if expected == "authorized" else None)
    assert sources == original
    respond.assert_called_once()
    request = respond.call_args.args[0]
    assert not request.get("tools")
    assert json.loads(request["input"]) == {
        "pdf": {"url": DOCUMENT, "pages": [
            {"page": 1, "text": "First page.", "origin": "native", "error": None},
            {"page": 2, "text": "", "origin": "native", "error": None},
            {"page": 3, "text": "Personal use only.", "origin": "ocr", "error": None},
        ]},
        "web_assessment": preliminary,
        "web_sources": [
            {"url": PRIMARY, "text": "Manual download.", "error": None, "download_links": [download]},
            {"url": unavailable_url, "text": None, "error": "http_403"},
            {"url": exception_url, "text": None, "pages": original[exception_url]["pages"],
             "error": "pdf_extraction_incomplete"},
            {"url": other_url, "text": "Reference for this catalog.", "error": None},
        ],
        "web_references": [{"source_urls": [PRIMARY, other_url], "links": [reference]}],
    }
    output_format = request["text"]["format"]
    assert output_format["strict"]
    operation = output_format["schema"]["properties"]["operations"]["items"]
    citation = operation["properties"]["evidence"]["items"]
    assert set(citation["required"]) == {"quote", "source_url", "page"}
    assert citation["properties"]["page"] == {"type": ["integer", "null"]}


def test_rejects_a_quote_taken_from_the_preliminary_assessment(monkeypatch, legal_pdf):
    explanation = "This explanation is not in the original source."
    source = {"url": PRIMARY, "text": "Download offered."}
    preliminary = validate_assessment({"operations": assessment_rows(
        explanation=explanation, evidence=[{"quote": "Download offered.", "source_url": PRIMARY}],
    )}, {PRIMARY: source["text"]})
    simulated = assessment_rows(evidence=[{"quote": explanation, "source_url": PRIMARY, "page": None}])
    monkeypatch.setattr(interpreter, "create_response", lambda _: {
        "status": "completed", "output": [{
            "type": "message",
            "content": [{"type": "output_text", "text": json.dumps({"operations": simulated})}],
        }],
    })
    result = interpreter.interpret_pdf_review(
        interpreter.WebReview("internal_review_required", preliminary, {PRIMARY: source}), DOCUMENT, legal_pdf,
    )
    assert result.decision == "technical_unavailable"
    assert result.error_code == "assessment_invalid"
    assert result.error == "Evidence does not match the cited source."


@pytest.mark.parametrize(("evidence_page", "decision"), [
    (8, "authorized"),
    (7, "technical_unavailable"),
])
def test_internal_review_validates_only_supplied_pages_and_retains_full_extraction(
    monkeypatch, evidence_page, decision,
):
    extracted = [
        {"page": number, "text": "Source text.", "origin": "native", "error": None}
        for number in range(1, 21)
    ]
    extracted[8]["text"] = "DROITS D’AUTEUR.\nSource text."
    extracted[10]["text"] = "Without prior"
    extracted[11]["text"] = "written permission"
    # A standalone edge hit does not enlarge the edge window.
    extracted[4]["text"] = "© Publisher"
    monkeypatch.setattr(interpreter, "extract_pdf_pages", Mock(return_value=extracted))
    rows = assessment_rows(evidence=[{
        "quote": "Source text.", "source_url": DOCUMENT, "page": evidence_page,
    }])
    respond = Mock(return_value={
        "status": "completed", "output": [{
            "type": "message",
            "content": [{"type": "output_text", "text": json.dumps({"operations": rows})}],
        }],
    })
    monkeypatch.setattr(interpreter, "create_response", respond)
    web_review = interpreter.WebReview("internal_review_required", assessment_rows(), {})
    review = interpreter.interpret_pdf_review(web_review, DOCUMENT, b"")

    respond.assert_called_once()
    supplied = json.loads(respond.call_args.args[0]["input"])["pdf"]["pages"]
    assert supplied == [
        extracted[number - 1] for number in [1, 2, 3, 4, 5, *range(8, 14), 16, 17, 18, 19, 20]
    ]
    assert review.decision == decision
    assert review.pages is (extracted if decision == "authorized" else None)


@pytest.mark.parametrize(("web_decision", "pages", "expected", "error"), [
    ("restricted", None, "restricted", None),
    ("internal_review_required", None, "technical_unavailable", "pdf_extraction_failed"),
    ("internal_review_required", [{"page": 1, "text": "", "origin": "native", "error": None}],
     "technical_unavailable", "no_readable_text"),
    ("internal_review_required", [{"page": 1, "text": None, "error": "ocr_timeout"}],
     "technical_unavailable", "pdf_extraction_incomplete"),
    ("internal_review_required", [{"page": 1, "text": "Manual", "error": None},
                                  {"page": 2, "text": None, "error": "ocr_no_text"}],
     "verification_incomplete", "pdf_extraction_incomplete"),
])
def test_stops_internal_review_when_the_pdf_cannot_be_reviewed(
    monkeypatch, web_decision, pages, expected, error
):
    def extract(_):
        if web_decision == "restricted":
            pytest.fail("The PDF must not be read after a restrictive web review.")
        if pages is None:
            raise RuntimeError("Cannot open PDF.")
        return pages

    def unexpected_request(_):
        pytest.fail("The review must stop before calling GPT.")

    monkeypatch.setattr(interpreter, "extract_pdf_pages", extract)
    monkeypatch.setattr(interpreter, "create_response", unexpected_request)
    review = interpreter.interpret_pdf_review(
        interpreter.WebReview(web_decision, None, {}), DOCUMENT, b""
    )
    assert review.decision == expected
    assert review.error == error
    assert review.operations is None
    assert review.pages is None
    assert review.page_errors == tuple(
        (page["page"], page["error"]) for page in pages or () if page["error"] is not None
    )


@pytest.mark.parametrize("stage", ["web", "pdf"])
@pytest.mark.parametrize(("code", "status"), [("provider_http_error", 401), ("provider_timeout", None)])
def test_preserves_provider_error_code_and_status_in_legal_review(website, legal_pdf, monkeypatch, stage, code, status):
    pages, _ = website
    pages[PRIMARY] = "<p>Manual page with no links.</p>"
    monkeypatch.setattr(interpreter, "create_response",
                        Mock(side_effect=OpenAIRequestError("Provider failure.", code, status)))
    if stage == "web":
        review = interpreter.interpret_web_review(PRIMARY, DOCUMENT)
    else:
        monkeypatch.setattr(interpreter, "extract_pdf_pages", Mock(return_value=[
            {"page": 1, "text": "Manual", "origin": "native", "error": None},
        ]))
        review = interpreter.interpret_pdf_review(
            interpreter.WebReview("internal_review_required", assessment_rows(), {}), DOCUMENT, legal_pdf,
        )
        assert review.pages is None
    assert review.decision == "technical_unavailable"
    assert review.operations is None
    assert review.error_code == code
    assert review.provider_status == status
