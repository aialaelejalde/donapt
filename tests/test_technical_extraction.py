"""Tests document retrieval, technical extraction and validation."""


from dataclasses import replace
from decimal import Decimal
import json
from itertools import permutations
import multiprocessing
import os
from pathlib import Path
from runpy import run_path
from time import monotonic, sleep
from typing import get_args
from unittest.mock import Mock, call

import pymupdf
import pytest
from pydantic import TypeAdapter, ValidationError

from backend.document_identity.identity import DocumentIdentity
from backend.document_search.collection import AuthorizedDocument, LegalReviewResult
from backend.document_search.provenance import DocumentCandidate
from backend.legal_review.interpreter import PdfReview, WebReview
from backend.technical_extraction import extraction
from backend.technical_extraction import retrieval as r
from backend.technical_extraction.catalogue import (
    CATEGORIES, CONDITION_PARAMETERS, PARAMETERS, RETRIEVAL_QUERIES,
)
from backend.technical_extraction.schema import (
    TechnicalExtractionResult, TechnicalRequirement, Value, structured_output_schema,
)
from backend.technical_extraction.units import normalize_measurement, recognize_unit
from backend.technical_extraction.validation import DocumentarySource, validate_extraction


def requirement(**changes):
    return {
        "category": "power_supply",
        "parameter": "voltage",
        "value": {"type": "numeric", "value": 230, "unit": "VAC"},
        "obligation": "required",
        "applicability": "applicable",
        "models": ["A-12"],
        "component": None,
        "subject": None,
        "conditions": [],
        "alternative_group": None,
        "alternative_option": None,
        "conflict_group": None,
        "evidence": [{"document_id": "doc_1", "page": 2, "quote": "Input: 230 VAC."}],
        **changes,
    }


def test_catalogue_and_query_priorities():
    assert set(CATEGORIES) == {parameter.category for parameter in PARAMETERS.values()}
    assert len(PARAMETERS) == 93
    assert {key for key, parameter in PARAMETERS.items() if parameter.essential} == {
        "electricity_required", "voltage", "frequency", "current_type",
        "operating_temperature", "operating_humidity", "operating_altitude",
        "specific_installation_required", "water_supply_required",
        "accessories_required", "consumables_required", "periodic_maintenance_required",
        "specialised_technician_required", "cleaning_required", "disinfection_required",
        "sterilisation_required", "training_required", "service_life", "pre_use_inspection_required",
    }
    assert len(RETRIEVAL_QUERIES) == 23
    assert [query.topic for query in RETRIEVAL_QUERIES if not query.essential] == [
        "Continuity and backup", "Other environment", "Gases and auxiliary services",
    ]
    assert [query.topic for query in RETRIEVAL_QUERIES if query.include_model] == [
        "Model and variant scope",
    ]
    assert all(query.endswith(" GE  620/A1") for query in RETRIEVAL_QUERIES[21].for_model("GE  620/A1"))


def test_independent_environmental_conditions():
    for parameter in ("temperature_control", "humidity_control"):
        assert CONDITION_PARAMETERS[parameter].choices == ("yes", "no")
    assert "environmental_control" not in CONDITION_PARAMETERS
    conditions = [
        {"type": "structured", "parameter": "temperature_control", "value": {"type": "choice", "value": "yes"}},
        {"type": "structured", "parameter": "humidity_control", "value": {"type": "choice", "value": "no"}},
        {"type": "text", "value": "When operating on backup power."},
    ]
    assert TechnicalRequirement.model_validate(requirement(conditions=conditions)).model_dump()["conditions"] == conditions


@pytest.mark.parametrize("value", [
    {"type": "choice", "value": "yes"},
    {"type": "unknown"},
    {"type": "numeric", "value": 2500, "unit": "m"},
    {"type": "range", "min": {"value": 2000, "unit": "m", "inclusive": False}, "max": None},
    {"type": "set", "values": [{"value": 0.11, "unit": "kV"}, {"value": 230, "unit": "V"}]},
    {"type": "text", "value": "After servicing."},
])
def test_six_value_forms_preserve_source_fields(value):
    assert TypeAdapter(Value).validate_python(value).model_dump() == value


@pytest.mark.parametrize("value", [
    {"type": "numeric", "value": True, "unit": "V"},
    {"type": "numeric", "value": "230", "unit": "V"},
    {"type": "numeric", "value": float("inf"), "unit": "V"},
    {"type": "numeric", "value": 230},
    {"type": "range", "min": None, "max": None},
    {"type": "range", "min": {"value": 5, "unit": "°C", "inclusive": 1}, "max": None},
    {"type": "set", "values": []},
    {"type": "unknown", "value": None},
])
def test_rejects_malformed_values(value):
    with pytest.raises(ValidationError):
        TypeAdapter(Value).validate_python(value)


@pytest.mark.parametrize("changes", [
    {"category": "environmental_conditions"},
    {"value": {"type": "choice", "value": "yes"}},
    {"parameter": "current_type", "value": {"type": "choice", "value": "AC/DC"}},
    {"parameter": "other_requirement", "value": {"type": "unknown"}, "obligation": None},
    {"value": {"type": "unknown"}},
    {"value": {"type": "numeric", "value": 230, "unit": None}},
    {"evidence": []},
    {"evidence": [{"document_id": "doc_1", "page": False, "quote": "230 VAC"}]},
    {"alternative_group": "G1"},
    {"conditions": [
        {"type": "structured", "parameter": "environmental_control", "value": {"type": "choice", "value": "yes"}},
    ]},
    {"conditions": [
        {"type": "structured", "parameter": "temperature_control", "value": {"type": "choice", "value": "unknown"}},
    ]},
    {"conditions": [
        {"type": "structured", "parameter": "altitude", "value": {"type": "choice", "value": "yes"}},
    ]},
    {"validation_status": "accepted"},
])
def test_rejects_invalid_requirement_contract(changes):
    with pytest.raises(ValidationError):
        TechnicalRequirement.model_validate(requirement(**changes))


def test_unknown_requirement_cannot_contain_evidence():
    with pytest.raises(ValidationError, match="An unknown requirement cannot contain evidence"):
        TechnicalRequirement.model_validate(requirement(value={"type": "unknown"}, obligation=None))


def test_cycle_count_unknown_and_additional_requirement():
    cycle_value = {"type": "numeric", "value": 500, "unit": None}
    cycle = TechnicalRequirement.model_validate(requirement(
        parameter="usage_cycles_limit", category="equipment_condition_and_service_life", value=cycle_value,
    ))
    assert cycle.value.model_dump() == cycle_value
    unknown = TechnicalRequirement.model_validate(requirement(
        value={"type": "unknown"}, evidence=[], obligation=None,
    ))
    assert unknown.value.type == "unknown"
    extra = TechnicalRequirement.model_validate(requirement(
        parameter="radiation_shielding", category="infrastructure_and_installation",
        value={"type": "text", "value": "Use a shielded installation."},
    ))
    assert extra.parameter == "radiation_shielding"


def test_response_overview_and_title_contract():
    fact = {"value": "unknown", "evidence": []}
    source = {"document_id": "doc_1", "title": "A-12 — Documentation", "title_type": "descriptive", "evidence": []}
    data = {"equipment": {"type": fact, "description": fact}, "sources": [source], "requirements": [requirement()]}
    assert TechnicalExtractionResult.model_validate(data).model_dump() == data
    with pytest.raises(ValidationError):
        TechnicalExtractionResult.model_validate({**data, "sources": [{**source, "title_type": "original"}]})


def test_generated_schema_has_required_closed_objects_and_supported_unions():
    schema = structured_output_schema()
    assert schema["type"] == "object"
    assert set(schema["required"]) == {"equipment", "sources", "requirements"}
    for definition in (schema, *schema["$defs"].values()):
        assert definition["additionalProperties"] is False
        assert set(definition["properties"]) == set(definition["required"])
    requirement_properties = schema["$defs"]["TechnicalRequirement"]["properties"]
    assert {"type": "null"} in requirement_properties["subject"]["anyOf"]
    assert len(requirement_properties["value"]["anyOf"]) == len(get_args(Value)) == 6
    numeric_schema = schema["$defs"]["NumericValue"]["properties"]["value"]
    assert {variant["type"] for variant in numeric_schema["anyOf"]} == {"integer", "number"}
    assert "discriminator" not in str(schema) and "oneOf" not in str(schema)


@pytest.mark.parametrize("value, unit, quantity, expected, target", [
    (2.5, "km", "length", "2500", "m"),
    (0.5, "kW", "active_power", "500", "W"),
    (104, "°F", "temperature", "40", "°C"),
    (-40, "degrees F", "temperature", "-40", "°C"),
    (273.15, "K", "temperature", "0", "°C"),
    (120, "min", "time", "7200", "s"),
    (2, "hrs", "time", "7200", "s"),
    (1, "year", "time", "12", "months"),
    (230, " V AC ", "voltage", "230", "V"),
    (2.5, "litres/min", "volumetric_flow", "2.5", "L/min"),
    (500, None, "cycles", "500", "cycles"),
])
def test_unit_normalization(value, unit, quantity, expected, target):
    assert normalize_measurement(value, unit, quantity=quantity) == (Decimal(expected), target, quantity)


@pytest.mark.parametrize("unit, quantity", [
    ("W", "apparent_power"), ("A", "active_power"), ("Pa", "length"),
    ("MW", "active_power"), ("kWh", "active_power"), ("psi(g)", "pressure"),
    ("m", "time"), (None, "voltage"),
])
def test_units_reject_cross_dimension_or_unapproved_notation(unit, quantity):
    with pytest.raises(ValueError):
        recognize_unit(unit, quantity=quantity)


def test_calendar_months_are_not_normalized_to_fixed_seconds():
    assert normalize_measurement(1, "months").unit != normalize_measurement(30, "days").unit



def documentary_result(*requirements, original=None, supplied=None, equipment=None, sources=()):
    pages = original if original is not None else {2: "Input: 230 VAC."}
    unknown = {"value": "unknown", "evidence": []}
    return validate_extraction(
        {
            "requirements": list(requirements), "sources": list(sources),
            "equipment": equipment or {"type": unknown, "description": unknown},
        },
        {"doc_1": DocumentarySource(
            pages, supplied if supplied is not None else {page: (text,) for page, text in pages.items()},
        )},
        model="A-12",
    )


def citation(quote, *, page=2, document_id="doc_1"):
    return {"document_id": document_id, "page": page, "quote": quote}


@pytest.mark.parametrize(("evidence", "supplied", "reason"), [
    (citation("Input: 230 VAC.", document_id="foreign"), None, "ineligible"),
    (citation("Input: 230 VAC.", page=3), None, "page does not exist"),
    (citation("input: 230 VAC."), None, "not literal"),
    (citation("Input 230 VAC."), None, "not literal"),
    (citation("Input: 230 VAC."), {2: ("Input:", "230 VAC.")}, "single original fragment"),
    (citation("Input: 230 VAC."), {}, "single original fragment"),
])
def test_local_evidence_rejection_preserves_other_facts(evidence, supplied, reason):
    pages = {2: "Input: 230 VAC.", 4: "Specialist training is required."}
    if supplied is not None:
        supplied = {**supplied, 4: (pages[4],)}
    invalid = requirement(evidence=[evidence])
    valid = requirement(
        category="staff_training", parameter="training_required",
        value={"type": "choice", "value": "yes"}, evidence=[citation(pages[4], page=4)],
    )
    result = documentary_result(invalid, valid, original=pages, supplied=supplied)
    assert result.diagnostics[0].record == invalid
    assert reason in result.diagnostics[0].reason
    assert next(item for item in result.requirements if item.parameter == "voltage").value.type == "unknown"
    assert next(item for item in result.requirements if item.parameter == "training_required").value.value == "yes"


def test_invalid_second_quote_rejects_whole_requirement():
    fact = requirement(evidence=[citation("Input: 230 VAC."), citation("Not in the PDF.")])
    result = documentary_result(fact)
    assert len(result.diagnostics) == 1
    assert all(not item.evidence for item in result.requirements)


@pytest.mark.parametrize(("quote", "value", "unit", "valid"), [
    ("Input: 230VAC.", 230, "VAC", True),
    ("Input:\n230   VAC.", 230, "VAC", True),
    ("Input: 230 V AC.", 230, "VAC", True),
    ("Input: 230 VDC.", 230, "VAC", False),
    ("Input: 0,23 kV.", 0.23, "kV", True),
    ("Input: 1 200 V.", 1200, "V", True),
    ("Input: 1,200.5 V.", 1200.5, "V", True),
    ("Input: 1,200 V.", 1200, "V", False),
    ("Input: 0.230 kV.", 230, "V", False),
    ("Input: 230 W and 48 V.", 230, "V", False),
    ("Input: 230 VA.", 230, "V", False),
    ("Input: 230 V.", 230, "W", False),
])
def test_numeric_evidence_binds_literal_values_to_units(quote, value, unit, valid):
    result = documentary_result(requirement(
        value={"type": "numeric", "value": value, "unit": unit}, evidence=[citation(quote)],
    ), original={2: quote})
    assert (not result.diagnostics) is valid


@pytest.mark.parametrize(("quote", "low", "high", "inclusive", "valid"), [
    ("Operating: −10–40 °C.", -10, 40, True, True),
    ("Operating: 5-40 °C.", 5, 40, True, True),
    ("Operating: 40 °C to 5 °C.", 40, 5, True, False),
    ("Operating: <40 °C.", None, 40, False, True),
    ("Operating: <40 °C.", None, 40, True, False),
    ("Operating: >40 °C.", None, 40, False, False),
])
def test_ranges_and_explicit_bound_direction(quote, low, high, inclusive, valid):
    item = requirement(
        category="environmental_conditions", parameter="operating_temperature",
        value={
            "type": "range", "min": {"value": low, "unit": "°C", "inclusive": True} if low is not None else None,
            "max": {"value": high, "unit": "°C", "inclusive": inclusive},
        }, evidence=[citation(quote)],
    )
    assert (not documentary_result(item, original={2: quote}).diagnostics) == valid


def test_conditions_and_range_endpoint_dimension_are_checked():
    quote = "35 °C above 2000 m."
    condition = {"type": "structured", "parameter": "altitude",
                 "value": {"type": "range", "min": {"value": 2000, "unit": "m", "inclusive": False}, "max": None}}
    item = requirement(
        category="environmental_conditions", parameter="operating_temperature",
        value={"type": "numeric", "value": 35, "unit": "°C"}, conditions=[condition],
        evidence=[citation(quote)],
    )
    assert not documentary_result(item, original={2: quote}).diagnostics
    condition["value"]["min"]["unit"] = "Hz"
    assert documentary_result(item, original={2: quote}).diagnostics


def test_equivalent_values_merge_evidence_and_replace_same_scope_unknown():
    pages = {2: "Input: 230 V.", 3: "Input: 0.23 kV."}
    first = requirement(value={"type": "numeric", "value": 230, "unit": "V"}, evidence=[citation(pages[2])])
    second = requirement(
        value={"type": "numeric", "value": 0.23, "unit": "kV"}, evidence=[citation(pages[3], page=3)],
    )
    unknown = requirement(value={"type": "unknown"}, obligation=None, evidence=[])
    result = documentary_result(first, second, first, unknown, original=pages)
    values = [item for item in result.requirements if item.parameter == "voltage"]
    assert len(values) == 1
    assert values[0].value.unit == "V"
    assert [item.quote for item in values[0].evidence] == list(pages.values())


def test_independent_option_survives_rejection_of_another_option_member():
    a = requirement(alternative_group="G1", alternative_option="A")
    b = requirement(alternative_group="G1", alternative_option="B")
    invalid = requirement(
        alternative_group="G1", alternative_option="A", parameter="frequency",
        value={"type": "numeric", "value": 60, "unit": "Hz"},
    )
    result = documentary_result(a, b, invalid)
    assert result.incomplete_options == {("G1", "A")}
    assert {item.alternative_option for item in result.requirements if item.alternative_group == "G1"} == {"A", "B"}


def test_incompatible_scopes_do_not_conflict_and_comparable_values_are_retained():
    page = "Input: 230 VAC. Input: 240 VAC."
    first = requirement()
    second = requirement(
        value={"type": "numeric", "value": 240, "unit": "VAC"}, evidence=[citation("Input: 240 VAC.")],
    )
    other = {**second, "subject": "External adapter"}
    result = documentary_result(first, second, other, original={2: page})
    values = [item for item in result.requirements if item.parameter == "voltage"]
    assert [item.value.value for item in values] == [230, 240, 240]
    assert values[0].conflict_group == values[1].conflict_group == "C1"
    assert values[2].conflict_group is None


def test_rejected_conflict_member_leaves_diagnostic_not_a_resolved_conflict():
    first = requirement(conflict_group="reported")
    second = requirement(conflict_group="reported", evidence=[citation("Input: 240 VAC.")])
    result = documentary_result(first, second)
    assert next(item for item in result.requirements if item.parameter == "voltage").conflict_group is None
    assert any(item.location == "conflict_group" and item.record == "reported" for item in result.diagnostics)


def test_equivalent_records_connect_explicit_conflicts_regardless_of_order():
    quotes = {2: "Input: 230 VAC.", 3: "Supply: 230 VAC.", 4: "Input: 240 VAC.", 5: "Input: 250 VAC."}
    records = [
        requirement(
            conflict_group=group, obligation=obligation,
            value={"type": "numeric", "value": voltage, "unit": "VAC"},
            evidence=[citation(quotes[page], page=page)],
        )
        for group, obligation, voltage, page in (
            ("G1", "required", 230, 2), ("G2", "required", 230, 3),
            ("G1", "recommended", 240, 4), ("G2", "recommended", 250, 5),
        )
    ]
    for ordering in permutations(records):
        result = documentary_result(*ordering, original=quotes)
        values = {item.value.value: item for item in result.requirements if item.parameter == "voltage"}
        assert set(values) == {230, 240, 250}
        assert {item.conflict_group for item in values.values()} == {"G1"}
        assert {item.page for item in values[230].evidence} == {2, 3}
        assert not result.diagnostics


def test_explicit_group_does_not_link_different_subjects():
    result = documentary_result(
        requirement(conflict_group="reported"),
        requirement(conflict_group="reported", subject="External adapter",
                    value={"type": "numeric", "value": 240, "unit": "VAC"},
                    evidence=[citation("Input: 240 VAC.")]),
        original={2: "Input: 230 VAC. Input: 240 VAC."},
    )
    assert all(item.conflict_group is None for item in result.requirements)
    assert [item.record for item in result.diagnostics if item.location == "conflict_group"] == ["reported"]


def test_rejected_scoped_essential_is_not_replaced_by_a_different_subject():
    valid = requirement(subject="Main supply")
    invalid = requirement(subject="External adapter", evidence=[citation("Unsupported.")])
    result = documentary_result(valid, invalid)
    assert {
        (item.subject, item.value.type) for item in result.requirements if item.parameter == "voltage"
    } == {("Main supply", "numeric"), ("External adapter", "unknown")}


def test_discrete_values_share_a_trailing_unit_but_are_not_a_range():
    quote = "Input: 110/230 V."
    values = [{"value": 110, "unit": "V"}, {"value": 230, "unit": "V"}]
    discrete = requirement(value={"type": "set", "values": values}, evidence=[citation(quote)])
    continuous = requirement(value={
        "type": "range", "min": {**values[0], "inclusive": True}, "max": {**values[1], "inclusive": True},
    }, evidence=[citation(quote)])
    assert not documentary_result(discrete, original={2: quote}).diagnostics
    assert documentary_result(continuous, original={2: quote}).diagnostics


def test_confirmed_no_electricity_omits_inapplicable_essentials_not_other_unknowns():
    quote = "No electrical power required."
    item = requirement(parameter="electricity_required", models=[], value={"type": "choice", "value": "no"},
                       evidence=[citation(quote)])
    result = documentary_result(item, original={2: quote})
    parameters = {item.parameter for item in result.requirements}
    assert not parameters & {"voltage", "frequency", "current_type"}
    assert "training_required" in parameters
    assert "battery_present" not in parameters


def test_descriptions_and_titles_validate_independently():
    cover = "A-12\nUser Manual"
    evidence = [citation(cover, page=1)]
    equipment = {
        "type": {"value": "Oxygen concentrator", "evidence": [citation("Absent", page=2)]},
        "description": {"value": "Concentrates oxygen.", "evidence": [citation("Concentrates oxygen.")]},
    }
    source = {"document_id": "doc_1", "title": "A-12 — User Manual", "title_type": "original", "evidence": evidence}
    result = documentary_result(original={1: cover, 2: "Concentrates oxygen."}, equipment=equipment, sources=[source])
    assert result.equipment.type.value == "unknown"
    assert result.equipment.description.value == "Concentrates oxygen."
    assert result.sources[0].title_type == "original"
    rebuilt = documentary_result(original={1: cover}, sources=[{**source, "title": "A-12 — Maintenance Manual"}])
    assert rebuilt.sources[0].model_dump() == {
        "document_id": "doc_1", "title": "A-12 — Document", "title_type": "descriptive", "evidence": [],
    }
    assert rebuilt.diagnostics[0].location == "sources[0]"


def test_invalid_envelope_is_not_reported_as_documentary_absence():
    with pytest.raises(ValueError, match="response envelope"):
        validate_extraction({"requirements": []}, {}, model="A-12")


def _authorized(texts, *, table=False):
    with pymupdf.open() as pdf:
        for index, _ in enumerate(texts):
            page = pdf.new_page()
            if table and index == 0:
                for x in (50, 150, 250):
                    page.draw_line((x, 50), (x, 110))
                for y in (50, 80, 110):
                    page.draw_line((50, y), (250, y))
                for x, y, value in ((60, 70, "Model"), (160, 70, "Voltage"), (60, 100, "A"), (160, 100, "230 V")):
                    page.insert_text((x, y), value)
            else:
                page.insert_text((50, 80), "Not the upstream extracted text.")
        data = pdf.tobytes()
    pages = [{"page": i, "text": text, "origin": "native", "error": None}
             for i, text in enumerate(texts, 1)]
    return AuthorizedDocument(
        DocumentCandidate("https://example.test/a.pdf", "https://example.test/", "exact"),
        LegalReviewResult("authorized", WebReview("internal_review_required", None, {}),
                          pdf_review=PdfReview("authorized", pages=pages), pdf=data),
        DocumentIdentity("match", "Test fixture", []),
    )


def _doc(identifier, *texts):
    return r._Document(identifier, tuple(r._Page(i, text) for i, text in enumerate(texts, 1)))


def _rank(*pages):
    return (pages,) + ((),) * (len(r.RETRIEVAL_QUERIES) - 1)


def _count_pages(payload):
    return sum(len(doc["pages"]) for doc in payload)


def test_full_collection_bypass_counts_tables_but_uses_existing_text(monkeypatch):
    def no_retrieval(*_args):
        pytest.fail("A fitting collection must bypass both retrieval methods")

    monkeypatch.setattr(r, "_run_timed", no_retrieval)
    counted = []
    result = r.prepare_retrieval(
        [_authorized(["Previously extracted cover.", "Existing page two."], table=True)], "A",
        count_tokens=lambda payload: counted.append(payload) or 42, max_tokens=50,
    )
    assert counted == [result.payload()]
    cover, second = result.payload()[0]["pages"]
    assert tuple(tuple(cell for cell in row if cell) for row in cover["tables"][0]) == (
        ("Model", "Voltage"), ("A", "230 V"),
    )
    assert second["text"] == "Existing page two."
    assert result.evidence["doc_1"].supplied_text == {
        1: ("Previously extracted cover.",), 2: ("Existing page two.",),
    }


def test_empty_and_ineligible_collections_are_not_sent_to_the_counter():
    def no_count(_payload):
        pytest.fail("No eligible context may be counted")

    assert r.prepare_retrieval([], "A", count_tokens=no_count).input_tokens is None
    document = _authorized(["cover"])
    invalid = replace(document, identity=DocumentIdentity("mismatch", "test", []))
    with pytest.raises(r.RetrievalError, match="authorized, identity-matched"):
        r.prepare_retrieval([invalid], "A", count_tokens=no_count)


def test_invalid_count_cannot_trigger_retrieval_or_admission():
    with pytest.raises(r.RetrievalError, match="could not be verified"):
        r.prepare_retrieval([_authorized(["Cover."])], "A", count_tokens=lambda _: True)


def test_bm25_matches_complete_pages_in_each_document_in_real_worker():
    docs = (
        _doc("doc_1", "Cover", "Input voltage and accepted voltage ranges.", "Maintenance"),
        _doc("doc_2", "Voltage and mains supply."),
    )
    result = r._run_timed(r._bm25, 15, docs, ("input voltage", "nothing matches"))
    assert result == {"doc_1": ((2,), ()), "doc_2": ((1,), ())}


class _Tokenizer:

    def num_special_tokens_to_add(self, pair=False):
        return 2

    def __call__(self, text, **_kwargs):
        return {"offset_mapping": [match.span() for match in r.re.finditer(r"\S+", text)]}

    def encode(self, text, **_kwargs):
        return [0] * (len(text.split()) + 2)


def test_chunk_windows_and_overlap_remain_within_the_page():
    words = [f"word{i}" for i in range(400)]
    chunks = [item.split() for item in r._chunks(" ".join(words), _Tokenizer(), 256)]
    assert chunks == [words[:192], words[144:336], words[288:]]
    assert r._chunks("", _Tokenizer(), 256) == []
    with pytest.raises(ValueError, match="approved chunk window"):
        r._chunks("word", _Tokenizer(), 193)


def test_rrf_deduplicates_before_depth_cutoff_and_breaks_ties_by_page():
    assert r._fuse([2, 2, 1], [1, 2]) == [1, 2]
    ranked = r._fuse([1] * 100 + list(range(2, 70)), [])
    assert ranked == list(range(1, 51))


def test_priority_round_robin_and_adjacent_deduplication():
    docs = (_doc("doc_1", *["page"] * 9), _doc("doc_2", *["page"] * 9))
    lexical = {
        "doc_1": ((4, 6), (7,), (), (3, 5)) + ((),) * 19,
        "doc_2": _rank(4, 8),
    }
    selected = r._select_pages(docs, lexical, {})
    assert selected[:9] == (
        ("doc_1", 1), ("doc_2", 1), ("doc_1", 4), ("doc_2", 4), ("doc_1", 7),
        ("doc_1", 3), ("doc_1", 6), ("doc_2", 8), ("doc_1", 5),
    )
    assert ("doc_1", 8) in selected and ("doc_2", 9) in selected
    assert len(selected) == len(set(selected))


def test_hybrid_budget_trims_full_pages_in_priority_order(monkeypatch):
    def rank(worker, timeout, _docs, _queries):
        calls.append((worker, timeout))
        return {"doc_1": _rank(5, 3) if worker == r._bm25 else _rank(3, 5)}

    calls = []
    monkeypatch.setattr(r, "_run_timed", rank)
    result = r.prepare_retrieval([_authorized(["page"] * 7)], "A", count_tokens=_count_pages, max_tokens=3)
    assert calls == [(r._bm25, 15), (r._semantic, 60)]
    assert [page["page"] for page in result.payload()[0]["pages"]] == [1, 3, 5]
    assert set(result.evidence["doc_1"].supplied_text) == {1, 3, 5}
    assert set(result.evidence["doc_1"].original_text) == set(range(1, 8))
    assert result.input_tokens == 3


@pytest.mark.parametrize("failed", [r._bm25, r._semantic])
def test_one_failed_method_uses_surviving_rankings(monkeypatch, failed):
    def rank(worker, *_args):
        if worker == failed:
            raise TimeoutError("deadline exceeded")
        return {"doc_1": _rank(4, 6)}

    monkeypatch.setattr(r, "_run_timed", rank)
    result = r.prepare_retrieval([_authorized(["page"] * 7)], "A", count_tokens=_count_pages, max_tokens=2)
    assert [page["page"] for page in result.payload()[0]["pages"]] == [1, 4]
    assert len(result.diagnostics) == 1
    assert "deadline exceeded" in result.diagnostics[0]


def test_both_fail_and_over_budget_is_a_technical_error(monkeypatch):
    def fail(*_args):
        raise r.RetrievalError("simulated failure")

    monkeypatch.setattr(r, "_run_timed", fail)
    with pytest.raises(r.RetrievalError, match="Both retrieval methods failed"):
        r.prepare_retrieval([_authorized(["cover", "body"])], "A", count_tokens=_count_pages, max_tokens=1)


def test_missing_document_rankings_keep_that_document_complete_or_fail(monkeypatch):
    monkeypatch.setattr(r, "_run_timed", lambda *_args: {"doc_1": _rank(4)})
    docs = [_authorized(["page"] * 7), _authorized(["cover", "body"])]
    result = r.prepare_retrieval(docs, "A", count_tokens=_count_pages, max_tokens=4)
    assert [len(doc["pages"]) for doc in result.payload()] == [2, 2]
    assert any("Both retrieval methods failed for doc_2" in message for message in result.diagnostics)
    with pytest.raises(r.RetrievalError, match="Required covers or fallback"):
        r.prepare_retrieval(docs, "A", count_tokens=_count_pages, max_tokens=2)


def _block(pid_file):
    Path(pid_file).write_text(str(os.getpid()), encoding="ascii")
    sleep(120)


def test_worker_timeout_kills_started_process_and_next_channel_is_usable(tmp_path):
    pid_file = tmp_path / "pid"
    started = monotonic()
    with pytest.raises(TimeoutError, match="deadline"):
        r._run_timed(_block, 2, pid_file)
    assert monotonic() - started < 5
    pid = int(pid_file.read_text(encoding="ascii"))
    assert pid not in {child.pid for child in multiprocessing.active_children()}
    assert r._run_timed(len, 5, b"x" * (512 * 1024)) == 512 * 1024


def test_qdrant_local_ranks_distinct_pages_reuses_queries_and_closes(monkeypatch):
    from langchain_core.embeddings import Embeddings
    import qdrant_client

    calls = []

    class FixtureEmbeddings(Embeddings):
        def embed_documents(self, texts):
            calls.append(tuple(texts))
            return [[1.0, 0.0] if "voltage" in text else [0.0, 1.0] for text in texts]

        def embed_query(self, text):
            pytest.fail("Query vectors are built once with the approved query batch")

    class Encoder:
        tokenizer = _Tokenizer()
        max_seq_length = 256

        def get_sentence_embedding_dimension(self):
            return 2

    clients = []
    real_client = qdrant_client.QdrantClient

    def local_client(**kwargs):
        assert kwargs == {"location": ":memory:"}
        client = real_client(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(qdrant_client, "QdrantClient", local_client)
    docs = (
        _doc("doc_1", "voltage " * 400, "packaging", "electrical voltage"),
        _doc("doc_2", "packaging", "voltage"),
    )
    ranks = r._rank_vectors(docs, ("voltage", "packaging"), FixtureEmbeddings(), Encoder())
    assert ranks == {"doc_1": ((1, 3, 2), (2, 1, 3)), "doc_2": ((2, 1), (1, 2))}
    assert calls[0] == ("voltage", "packaging")
    assert [len(batch) for batch in calls] == [2, 5, 2]
    with pytest.raises(RuntimeError, match="closed"):
        clients[0].get_collections()


@pytest.mark.skipif(os.environ.get("DONAPT_TEST_MINILM") != "1", reason="requires the approved MiniLM cache")
def test_real_semantic_worker_uses_minilm_and_in_memory_qdrant():
    docs = (
        _doc("doc_1", "Packaging and paint colours.", "The electrical input voltage is 230 volts AC."),
        _doc("doc_2", "The electrical input voltage is 120 volts AC.", "The manual ships in a cardboard box."),
    )
    result = r._run_timed(r._semantic, 60, docs, ("Required electrical input voltage",))
    assert result == {"doc_1": ((2, 1),), "doc_2": ((1, 2),)}


def _extraction_response(*requirements):
    unknown = {"value": "unknown", "evidence": []}
    return {
        "status": "completed", "usage": {"input_tokens": 49_999, "output_tokens": 400},
        "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps({
            "equipment": {"type": unknown, "description": unknown},
            "sources": [], "requirements": list(requirements),
        })}]}],
    }


@pytest.fixture
def extraction_api(monkeypatch):
    api = Mock()
    api.count.return_value = 50_000
    api.generate.return_value = _extraction_response()
    monkeypatch.setattr(extraction, "count_input_tokens", api.count)
    monkeypatch.setattr(extraction, "run_timed", api.generate)
    return api


def test_joint_extraction_counts_and_sends_same_complete_request(extraction_api, monkeypatch, caplog):
    monkeypatch.setattr(r, "_run_timed", Mock(side_effect=AssertionError("Full collection fits.")))
    extraction_api.generate.return_value = _extraction_response(
        requirement(),
        requirement(evidence=[{"document_id": "doc_2", "page": 2, "quote": "Input: 230 VAC."}]),
    )
    documents = [
        _authorized(["A-12 manual", "Input: 230 VAC."], table=True),
        _authorized(["A-12 second manual", "Input: 230 VAC."]),
    ]

    with caplog.at_level("INFO", logger=extraction.__name__):
        result = extraction.extract_technical_requirements("Acme", "A-12", "specified", documents)

    payload = extraction_api.count.call_args.args[0]
    assert extraction_api.mock_calls == [
        call.count(payload), call.generate(extraction.create_response, 180, payload, 180),
    ]
    assert payload["model"] == "gpt-6-luna"
    assert payload["reasoning"] == {"effort": "medium"}
    assert payload["store"] is False
    assert payload["truncation"] == "disabled"
    assert payload["max_output_tokens"] == 24_000
    assert "tools" not in payload
    assert payload["text"]["format"]["schema"] == structured_output_schema()
    assert payload["text"]["format"]["strict"] is True
    assert "{{" not in payload["instructions"]
    assert all(f'"{key}"' in payload["instructions"] for key in (*PARAMETERS, *CONDITION_PARAMETERS))
    data = json.loads(payload["input"])
    assert set(data) == {"manufacturer", "model", "variant_status", "documents"}
    assert (data["manufacturer"], data["model"], data["variant_status"]) == ("Acme", "A-12", "specified")
    assert [doc["document_id"] for doc in data["documents"]] == ["doc_1", "doc_2"]
    assert [cell for cell in data["documents"][0]["pages"][0]["tables"][0][1] if cell] == ["A", "230 V"]
    voltage, = [item for item in result.requirements if item.parameter == "voltage"]
    assert [citation.document_id for citation in voltage.evidence] == ["doc_1", "doc_2"]
    assert "counted input tokens=50000" in caplog.text
    assert "'input_tokens': 49999" in caplog.text and "'output_tokens': 400" in caplog.text


def test_extraction_recounts_reduced_context_and_does_not_validate_unsent_pages(extraction_api, monkeypatch):
    documents = [_authorized(["A-12 cover", "Unsent", "General", "Input: 230 VAC.", "Appendix", "Last"])]
    rankings = Mock(return_value={"doc_1": _rank(4)})
    monkeypatch.setattr(r, "_run_timed", rankings)

    def count(payload):
        document, = json.loads(payload["input"])["documents"]
        return 50_000 if len(document["pages"]) <= 2 else 50_001

    extraction_api.count.side_effect = count
    extraction_api.generate.return_value = _extraction_response(
        requirement(evidence=[{"document_id": "doc_1", "page": 2, "quote": "Unsent"}]),
    )

    result = extraction.extract_technical_requirements("Acme", "A-12", "unknown", documents)

    assert [entry.args[:2] for entry in rankings.call_args_list] == [(r._bm25, 15), (r._semantic, 60)]
    payload = extraction_api.generate.call_args.args[2]
    assert payload in [entry.args[0] for entry in extraction_api.count.call_args_list]
    assert extraction_api.count.call_count <= 5
    document, = json.loads(payload["input"])["documents"]
    assert [page["page"] for page in document["pages"]] == [1, 4]
    assert all(item.value.type == "unknown" for item in result.requirements)
    assert any(item.location == "requirements[0]" for item in result.diagnostics)


def test_extraction_gates_count_and_generation_on_legal_review_and_identity(extraction_api):
    allowed = _authorized(["A-12 manual"])
    denied = replace(allowed, legal_review=replace(allowed.legal_review, decision="restricted"))
    unconfirmed = replace(allowed, identity=replace(allowed.identity, status="not_confirmed"))
    assert extraction.extract_technical_requirements("Acme", "A-12", "unknown", []) is None
    for rejected in (denied, unconfirmed):
        with pytest.raises(r.RetrievalError, match="authorized, identity-matched"):
            extraction.extract_technical_requirements("Acme", "A-12", "unknown", [allowed, rejected])
    assert extraction_api.mock_calls == []


@pytest.mark.parametrize("count", [None, RuntimeError("Counter unavailable.")])
def test_extraction_never_generates_if_count_cannot_be_verified(extraction_api, count):
    if isinstance(count, Exception):
        extraction_api.count.side_effect = count
    else:
        extraction_api.count.return_value = count
    with pytest.raises(RuntimeError):
        extraction.extract_technical_requirements("Acme", "A-12", "unknown", [_authorized(["A-12 manual"])])
    extraction_api.count.assert_called_once()
    extraction_api.generate.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
    {"usage": {"output_tokens": 24_000}},
    {"output": [{"type": "function_call"}]},
    {"output": [{"type": "message", "content": [{"type": "refusal"}]}]},
    {"output": [{"type": "message", "content": [{"type": "output_text", "text": '{"equipment":'}]}]},
    {"output": [{"type": "message", "content": [{"type": "output_text", "text": "[]"}]}]},
])
def test_unusable_extraction_is_an_error_not_an_unknown_result(extraction_api, changes, caplog):
    extraction_api.generate.return_value = {**_extraction_response(), **changes}
    with caplog.at_level("INFO", logger=extraction.__name__):
        with pytest.raises(ValueError):
            extraction.extract_technical_requirements("Acme", "A-12", "unknown", [_authorized(["A-12 manual"])])
    extraction_api.generate.assert_called_once()
    assert str(extraction_api.generate.return_value["usage"]) in caplog.text


def test_generation_timeout_records_unknown_usage_not_zero(extraction_api, caplog):
    extraction_api.generate.side_effect = TimeoutError("deadline exceeded")
    with caplog.at_level("INFO", logger=extraction.__name__):
        with pytest.raises(TimeoutError):
            extraction.extract_technical_requirements("Acme", "A-12", "unknown", [_authorized(["A-12 manual"])])
    assert "counted input tokens=50000" in caplog.text
    assert "reported usage: None" in caplog.text


def test_experiment_environment_distinguishes_cache_reference_and_snapshot(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[2] / "donapt_validation" / "technical_extraction" / "environment.py"
    if not script.is_file():
        pytest.skip("requires the sibling validation workspace")
    snapshot = run_path(str(script))["snapshot"]
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    model = tmp_path / "models--sentence-transformers--all-MiniLM-L6-v2"
    assert snapshot()["minilm"] == {"cached_main_revision": None, "snapshot_present": False}
    revision = "a" * 40
    (model / "refs").mkdir(parents=True)
    (model / "refs" / "main").write_text(revision, encoding="ascii")
    assert snapshot()["minilm"] == {"cached_main_revision": revision, "snapshot_present": False}
    config = model / "snapshots" / revision / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text("{}", encoding="ascii")
    assert snapshot()["minilm"] == {"cached_main_revision": revision, "snapshot_present": True}


def _blocked_generation(payload, timeout):
    _block(Path(json.loads(payload["input"])["manufacturer"]))


def test_technical_generation_deadline_terminates_local_worker(tmp_path, monkeypatch):
    pid_file = tmp_path / "generation_pid"
    monkeypatch.setattr(extraction, "count_input_tokens", Mock(return_value=100))
    monkeypatch.setattr(extraction, "create_response", _blocked_generation)
    monkeypatch.setattr(extraction, "TECHNICAL_EXTRACTION_TIMEOUT", 3)
    started = monotonic()

    with pytest.raises(TimeoutError, match="deadline"):
        extraction.extract_technical_requirements(str(pid_file), "A-12", "unknown", [_authorized(["A-12 manual"])])

    assert monotonic() - started < 6
    assert int(pid_file.read_text(encoding="ascii")) not in {child.pid for child in multiprocessing.active_children()}
