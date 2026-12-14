"""Tests report generation, structural validation and PDF rendering."""

import json
import tomllib
import unicodedata
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pymupdf
import pytest

from backend.compatibility import contextual_evaluation
from backend.compatibility.assessment import assess
from backend.integrations import openai
from backend.integrations.temporary_process import SafeWorkerError
from backend.reporting import generator
from backend.reporting.pdf import generate_pdf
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
        "findings": {
            key: {"name": name, "assessment": "Example assessment.",
             "equipment_requirements": "Example requirement."}
            for key, name in (("R5", "Grounded socket"), ("G1", "Cleaning options"), ("R3", None),
                              ("reported_condition", None))
        },
        "recommended_actions": ["Check the electricity supply.", "Do not sterilize the device."],
    }


def _reply(wording):
    """Create a simulated response containing the report content."""
    return {"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps(wording)}]},
    ]}


def test_generate_report_preserves_engine_decisions(monkeypatch, reporting_data, wording):
    create = Mock(return_value=_reply(wording))
    monkeypatch.setattr(generator.openai, "create_response", create)
    report = generator.generate_report(reporting_data, ASSESSMENT_DATE)

    create.assert_called_once()
    request = create.call_args.args[0]
    assert request["model"] == REPORTING_MODEL
    assert request["reasoning"] == {"effort": "medium"}
    assert request["instructions"] == generator._PROMPT.read_text(encoding="utf-8")
    assert request["text"]["format"]["strict"]
    schema = request["text"]["format"]["schema"]
    dynamic = schema["properties"]["findings"]
    assert set(dynamic["required"]) == set(dynamic["properties"]) == set(wording["findings"])
    assert not dynamic["additionalProperties"]
    for key, entry in dynamic["properties"].items():
        row = schema["$defs"][entry["$ref"].split("/")[-1]]
        assert set(row["required"]) == set(row["properties"]) == {"name", "equipment_requirements", "assessment"}
        assert not row["additionalProperties"]
        assert row["properties"]["name"] == {"type": "null" if wording["findings"][key]["name"] is None else "string"}
    payload = json.loads(request["input"])
    assert set(payload["reporting_data"]) == set(asdict(reporting_data)) - {"document_urls"}
    assert all(url not in request["input"] for _, url in reporting_data.document_urls)
    assert payload["predefined_public_names"] == {
        "R3": "Supply frequency", "reported_condition": "Reported equipment condition",
    }
    assert [row["requirement_id"] for row in payload["reporting_data"]["mandatory_warnings"]] == ["R4"]
    assert [source.document_id for source in reporting_data.sources] == ["D1", "D2"]
    assert "doc:R2:0" not in reporting_data.evidence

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
    assert [source.title for source in report.sources] == ["Technical manual"]


@pytest.mark.parametrize("defect", [
    "missing_field", "extra_field", "missing_finding", "legacy_array", "unexpected_id",
    "predefined_named", "missing_dynamic_name", "blank_text", "wrong_type", "string_null", "duplicate_action",
])
def test_retries_structurally_invalid_wording(monkeypatch, reporting_data, wording, defect):
    valid = _reply(wording)
    findings = wording["findings"]
    if defect == "missing_field":
        wording.pop("equipment_description")
    elif defect == "extra_field":
        findings["R5"]["status"] = "Compatible"
    elif defect == "missing_finding":
        findings.pop("R5")
    elif defect == "legacy_array":
        wording["findings"] = [{"id": key, **row} for key, row in findings.items()]
    elif defect == "unexpected_id":
        findings["R4"] = findings.pop("R5")
    elif defect == "predefined_named":
        findings["R3"]["name"] = "Another name"
    elif defect == "missing_dynamic_name":
        findings["G1"]["name"] = None
    elif defect == "blank_text":
        findings["R5"]["assessment"] = "  "
    elif defect == "wrong_type":
        wording["assessment_summary"] = 42
    elif defect == "string_null":
        wording["equipment_description"] = "null"
    else:
        wording["recommended_actions"].append(wording["recommended_actions"][0])
    create = Mock(side_effect=[_reply(wording), valid])
    monkeypatch.setattr(generator.openai, "create_response", create)

    assert generator.generate_report(reporting_data, ASSESSMENT_DATE).categories
    assert create.call_count == 2
    assert create.call_args_list[0] == create.call_args_list[1]


@pytest.mark.parametrize("recover", [True, False])
def test_api_failure_is_bounded(monkeypatch, reporting_data, wording, recover):
    failure = SafeWorkerError("OpenAI API returned HTTP 503.")
    create = Mock(side_effect=[failure, _reply(wording) if recover else {"status": "incomplete"}])
    monkeypatch.setattr(generator.openai, "create_response", create)
    if recover:
        assert generator.generate_report(reporting_data, ASSESSMENT_DATE).assessment_summary
    else:
        with pytest.raises(generator.ReportGenerationError, match="could not be generated"):
            generator.generate_report(reporting_data, ASSESSMENT_DATE)
    assert create.call_count == 2


@pytest.mark.parametrize("key", ['"equipment_description": null', '"assessment": "Example assessment."',
                                  '"R5": {'])
def test_duplicate_json_keys_retry_only_for_reporting(monkeypatch, reporting_data, wording, key):
    duplicate = _reply(wording)
    message = duplicate["output"][0]["content"][0]
    if key == '"R5": {':
        message["text"] = message["text"].replace(key, '"R5": {}, "R5": {', 1)
    else:
        message["text"] = message["text"].replace(key, f"{key}, {key}", 1)
    assert openai.read_output_json(duplicate["output"]) == wording

    create = Mock(side_effect=[duplicate, _reply(wording)])
    monkeypatch.setattr(generator.openai, "create_response", create)
    result = generator.generate_report(reporting_data, ASSESSMENT_DATE)
    assert result.assessment_summary == wording["assessment_summary"]
    assert create.call_count == 2


def test_fully_favorable_report_omits_empty_sections(monkeypatch):
    data = assess(inputs([requirement()])).reporting_data
    wording = {
        "equipment_description": None,
        "assessment_summary": "No incompatibilities were found in the checks performed.",
        "findings": {
            finding.requirement_id: {"name": None,
             "equipment_requirements": "See the assessed conditions.", "assessment": finding.reason}
            for finding in data.findings
        },
        "recommended_actions": [],
    }
    monkeypatch.setattr(generator.openai, "create_response", Mock(return_value=_reply(wording)))
    report = generator.generate_report(data, ASSESSMENT_DATE)
    assert report.outcome == "No incompatibilities identified"
    assert all(f.status == "Compatible" for category in report.categories for f in category.findings)
    assert report.recommended_actions == report.sources == ()
    _, content = generate_pdf(report)
    with pymupdf.open(stream=content) as document:
        pdf_text = "\n".join(page.get_text() for page in document)
        assert report.outcome in pdf_text
        assert "Recommended actions" not in pdf_text
        assert "Sources" not in pdf_text
        assert not document.embfile_names()


def test_sources_include_all_documents_backing_generator_input(monkeypatch, reporting_data, wording):
    urls = (("D1", "https://example.com/manual"), ("D2", "https://example.com/guide"))
    monkeypatch.setattr(generator.openai, "create_response", Mock(return_value=_reply(wording)))
    report = generator.generate_report(replace(reporting_data, document_urls=urls), ASSESSMENT_DATE)
    assert [(source.title, source.url) for source in report.sources] == [
        ("Technical manual", urls[0][1]), ("Cleaning guide", urls[1][1]),
    ]


@pytest.mark.parametrize("outcome", ["Unable to assess", "Something went wrong"])
def test_unusable_assessment_never_calls_writer(monkeypatch, reporting_data, outcome):
    create = Mock()
    monkeypatch.setattr(generator.openai, "create_response", create)
    with pytest.raises(ValueError, match="has no report"):
        generator.generate_report(replace(reporting_data, outcome=outcome), ASSESSMENT_DATE)
    create.assert_not_called()


def test_pdf_keeps_content_and_links_across_pages(monkeypatch, reporting_data, wording):
    create = Mock(return_value=_reply(wording))
    monkeypatch.setattr(generator.openai, "create_response", create)
    report = generator.generate_report(reporting_data, ASSESSMENT_DATE)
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

    create.assert_called_once()
    assert filename == "donapt_Maker_One_Unit_10_2026-12-12.pdf"
    with pymupdf.open(stream=content, filetype="pdf") as document:
        assert document.page_count > 1
        assert document[0].get_images()
        fonts = {font[3] for page in document for font in page.get_fonts()}
        assert {"Inter Regular", "Inter SemiBold", "Plus Jakarta Sans SemiBold"} <= fonts
        icons = {info["digest"] for page in document for info in page.get_image_info(hashes=True)
                 if info["width"] == info["height"] == 72}
        assert len(icons) == 5
        combined = unicodedata.normalize("NFKC", " ".join(
            " ".join(page.get_text().split()) for page in document
        ))
        assert combined.count("Equipment requirements") == len(wording["findings"])
        assert combined.index("Equipment overview") < combined.index("Assessment summary")
        assert combined.index("Recommended actions") < combined.index("Sources")
        assert "Assessment date: 2026-12-12" in combined
        assert electrical_text in combined
        assert "Mäkér / One" in combined
        assert report.notice in combined
        assert long_identifier in combined.replace(" ", "").replace("\u200b", "")
        assert all(combined.count(f"Detail{index:04d}.") == 1 for index in range(650))
        assert {link["uri"] for page in document for link in page.get_links()} == {report.sources[0].url}
        continuation_pages = 0
        for i, page in enumerate(document, 1):
            assert page.rect == pymupdf.paper_rect("a4")
            assert f"Page {i} of {document.page_count}" in page.get_text()
            assert "Generated by donapt" in page.get_text()
            assert page.get_text().count("Assessment date: 2026-12-12") == 1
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


def test_pdf_omits_empty_sources_and_null_description(monkeypatch, reporting_data, wording):
    monkeypatch.setattr(generator.openai, "create_response", Mock(return_value=_reply(wording)))
    report = generator.generate_report(replace(reporting_data, document_urls=()), ASSESSMENT_DATE)
    _, content = generate_pdf(report)
    assert report.sources == ()
    with pymupdf.open(stream=content, filetype="pdf") as document:
        combined = "\n".join(page.get_text() for page in document)
        assert "Sources" not in combined
        assert "null" not in combined
        assert not any(page.get_links() for page in document)


def test_pdf_keeps_label_and_first_content_line_together(monkeypatch, reporting_data, wording):
    monkeypatch.setattr(generator.openai, "create_response", Mock(return_value=_reply(wording)))
    report = generator.generate_report(reporting_data, ASSESSMENT_DATE)
    category = report.categories[0]
    rows = tuple(replace(category.findings[0], name=f"Finding {i}",
                         equipment_requirements=f"Requirement number {i}.",
                         assessment=f"Assessment number {i}.") for i in range(65))
    report = replace(report, categories=(replace(category, findings=rows),))
    _, content = generate_pdf(report)
    with pymupdf.open(stream=content) as document:
        assert document.page_count > 1
        pages = [page.get_text() for page in document]
        for i in range(len(rows)):
            page = next(text for text in pages if f"Assessment number {i}." in text)
            assert f"Assessment\nAssessment number {i}." in page
            page = next(text for text in pages if f"Finding {i}\n" in text)
            assert f"Equipment requirements\nRequirement number {i}." in page
        separators = 0
        opening_findings = 0
        for page in document:
            rules = sorted(drawing["rect"].y0 for drawing in page.get_drawings()
                           if drawing["rect"].width > 450 and drawing["rect"].height == 0)
            separators += len(rules) - 2
            blocks = [block for block in page.get_text("blocks") if rules[0] < block[1] < rules[-1]]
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


def test_packaging_declares_all_local_pdf_resources():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assets = root / "backend" / "assets"
    package_data = project["tool"]["setuptools"]["package-data"]["backend.assets"]
    included = {file.name for pattern in package_data for file in assets.glob(pattern)}
    assert included == {
        "donapt-logo-dark.png", "donapt-logo-light.png",
        "Inter-Regular.ttf", "Inter-SemiBold.ttf", "PlusJakartaSans-SemiBold.ttf",
        "circle-check.svg", "circle-x.svg", "circle-help.svg", "triangle-alert.svg",
        "file-text.svg", "external-link.svg", "README.md",
        "Inter-LICENSE.txt", "PlusJakartaSans-LICENSE.txt", "Lucide-LICENSE.txt", "Feather-LICENSE.txt",
    }
