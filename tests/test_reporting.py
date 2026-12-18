"""Tests report generation, structural validation and PDF rendering."""

import json
import re
import tomllib
import unicodedata
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pymupdf
import pytest

from backend.compatibility import contextual_evaluation
from backend.compatibility.assessment import assess
from backend.compatibility.schema import EnvironmentalData
from backend.integrations.openai import OpenAIRequestError
from backend.integrations.processing_interruption import OperationCancelled, cancellation_scope
from backend.integrations.temporary_process import SafeWorkerError
from backend.reporting import generator, pdf
from backend.reporting.pdf import generate_pdf
from backend.reporting.report import AssessmentReport, ReportCategory, ReportFinding, ReportSource, report_wording_schema
from backend.settings import REPORTING_MODEL
from backend.technical_extraction.schema import DocumentSource
from test_compatibility import inputs, requirement

ASSESSMENT_DATE = date(2026, 12, 12)


@pytest.fixture
def reporting_data(monkeypatch):
    """Assess one grouped, one incompatible, and one warning case offline."""
    records = [
        requirement("training_required", "yes", category="staff_training",
                    alternative_group="G1", alternative_option="A"),
        requirement("cleaning_required", "yes", category="cleaning_and_reprocessing",
                    alternative_group="G1", alternative_option="B",
                    evidence=[{"document_id": "D2", "page": 1, "quote": "Use manual cleaning."}]),
        requirement(),
        requirement("sterilisation_required", "no", category="cleaning_and_reprocessing"),
        requirement("auxiliary_power_socket", "A grounded socket", subject="Power cable"),
    ]
    request = inputs(records, frequency=60)
    sources = tuple(DocumentSource(document_id=key, title=title, title_type="descriptive", evidence=[])
                    for key, title in (("D1", "Technical manual"), ("D2", "Cleaning guide"),
                                       ("D3", "Unused document")))
    request = replace(request, manufacturer="Mäkér / One", model="Unit: 10",
                      extraction=replace(request.extraction, sources=sources),
                      document_urls=(("D1", "https://example.com/manual?file=1&revision=2"),
                                     ("D2", "javascript:alert(1)"), ("D3", "https://example.com/unused")))

    def contextual(_):
        return {"deterministic_revisions": [], "evaluations": [
            {"requirement_id": "G1", "status": "not_confirmed", "applicability": "applicable",
             "reason": "Neither option was confirmed.", "evidence": ["doc:R1:0"], "compatible_option": None},
            {"requirement_id": "R4", "status": None, "applicability": "applicable",
             "reason": "Do not sterilize the device.", "evidence": ["doc:R4:0"], "compatible_option": None},
            {"requirement_id": "R5", "status": "not_confirmed", "applicability": "applicable",
             "reason": "The outlet was not confirmed.", "evidence": ["doc:R5:0"], "compatible_option": None},
        ]}

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    return assess(request).reporting_data


@pytest.fixture
def wording():
    """Use reversed provider order to exercise the deterministic display order."""
    return {
        "equipment_description": None,
        "assessment_summary": "The reported frequency is outside the required range.",
        "findings": [
            {"finding_ids": [key], "name": name, "assessment": "Example assessment.",
             "equipment_requirements": "Example requirement."}
            for key, name in (("R5", "Grounded socket"), ("G1", "Cleaning options"), ("R3", None),
                              ("reported_condition", None))
        ],
        "recommended_actions": ["Check the electricity supply.", "Do not sterilize the device."],
    }


def _reply(wording):
    """Create a simulated response containing the report content."""
    return {"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps(wording)}]},
    ]}


def test_report_request_excludes_document_urls_and_includes_public_metadata(monkeypatch, reporting_data, wording):
    create = Mock(return_value=_reply(wording))
    monkeypatch.setattr(generator.openai, "create_response", create)
    generator.generate_report(reporting_data, ASSESSMENT_DATE)

    create.assert_called_once()
    request = create.call_args.args[0]
    assert request["model"] == REPORTING_MODEL
    assert request["reasoning"] == {"effort": "medium"}
    assert request["instructions"] == generator._PROMPT.read_text(encoding="utf-8")
    assert request["text"]["format"]["strict"]
    schema = request["text"]["format"]["schema"]
    entries = schema["properties"]["findings"]
    assert entries["type"] == "array"
    row = schema["$defs"][entries["items"]["$ref"].split("/")[-1]]
    assert set(row["required"]) == set(row["properties"]) == {
        "finding_ids", "name", "equipment_requirements", "assessment",
    }
    assert not row["additionalProperties"]
    assert set(row["properties"]["finding_ids"]["items"]["enum"]) == {
        entry["finding_ids"][0] for entry in wording["findings"]
    }
    payload = json.loads(request["input"])
    assert set(payload["reporting_data"]) == set(asdict(reporting_data)) - {"document_urls"}
    assert all(url not in request["input"] for _, url in reporting_data.document_urls)
    assert payload["predefined_public_names"] == {
        "R3": "Supply frequency", "reported_condition": "Reported equipment condition",
    }
    assert payload["public_categories"]["G1"] == "cleaning_and_reprocessing"
    assert [row["requirement_id"] for row in payload["reporting_data"]["mandatory_warnings"]] == ["R4"]
    assert [source.document_id for source in reporting_data.sources] == ["D1", "D2"]
    assert "doc:R2:0" not in reporting_data.evidence


def test_report_preserves_assessed_outcome_statuses_and_order(monkeypatch, reporting_data, wording):
    monkeypatch.setattr(generator.openai, "create_response", Mock(return_value=_reply(wording)))
    report = generator.generate_report(reporting_data, ASSESSMENT_DATE)
    assert report.outcome == reporting_data.outcome == "Incompatibilities identified"
    assert report.location == "Bilbao, Spain"
    assert report.equipment_type == "Not confirmed"
    assert report.equipment_description is None
    assert [category.name for category in report.categories] == [
        "Power supply", "Cleaning and reprocessing", "Equipment condition and service life",
    ]
    assert [[(row.name, row.status) for row in category.findings] for category in report.categories] == [
        [("Supply frequency", "Incompatible"), ("Grounded socket", "Not confirmed")],
        [("Cleaning options", "Not confirmed")],
        [("Reported equipment condition", "Compatible")],
    ]
    assert report.recommended_actions[-1] == "Do not sterilize the device."


@pytest.fixture
def grouped_input(reporting_data, wording):
    template = next(finding for finding in reporting_data.findings if finding.requirement_id == "R5")
    data = replace(
        reporting_data,
        findings=(replace(template, requirement_id="earlier"), replace(template, requirement_id="intervening"),
                  *reporting_data.findings),
        categories=reporting_data.categories | {
            "earlier": ("power_supply",), "intervening": ("power_supply",),
        },
        assignments=reporting_data.assignments | {
            key: replace(reporting_data.assignments["R5"], members=(key,))
            for key in ("earlier", "intervening")
        },
        requirements=reporting_data.requirements | {
            key: reporting_data.requirements["R5"] for key in ("earlier", "intervening")
        },
    )
    grouped = wording["findings"][0]
    grouped.update(finding_ids=["R5", "earlier"], name="Power connection")
    wording["findings"].insert(0, grouped | {"finding_ids": ["intervening"], "name": "Second socket"})
    return data, wording


def test_grouped_finding_keeps_status_category_and_earliest_position(monkeypatch, grouped_input):
    data, wording = grouped_input
    monkeypatch.setattr(generator.openai, "create_response", Mock(return_value=_reply(wording)))

    report = generator.generate_report(data, ASSESSMENT_DATE)

    assert report.outcome == data.outcome
    assert [(row.name, row.status) for row in report.categories[0].findings] == [
        ("Supply frequency", "Incompatible"), ("Power connection", "Not confirmed"),
        ("Second socket", "Not confirmed"),
    ]


def test_report_retries_when_grouped_finding_has_no_name(monkeypatch, grouped_input):
    data, wording = grouped_input
    valid = _reply(wording)
    wording["findings"][1]["name"] = None
    create = Mock(side_effect=[_reply(wording), valid])
    monkeypatch.setattr(generator.openai, "create_response", create)

    report = generator.generate_report(data, ASSESSMENT_DATE)

    assert report.categories[0].findings[1].name == "Power connection"
    assert create.call_count == 2


def test_report_has_no_categories_when_public_findings_are_empty(monkeypatch, reporting_data, wording):
    wording["findings"] = []
    monkeypatch.setattr(generator.openai, "create_response", Mock(return_value=_reply(wording)))
    assert generator.generate_report(replace(reporting_data, findings=()), ASSESSMENT_DATE).categories == ()


@pytest.mark.parametrize("available", [True, False], ids=["available", "missing"])
def test_report_preserves_environmental_evidence_and_statuses(monkeypatch, available):
    records = [
        requirement(parameter, {
            "type": "range", "min": None, "max": {"value": limit, "unit": unit, "inclusive": True},
        }, category="environmental_conditions")
        for parameter, limit, unit in (
            ("operating_temperature", 40, "\u00b0C"), ("operating_humidity", 95, "%"), ("operating_altitude", 100, "m"),
        )
    ]
    values = {"outdoor_temperature_c": (2, 35.2), "outdoor_humidity_pct": (28, 100), "altitude_m": 20}
    environment = EnvironmentalData(locality_id="bilbao", provenance={}, **values) if available else None
    data = assess(replace(inputs(records, indoor_temperature_control="unknown", indoor_humidity_control="no"),
                          locality_id="bilbao", environment=environment)).reporting_data
    comparisons = {
        "R1": "Outdoor temperature was 2 to 35.2 C, within the limit. Indoor control is unknown.",
        "R2": "Outdoor humidity was 28 to 100%, outside the limit. There is no indoor humidity control.",
        "R3": "Estimated altitude was 20 m, within the limit.",
    }

    def generate(payload):
        body = json.loads(payload["input"])
        report_data = body["reporting_data"]
        rows = {row["requirement_id"]: row for row in report_data["findings"]}
        for key, field in zip(comparisons, values):
            reference = f"geo:{field}"
            if available:
                value = values[field]
                expected = list(value) if isinstance(value, tuple) else value
                assert report_data["environment"][field] == report_data["evidence"][reference] == expected
                assert reference in rows[key]["evidence"]
            else:
                assert report_data["environment"] is None
                assert reference not in report_data["evidence"]
                assert reference not in rows[key]["evidence"]
        assert report_data["answers"]["indoor_humidity_control"] == "no"
        assert report_data["answers"]["indoor_temperature_control"] == "unknown"
        return _reply({
            "equipment_description": None, "assessment_summary": "Review the operating conditions.",
            "findings": [
                {"finding_ids": [key], "name": None, "equipment_requirements": "Follow the operating limits.",
                 "assessment": comparisons.get(key, row["reason"]) if available else row["reason"]}
                for key, row in rows.items()
            ],
            "recommended_actions": [],
        })

    monkeypatch.setattr(generator.openai, "create_response", generate)
    report = generator.generate_report(data, ASSESSMENT_DATE)
    environmental = next(group for group in report.categories if group.name == "Environmental conditions")
    statuses = {row.name: row.status for row in environmental.findings}
    assert statuses == {
        "Operating temperature": "Not confirmed",
        "Operating relative humidity": "Potential risk" if available else "Not confirmed",
        "Operating altitude": "Compatible" if available else "Not confirmed",
    }


@pytest.mark.parametrize(("field", "invalid_value"), [
    pytest.param("equipment_description", lambda rows: "null", id="string-null"),
    pytest.param("assessment_summary", lambda rows: 42, id="wrong-type"),
    pytest.param("recommended_actions", lambda rows: ["Check power.", " Check power. "], id="duplicate-action"),
    pytest.param("findings", lambda rows: {"R5": rows[0]}, id="legacy-object"),
    pytest.param("findings", lambda rows: rows[1:], id="missing-finding"),
    pytest.param("findings", lambda rows: rows + [rows[0]], id="duplicate-id"),
    pytest.param("findings", lambda rows: rows + [rows[0] | {"finding_ids": []}], id="empty-entry"),
    pytest.param("findings", lambda rows: [rows[0] | {"finding_ids": ["R4"]}, *rows[1:]], id="unknown-id"),
    pytest.param("findings", lambda rows: [rows[0] | {"status": "Compatible"}, *rows[1:]], id="extra-field"),
    pytest.param("findings", lambda rows: [rows[0] | {"assessment": "  "}, *rows[1:]], id="blank-text"),
    pytest.param("findings", lambda rows: [rows[0] | {"name": None}, *rows[1:]], id="missing-dynamic-name"),
    pytest.param("findings", lambda rows: [*rows[:2], rows[2] | {"name": "Frequency"}, rows[3]],
                 id="predefined-named"),
    pytest.param("findings", lambda rows: [rows[0] | {"finding_ids": ["R5", "G1"]}, *rows[2:]],
                 id="mixed-category"),
    pytest.param("findings", lambda rows: [rows[0] | {"finding_ids": ["R5", "R3"]}, rows[1], rows[3]],
                 id="mixed-status"),
])
def test_report_retries_invalid_wording_with_the_same_request(
    monkeypatch, reporting_data, wording, field, invalid_value,
):
    invalid = wording | {field: invalid_value(wording["findings"])}
    create = Mock(side_effect=[_reply(invalid), _reply(wording)])
    monkeypatch.setattr(generator.openai, "create_response", create)

    assert generator.generate_report(reporting_data, ASSESSMENT_DATE).categories
    assert create.call_count == 2
    assert create.call_args_list[0] == create.call_args_list[1]


def test_report_retries_when_required_field_is_missing(monkeypatch, reporting_data, wording):
    invalid = {key: value for key, value in wording.items() if key != "equipment_description"}
    create = Mock(side_effect=[_reply(invalid), _reply(wording)])
    monkeypatch.setattr(generator.openai, "create_response", create)

    assert generator.generate_report(reporting_data, ASSESSMENT_DATE).equipment_description is None
    assert create.call_count == 2


@pytest.mark.parametrize("failure", [
    pytest.param(OpenAIRequestError("Unavailable.", "provider_http_error", 503), id="unavailable"),
    pytest.param(OpenAIRequestError("Timed out.", "provider_timeout"), id="timeout"),
    pytest.param(OpenAIRequestError("Rate limited.", "provider_http_error", 429), id="rate-limit"),
    pytest.param(SafeWorkerError("Invalid response."), id="invalid-adapter-response"),
])
def test_report_succeeds_after_retryable_failure(monkeypatch, reporting_data, wording, failure):
    create = Mock(side_effect=[failure, _reply(wording)])
    monkeypatch.setattr(generator.openai, "create_response", create)

    assert generator.generate_report(reporting_data, ASSESSMENT_DATE).assessment_summary == wording["assessment_summary"]
    assert create.call_count == 2


def test_report_fails_with_safe_cause_when_both_attempts_fail(monkeypatch, reporting_data):
    failure = OpenAIRequestError("Unavailable.", "provider_http_error", 503)
    create = Mock(side_effect=[failure, {"status": "incomplete"}])
    monkeypatch.setattr(generator.openai, "create_response", create)

    with pytest.raises(generator.ReportGenerationError, match="could not be generated") as caught:
        generator.generate_report(reporting_data, ASSESSMENT_DATE)
    assert str(caught.value.__cause__) == "Invalid report response."
    assert create.call_count == 2


@pytest.mark.parametrize("failure", [
    pytest.param(OpenAIRequestError("Invalid request.", "provider_http_error", 400), id="bad-request"),
    pytest.param(OpenAIRequestError("Unauthorized.", "provider_http_error", 401), id="unauthorized"),
    pytest.param(OpenAIRequestError("Transport error.", "provider_request_failed"), id="unclassified-transport"),
    pytest.param(ValueError("Sensitive configuration details."), id="configuration"),
])
def test_report_does_not_retry_permanent_request_failure(monkeypatch, reporting_data, failure):
    create = Mock(side_effect=failure)
    monkeypatch.setattr(generator.openai, "create_response", create)

    with pytest.raises(generator.ReportGenerationError, match="could not be generated") as caught:
        generator.generate_report(reporting_data, ASSESSMENT_DATE)
    expected = "Invalid report request configuration." if isinstance(failure, ValueError) else str(failure)
    assert str(caught.value.__cause__) == expected
    create.assert_called_once()


def test_report_cancellation_prevents_retry_after_invalid_response(monkeypatch, reporting_data):
    create = Mock(return_value={"status": "incomplete"})
    monkeypatch.setattr(generator.openai, "create_response", create)

    with cancellation_scope(lambda: create.called), pytest.raises(OperationCancelled):
        generator.generate_report(reporting_data, ASSESSMENT_DATE)

    create.assert_called_once()


def test_report_propagates_cancellation_during_request(monkeypatch, reporting_data):
    create = Mock(side_effect=OperationCancelled)
    monkeypatch.setattr(generator.openai, "create_response", create)

    with pytest.raises(OperationCancelled):
        generator.generate_report(reporting_data, ASSESSMENT_DATE)

    create.assert_called_once()


@pytest.mark.parametrize("key", ['"equipment_description": null', '"assessment": "Example assessment."'],
                         ids=["root", "nested"])
def test_report_retries_when_json_contains_duplicate_keys(monkeypatch, reporting_data, wording, key):
    duplicate = _reply(wording)
    message = duplicate["output"][0]["content"][0]
    message["text"] = message["text"].replace(key, f"{key}, {key}", 1)
    create = Mock(side_effect=[duplicate, _reply(wording)])
    monkeypatch.setattr(generator.openai, "create_response", create)

    result = generator.generate_report(reporting_data, ASSESSMENT_DATE)

    assert result.assessment_summary == wording["assessment_summary"]
    assert create.call_count == 2


def test_favorable_assessment_preserves_outcome_and_compatible_findings(monkeypatch):
    data = assess(inputs([requirement()])).reporting_data
    wording = {
        "equipment_description": None,
        "assessment_summary": "No incompatibilities were found in the checks performed.",
        "findings": [
            {"finding_ids": [finding.requirement_id], "name": None,
             "equipment_requirements": "See the assessed conditions.", "assessment": finding.reason}
            for finding in data.findings
        ],
        "recommended_actions": [],
    }
    monkeypatch.setattr(generator.openai, "create_response", Mock(return_value=_reply(wording)))
    report = generator.generate_report(data, ASSESSMENT_DATE)
    assert report.outcome == "No incompatibilities identified"
    assert all(f.status == "Compatible" for category in report.categories for f in category.findings)
    assert report.recommended_actions == report.sources == ()


@pytest.mark.parametrize(("guide_url", "expected"), [
    ("https://example.com/guide", [("Cleaning guide", "https://example.com/guide")]),
    ("javascript:alert(1)", []),
    (None, []),
], ids=["https", "invalid", "missing"])
def test_report_lists_used_sources_with_valid_https_links(monkeypatch, reporting_data, wording, guide_url, expected):
    manual = "https://example.com/manual"
    urls = (("D1", manual), ("D3", "https://example.com/unused"))
    if guide_url is not None:
        urls += (("D2", guide_url),)
    monkeypatch.setattr(generator.openai, "create_response", Mock(return_value=_reply(wording)))
    report = generator.generate_report(replace(reporting_data, document_urls=urls), ASSESSMENT_DATE)
    assert [(source.title, source.url) for source in report.sources] == [("Technical manual", manual), *expected]


@pytest.mark.parametrize("outcome", ["Unable to assess", "Something went wrong"])
def test_report_rejects_non_reportable_outcomes_without_calling_writer(monkeypatch, reporting_data, outcome):
    create = Mock()
    monkeypatch.setattr(generator.openai, "create_response", create)
    with pytest.raises(ValueError, match="has no report"):
        generator.generate_report(replace(reporting_data, outcome=outcome), ASSESSMENT_DATE)
    create.assert_not_called()


@pytest.fixture(scope="module")
def composed_report():
    return AssessmentReport(
        manufacturer="Mäkér / One",
        model="Unit: 10",
        equipment_type="Not confirmed",
        reported_condition="New",
        equipment_description=None,
        location="Bilbao, Spain",
        assessment_date=ASSESSMENT_DATE,
        outcome="Incompatibilities identified",
        assessment_summary="The reported frequency is outside the required range.",
        categories=(
            ReportCategory("Power supply", (
                ReportFinding("Supply frequency", "Incompatible", "Use the required frequency.", "Check the supply."),
                ReportFinding("Grounded socket", "Not confirmed", "Use a grounded socket.", "Grounding is unknown."),
            )),
            ReportCategory("Cleaning and reprocessing", (
                ReportFinding("Cleaning options", "Not confirmed", "Clean the device.", "Confirm the method."),
            )),
            ReportCategory("Equipment condition and service life", (
                ReportFinding("Reported equipment condition", "Compatible", "New.", "Reported as new."),
            )),
        ),
        recommended_actions=("Check the electricity supply.", "Do not sterilize the device."),
        sources=(ReportSource("Technical manual", "https://example.com/manual?file=1&revision=2"),),
    )


def test_pdf_preserves_text_links_and_page_numbers_across_pages(composed_report):
    report = composed_report
    category = report.categories[0]
    long_identifier = "XY1234" * 60
    electrical_text = "100-240 V at 12:30. Output +18.5 V (offset -4.0 V), with a 30-minute cycle."
    long_text = electrical_text + " " + long_identifier + " " + " ".join(
        f"Detail{index:04d}." for index in range(650)
    )
    first = replace(category.findings[0], assessment=long_text)
    report = replace(report, categories=(replace(category, findings=(first, *category.findings[1:])),
                                         *report.categories[1:]))
    filename, content = generate_pdf(report)

    assert filename == "donapt_Maker_One_Unit_10_2026-12-12.pdf"
    with pymupdf.open(stream=content, filetype="pdf") as document:
        assert document.page_count > 1
        assert document[0].get_images()
        fonts = {font[3] for page in document for font in page.get_fonts()}
        assert {"Inter Regular", "Inter SemiBold", "Plus Jakarta Sans SemiBold"} <= fonts
        icons = {info["digest"] for page in document for info in page.get_image_info(hashes=True)
                 if info["width"] == info["height"] == 72}
        assert len(icons) >= 5
        combined = unicodedata.normalize("NFKC", " ".join(
            " ".join(page.get_text().split()) for page in document
        ))
        assert combined.count("Equipment requirements") == sum(len(group.findings) for group in report.categories)
        assert combined.index("Equipment overview") < combined.index("Assessment summary")
        assert combined.index("Recommended actions") < combined.index("Sources")
        assert "Assessment date: 12 Dec 2026" in combined
        assert electrical_text in combined
        assert "Mäkér / One" in combined
        assert (
            "This is a preliminary technical assessment. It does not replace professional inspection, "
            "physical tests, or checks of the equipment's safety and operation. The assessment of "
            "temperature, humidity, and altitude is based on geographic data for the selected location, "
            "when available. Actual conditions at the healthcare facility may differ."
        ) in combined
        assert long_identifier in combined.replace(" ", "").replace("\u200b", "")
        assert re.findall(r"Detail\d{4}\.", combined) == [f"Detail{index:04d}." for index in range(650)]
        assert {link["uri"] for page in document for link in page.get_links()} == {report.sources[0].url}
        continuation_pages = 0
        for i, page in enumerate(document, 1):
            assert page.rect == pymupdf.paper_rect("a4")
            assert f"Page {i} of {document.page_count}" in page.get_text()
            assert "Generated by donapt" in page.get_text()
            assert page.get_text().count("Assessment date: 12 Dec 2026") == 1
            assert page.get_images()
            rules = sorted(drawing["rect"].y0 for drawing in page.get_drawings()
                           if drawing["rect"].width > 450 and drawing["rect"].height == 0)
            header, footer = rules[0], rules[-1]
            body_blocks = [block for block in page.get_text("blocks") if header < block[1] < footer]
            first = min(body_blocks, key=lambda block: block[1])
            if first[4].startswith("Detail"):
                continuation_pages += 1
                assert first[1] - header == pytest.approx(12, abs=1)
            for block in page.get_text("blocks"):
                assert page.rect.contains(pymupdf.Rect(block[:4]))
                assert not block[1] < header < block[3]
                assert not block[1] < footer < block[3]
            if page.get_links():
                spans = [span for block in page.get_text("dict")["blocks"] if "lines" in block
                         for line in block["lines"] for span in line["spans"]]
                assert any(span["text"] == "Technical manual" and span["color"] == 0x485A56
                           for span in spans)
        assert continuation_pages >= 2


def test_pdf_omits_absent_description_empty_actions_and_sources(composed_report):
    report = replace(composed_report, sources=(), recommended_actions=(), outcome="No incompatibilities identified")
    _, content = generate_pdf(report)
    with pymupdf.open(stream=content, filetype="pdf") as document:
        combined = "\n".join(page.get_text() for page in document)
        assert report.outcome in combined
        assert "Recommended actions" not in combined
        assert "Sources" not in combined
        assert "null" not in combined
        assert not any(page.get_links() for page in document)
        assert not document.embfile_names()


def test_pdf_preserves_technical_symbols_in_extracted_text(composed_report):
    summary = "Accuracy: ±2 mmHg. Limit: ≤3 kPa. 5 ± 1 and ≤ 8."
    report = replace(composed_report, assessment_summary=summary)
    _, content = generate_pdf(report)
    with pymupdf.open(stream=content) as document:
        assert summary in document[0].get_text()


@pytest.fixture(scope="module")
def paginated_findings(composed_report):
    report = composed_report
    category = report.categories[0]
    rows = tuple(replace(category.findings[0], name=f"Finding {i}",
                         equipment_requirements=f"Requirement number {i}.",
                         assessment=f"Assessment number {i}.") for i in range(65))
    report = replace(report, categories=(replace(category, findings=rows),))
    _, content = generate_pdf(report)
    return rows, content


def test_pdf_keeps_headings_with_their_first_content_line(paginated_findings):
    rows, content = paginated_findings
    with pymupdf.open(stream=content) as document:
        assert document.page_count > 1
        pages = [page.get_text() for page in document]
        for i in range(len(rows)):
            page = next(text for text in pages if f"Assessment number {i}." in text)
            assert f"Assessment\nAssessment number {i}." in page
            page = next(text for text in pages if f"Finding {i}\n" in text)
            assert f"Equipment requirements\nRequirement number {i}." in page
        assert any("Compatibility assessment" in text and "Requirement number 0." in text for text in pages)


def test_pdf_draws_dividers_only_between_findings_on_the_same_page(paginated_findings):
    _, content = paginated_findings
    with pymupdf.open(stream=content) as document:
        separators = 0
        opening_findings = 0
        for page in document:
            rules = sorted(drawing["rect"].y0 for drawing in page.get_drawings()
                           if drawing["rect"].width > 450 and drawing["rect"].height == 0)
            separators += len(rules) - 2
            blocks = [block for block in page.get_text("blocks") if rules[0] < block[1] < rules[-1]]
            page_text = page.get_text()
            same_page_pairs = sum(
                f"Assessment number {int(index) - 1}." in page_text
                for index in re.findall(r"^Finding (\d+)$", page_text, re.MULTILINE)
            )
            assert len(rules) - 2 == same_page_pairs
            first = min(blocks, key=lambda block: block[1])
            if first[4].startswith("Finding "):
                opening_findings += 1
                assert first[1] - rules[0] == pytest.approx(12, abs=2)
            for block in blocks:
                if block[4].startswith("Finding "):
                    assert block[0] == pytest.approx(20 * 72 / 25.4, abs=0.01)
            for rule in rules[1:-1]:
                previous = max((block for block in blocks
                                if "Assessment number" in block[4] and block[3] < rule),
                               key=lambda block: block[3])
                following = min((block for block in blocks
                                 if block[4].startswith("Finding ") and block[1] > rule),
                                key=lambda block: block[1])
                assert following[1] - previous[3] == pytest.approx(24, abs=3)
                assert rule == pytest.approx((following[1] + previous[3]) / 2, abs=2)
        assert separators > 0
        assert opening_findings > 0


@pytest.mark.parametrize(("heading_top", "message", "passes"), [
    (10, "do not fit on a page", 1),
    (30, "still separated from its content after moving it", 2),
], ids=["no-room", "already-moved"])
def test_pdf_distinguishes_pagination_failures(monkeypatch, heading_top, message, passes):
    body = pymupdf.Rect(10, 10, 100, 100)

    def write(_output, _layout, *, positionfn):
        positionfn(SimpleNamespace(id="keep-title", rect=(10, heading_top, 20, heading_top + 1),
                                   page_num=1, open_close=1))
        positionfn(SimpleNamespace(id="start-title", rect=(10, 10, 20, 11), page_num=2, open_close=1))

    story = Mock()
    story.write.side_effect = write
    monkeypatch.setattr(pdf.pymupdf, "Story", Mock(return_value=story))

    with pytest.raises(RuntimeError, match=message):
        pdf._paginated_story("", pymupdf.Archive(), lambda _index, _previous: (body, body, None))

    assert story.write.call_count == passes


def test_package_data_includes_required_pdf_assets_and_report_prompt():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assets = root / "backend" / "assets"
    package_data = project["tool"]["setuptools"]["package-data"]["backend.assets"]
    included = {file.name for pattern in package_data for file in assets.glob(pattern)}
    assert {
        "donapt-logo-dark.png", "donapt-logo-light.png",
        "Inter-Regular.ttf", "Inter-SemiBold.ttf", "PlusJakartaSans-SemiBold.ttf",
        "circle-check.svg", "circle-x.svg", "circle-help.svg", "triangle-alert.svg",
        "file-text.svg", "external-link.svg", "README.md",
        "Inter-LICENSE.txt", "PlusJakartaSans-LICENSE.txt", "Lucide-LICENSE.txt", "Feather-LICENSE.txt",
    } <= included
    backend = root / "backend"
    assert backend / "reporting" / "prompts" / "report_generation.txt" in {
        file for pattern in project["tool"]["setuptools"]["package-data"]["backend"]
        for file in backend.glob(pattern)
    }


@pytest.mark.parametrize(("ids", "has_enum"), [
    (tuple(str(index) for index in range(1_000)), True),
    (tuple(str(index) for index in range(1_001)), False),
    (("A" * 15_000,), True),
    (("A" * 15_001,), False),
    ((), False),
], ids=["max-count", "over-count", "max-characters", "over-characters", "empty"])
def test_report_schema_includes_finding_enum_only_within_limits(ids, has_enum):
    schema = report_wording_schema(ids)
    items = schema["$defs"]["FindingWording"]["properties"]["finding_ids"]["items"]
    assert items.get("enum") == (list(ids) if has_enum else None)
