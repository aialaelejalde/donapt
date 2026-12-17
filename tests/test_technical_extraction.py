"""Tests document retrieval, technical extraction and validation."""


from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
import multiprocessing
import os
import re
from pathlib import Path
from runpy import run_path
from time import monotonic, sleep
from unittest.mock import Mock, call

import pymupdf
import pytest
from pydantic import TypeAdapter, ValidationError

from backend.compatibility import contextual_evaluation
from backend.compatibility.assessment import assess
from backend.compatibility.schema import AssessmentInput, ReviewedAnswers
from backend.document_identity.identity import DocumentIdentity
from backend.document_search.collection import AuthorizedDocument, LegalReviewResult
from backend.document_search.provenance import DocumentCandidate
from backend.legal_review.interpreter import PdfReview, WebReview
from backend.reporting import generator
from backend.settings import (
    TECHNICAL_EXTRACTION_MODEL, TECHNICAL_EXTRACTION_REASONING_EFFORT, TECHNICAL_EXTRACTION_TIMEOUT,
    TECHNICAL_INPUT_TOKENS, TECHNICAL_OUTPUT_TOKENS,
)
from backend.technical_extraction import extraction
from backend.technical_extraction import retrieval as r
from backend.technical_extraction.catalogue import (
    CATEGORIES, PARAMETERS, RETRIEVAL_QUERIES,
)
from backend.technical_extraction.schema import (
    TechnicalExtractionResult, TechnicalRequirement, Value, structured_output_schema,
)
from backend.technical_extraction.units import normalize_measurement, recognize_unit
from backend.technical_extraction.validation import DocumentarySource, UnusableExtractionError, validate_extraction


def requirement(**changes):
    return {
        "category": "power_supply",
        "parameter": "voltage",
        "value": {"type": "numeric", "value": 230, "unit": "VAC"},
        "obligation": "required",
        "applicability": "applicable",
        "models": [],
        "subject": None,
        "conditions": [],
        "alternative_group": None,
        "alternative_option": None,
        "conflict_group": None,
        "evidence": [{"document_id": "doc_1", "page": 2, "quote": "Input: 230 VAC."}],
        **changes,
    }


def test_catalogue_defines_essential_parameters_and_search_priorities():
    assert set(CATEGORIES) == {parameter.category for parameter in PARAMETERS.values()}
    assert {key for key, parameter in PARAMETERS.items() if parameter.quantity is not None} == {
        "voltage", "frequency", "operating_temperature", "operating_humidity", "operating_altitude",
    }
    assert set(PARAMETERS) == {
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
    scope_query, = [query for query in RETRIEVAL_QUERIES if query.include_model]
    assert scope_query.topic == "Model and variant scope"
    assert all(query.endswith(" GE  620/A1") for query in scope_query.for_model("GE  620/A1"))


@pytest.mark.parametrize("value", [
    {"type": "numeric", "value": 2500, "unit": "m", "tolerance": None},
    {"type": "range", "min": {"value": 2000, "unit": "m", "inclusive": False}, "max": None, "tolerance": None},
    {"type": "set", "values": [{"value": 0.11, "unit": "kV", "tolerance": None},
                               {"value": 230, "unit": "V", "tolerance": {"lower": 5, "upper": 10, "unit": "%"}}]},
])
def test_value_forms_preserve_source_fields(value):
    parsed = TypeAdapter(Value).validate_python(value)
    assert (parsed if isinstance(parsed, str) else parsed.model_dump()) == value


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
    {"value": "yes"},
    {"parameter": "current_type", "value": "AC/DC"},
    {"parameter": "other_requirement", "value": "unknown", "obligation": None},
    {"value": "unknown"},
    {"value": {"type": "numeric", "value": 230, "unit": None}},
    {"evidence": []},
    {"evidence": [{"document_id": "doc_1", "page": False, "quote": "230 VAC"}]},
    {"alternative_group": "G1"},
    {"conditions": [{"type": "text", "value": "Backup power"}]},
    {"conditions": ["  "]},
    {"component": "Adapter"},
    {"parameter": "active_power"},
    {"parameter": "custom_voltage"},
    {"validation_status": "accepted"},
])
def test_rejects_invalid_requirement_contract(changes):
    with pytest.raises(ValidationError):
        TechnicalRequirement.model_validate(requirement(**changes))


def test_unknown_requirement_cannot_contain_evidence():
    with pytest.raises(ValidationError, match="An unknown requirement cannot contain evidence"):
        TechnicalRequirement.model_validate(requirement(value="unknown", obligation=None))


def test_requirement_preserves_nonessential_cycle_count_and_accepts_unknown_essential():
    cycle_value = "Maximum 500 cycles under normal use."
    cycle = TechnicalRequirement.model_validate(requirement(
        parameter="usage_cycles_limit", category="equipment_condition_and_service_life", value=cycle_value,
    ))
    assert cycle.value == cycle_value
    unknown = TechnicalRequirement.model_validate(requirement(
        value="unknown", evidence=[], obligation=None,
    ))
    assert unknown.value == "unknown"


def test_response_accepts_legacy_values_without_tolerance():
    fact = {"value": "unknown", "evidence": []}
    source = {"document_id": "doc_1", "title": "A-12 — Documentation", "title_type": "descriptive", "evidence": []}
    data = {"equipment": {"type": fact, "description": fact}, "sources": [source], "requirements": [requirement()]}
    parsed = TechnicalExtractionResult.model_validate(data)
    assert parsed.requirements[0].value.tolerance is None
    data["requirements"][0]["value"]["tolerance"] = None
    assert parsed.model_dump() == data


def test_generated_schema_has_required_closed_objects_and_supported_unions():
    schema = structured_output_schema()
    assert schema["type"] == "object"
    assert set(schema["required"]) == {"equipment", "sources", "requirements"}
    for definition in (schema, *schema["$defs"].values()):
        assert definition["additionalProperties"] is False
        assert set(definition["properties"]) == set(definition["required"])
    requirement_properties = schema["$defs"]["TechnicalRequirement"]["properties"]
    assert {"type": "null"} in requirement_properties["subject"]["anyOf"]
    assert "component" not in requirement_properties
    assert requirement_properties["conditions"]["items"] == {"type": "string"}
    member_ref = schema["$defs"]["SetValue"]["properties"]["values"]["items"]["$ref"]
    member = schema["$defs"][member_ref.split("/")[-1]]
    assert member["properties"]["unit"]["type"] == "string"
    assert {"type": "null"} in member["properties"]["tolerance"]["anyOf"]
    value_forms = requirement_properties["value"]["anyOf"]
    assert {"type": "string"} in value_forms
    assert {form["$ref"].rsplit("/", 1)[-1] for form in value_forms if "$ref" in form} == {
        "NumericSpecification", "RangeValue", "SetValue",
    }
    numeric_schema = member["properties"]["value"]
    assert {variant["type"] for variant in numeric_schema["anyOf"]} == {"integer", "number"}
    assert all("discriminator" not in field and "oneOf" not in field
               for definition in (schema, *schema["$defs"].values())
               for field in definition["properties"].values())


@pytest.mark.parametrize("value, unit, quantity, expected, target", [
    (2.5, "km", "length", "2500", "m"),
    (104, "°F", "temperature", "40", "°C"),
    (-40, "degrees F", "temperature", "-40", "°C"),
    (273.15, "K", "temperature", "0", "°C"),
    (230, " V AC ", "voltage", "230", "V"),
    (0.05, "kHz", "frequency", "50", "Hz"),
    (90, "% RH", "relative_humidity", "90", "%"),
])
def test_normalize_measurement_converts_to_reference_unit(value, unit, quantity, expected, target):
    assert normalize_measurement(value, unit, quantity=quantity) == (Decimal(expected), target, quantity)


@pytest.mark.parametrize("unit, quantity, message", [
    ("W", "voltage", "Unrecognized unit"),
    ("Hz", "temperature", "does not measure"),
    ("", "voltage", "Unrecognized unit"),
], ids=["unrecognized", "wrong-quantity", "blank"])
def test_units_reject_cross_dimension_or_unapproved_notation(unit, quantity, message):
    with pytest.raises(ValueError, match=message):
        recognize_unit(unit, quantity=quantity)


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
        value="yes", evidence=[citation(pages[4], page=4)],
    )
    result = documentary_result(invalid, valid, original=pages, supplied=supplied)
    assert result.diagnostics[0].record == invalid
    assert reason in result.diagnostics[0].reason
    assert next(item for item in result.requirements if item.parameter == "voltage").value == "unknown"
    assert next(item for item in result.requirements if item.parameter == "training_required").value == "yes"


def test_invalid_second_quote_rejects_whole_requirement():
    fact = requirement(evidence=[citation("Input: 230 VAC."), citation("Not in the PDF.")])
    with pytest.raises(UnusableExtractionError) as rejected:
        documentary_result(fact)
    assert len(rejected.value.diagnostics) == 1
    assert rejected.value.diagnostics[0].record == fact


def test_empty_response_keeps_essential_requirements_unknown():
    result = documentary_result()
    assert not result.diagnostics
    assert {item.parameter for item in result.requirements} == set(PARAMETERS)
    assert all(item.value == "unknown" for item in result.requirements)


@pytest.mark.parametrize(("unit", "accepted"), [("VAC", True), ("volts AC", True), ("W", False), ("widget", False)])
def test_numeric_value_requires_an_admitted_unit_for_its_quantity(unit, accepted):
    row = requirement(value={"type": "numeric", "value": 230, "unit": unit})
    if accepted:
        assert not documentary_result(row).diagnostics
    else:
        with pytest.raises(UnusableExtractionError):
            documentary_result(row)


@pytest.mark.parametrize(("minimum", "accepted"), [(32, True), (122, False)])
def test_range_bounds_are_ordered_after_unit_conversion(minimum, accepted):
    row = requirement(
        category="environmental_conditions", parameter="operating_temperature",
        value={"type": "range", "min": {"value": minimum, "unit": "°F", "inclusive": True},
               "max": {"value": 40, "unit": "°C", "inclusive": True}},
    )
    if accepted:
        assert not documentary_result(row).diagnostics
    else:
        with pytest.raises(UnusableExtractionError, match="All proposed") as rejected:
            documentary_result(row)
        assert "minimum exceeds maximum" in rejected.value.diagnostics[0].reason


@pytest.mark.parametrize(("lower", "upper", "unit", "accepted"), [
    (3, 6, "V", True), (6, 6, "%", True), (6, 6, "W", False),
    (6, 6, "widget", False), (-6, 6, "V", False),
])
def test_tolerance_is_checked_as_structured_data(lower, upper, unit, accepted):
    row = requirement(value={"type": "numeric", "value": 230, "unit": "VAC",
                             "tolerance": {"lower": lower, "upper": upper, "unit": unit}})
    if accepted:
        assert not documentary_result(row).diagnostics
    else:
        with pytest.raises(UnusableExtractionError):
            documentary_result(row)


def test_range_keeps_its_tolerance_subject_and_conditions():
    quote = "10 to 20 V ± 2 V above 100 m."
    value = {"type": "range", "min": {"value": 10, "unit": "V", "inclusive": True},
             "max": {"value": 20, "unit": "V", "inclusive": True},
             "tolerance": {"lower": 2, "upper": 2, "unit": "V"}}
    row = requirement(
        value=value, evidence=[citation(quote)], subject="Adapter",
        conditions=["Above 100 m.", "On backup power."],
    )
    result = documentary_result(row, original={2: quote})
    assert not result.diagnostics
    assert result.requirements[0].subject == "Adapter"
    assert result.requirements[0].conditions == ["Above 100 m.", "On backup power."]
    assert result.requirements[0].value.model_dump() == value


def test_equal_tolerances_merge_evidence_but_distinct_tolerances_stay_in_conflict():
    pages = {2: "19 V ± 6 V", 3: "19 V ± 6000 mV", 4: "19 V ± 5 V"}
    rows = [
        requirement(
            conflict_group="documentary", value={"type": "numeric", "value": 19, "unit": "V",
                                                 "tolerance": {"lower": n, "upper": n, "unit": unit}},
            evidence=[citation(pages[page], page=page)],
        )
        for page, n, unit in ((2, 6, "V"), (3, 6000, "mV"), (4, 5, "V"))
    ]
    result = documentary_result(*rows, original=pages)
    assert not result.diagnostics
    values = [item for item in result.requirements if item.parameter == "voltage"]
    assert [item.value.tolerance.lower for item in values] == [6, 5]
    assert [len(item.evidence) for item in values] == [2, 1]
    assert {item.conflict_group for item in values} == {"documentary"}


def test_equivalent_values_merge_evidence_without_duplicate_quotes():
    pages = {2: "Input: 230 V.", 3: "Input: 0.23 kV."}
    first = requirement(value={"type": "numeric", "value": 230, "unit": "V"}, evidence=[citation(pages[2])])
    second = requirement(
        value={"type": "numeric", "value": 0.23, "unit": "kV"}, evidence=[citation(pages[3], page=3)],
    )
    result = documentary_result(first, second, first, original=pages)
    values = [item for item in result.requirements if item.parameter == "voltage"]
    assert len(values) == 1
    assert values[0].value.unit == "V"
    assert [item.quote for item in values[0].evidence] == list(pages.values())


def test_repeated_uncertain_unknown_does_not_create_generic_unknown():
    unknown = requirement(value="unknown", obligation=None, applicability="uncertain",
                          subject="External adapter", evidence=[])
    result = documentary_result(unknown, unknown)
    voltage = [item for item in result.requirements if item.parameter == "voltage"]
    assert voltage == [TechnicalRequirement.model_validate(unknown)]


def test_confirmed_value_replaces_unknown_only_in_its_own_scope():
    unknown = requirement(value="unknown", obligation=None, evidence=[])
    other_subject = {**unknown, "subject": "External adapter"}
    other_applicability = {**unknown, "applicability": "uncertain"}
    other_model = {**unknown, "models": ["A-12 Plus"]}
    other_conditions = {**unknown, "conditions": ["When running on a generator."]}
    result = documentary_result(
        unknown, other_subject, other_applicability, other_model, other_conditions, requirement(),
    )
    voltage = [item for item in result.requirements if item.parameter == "voltage"]
    assert voltage == list(map(TechnicalRequirement.model_validate, [
        other_subject, other_applicability, other_model, other_conditions, requirement(),
    ]))


def test_uncertain_value_without_unknown_still_leaves_essential_unconfirmed():
    result = documentary_result(requirement(applicability="uncertain"))
    voltage = [item for item in result.requirements if item.parameter == "voltage"]
    assert [(item.applicability, item.value if isinstance(item.value, str) else item.value.type) for item in voltage] == [
        ("uncertain", "numeric"), ("applicable", "unknown"),
    ]


def test_independent_option_survives_rejection_of_another_option_member():
    a = requirement(alternative_group="G1", alternative_option="A")
    b = requirement(alternative_group="G1", alternative_option="B")
    invalid = requirement(
        alternative_group="G1", alternative_option="A", parameter="frequency",
        value={"type": "numeric", "value": 60, "unit": "Hz"},
        evidence=[citation("Not in the PDF.")],
    )
    result = documentary_result(a, b, invalid)
    assert result.incomplete_options == {("G1", "A")}
    assert {item.alternative_option for item in result.requirements if item.alternative_group == "G1"} == {"A", "B"}


def test_redundant_unknown_does_not_make_a_confirmed_alternative_incomplete():
    a = requirement(alternative_group="G1", alternative_option="A")
    b = requirement(alternative_group="G1", alternative_option="B")
    unknown = {**a, "value": "unknown", "obligation": None, "evidence": []}
    result = documentary_result(unknown, a, b)
    assert not result.incomplete_options
    result_without_confirmation = documentary_result(unknown, b)
    assert result_without_confirmation.incomplete_options == {("G1", "A")}


def test_distinct_ungrouped_values_do_not_create_conflicts():
    page = "Input: 230 VAC. Input: 240 VAC."
    first = requirement()
    second = requirement(
        value={"type": "numeric", "value": 240, "unit": "VAC"}, evidence=[citation("Input: 240 VAC.")],
    )
    other = {**second, "subject": "External adapter"}
    result = documentary_result(first, second, other, original={2: page})
    values = [item for item in result.requirements if item.parameter == "voltage"]
    assert [item.value.value for item in values] == [230, 240, 240]
    assert all(item.conflict_group is None for item in values)


def test_rejected_conflict_member_leaves_diagnostic_not_a_resolved_conflict():
    first = requirement(conflict_group="reported")
    second = requirement(conflict_group="reported", evidence=[citation("Input: 240 VAC.")])
    result = documentary_result(first, second)
    assert next(item for item in result.requirements if item.parameter == "voltage").conflict_group is None
    assert any(item.location == "conflict_group" and item.record == {
        "group": "reported", "members": [first, second],
    } for item in result.diagnostics)


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
def test_equivalent_records_do_not_join_distinct_explicit_groups(reverse):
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
    result = documentary_result(*(reversed(records) if reverse else records), original=quotes)
    values = {(item.value.value, item.conflict_group): item for item in result.requirements
              if item.parameter == "voltage"}
    assert set(values) == {(230, "G1"), (240, "G1"), (230, "G2"), (250, "G2")}
    assert [item.page for item in values[230, "G1"].evidence] == [2]
    assert [item.page for item in values[230, "G2"].evidence] == [3]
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
    record, = [item.record for item in result.diagnostics if item.location == "conflict_group"]
    assert record["group"] == "reported"
    assert [item["subject"] for item in record["members"]] == [None, "External adapter"]


def test_rejected_scoped_essential_is_not_replaced_by_a_different_subject():
    valid = requirement(subject="Main supply")
    invalid = requirement(subject="External adapter", evidence=[citation("Unsupported.")])
    result = documentary_result(valid, invalid)
    assert {
        (item.subject, item.value if isinstance(item.value, str) else item.value.type)
        for item in result.requirements if item.parameter == "voltage"
    } == {("Main supply", "numeric"), ("External adapter", "unknown")}


def test_set_rejects_incompatible_structured_units():
    values = [{"value": 110, "unit": "V"}, {"value": 230, "unit": "Hz"}]
    row = requirement(value={"type": "set", "values": values})
    with pytest.raises(UnusableExtractionError):
        documentary_result(row)


def test_set_tolerances_validate_and_affect_equivalence():
    quote = "110 V ± 5%; 230 V ± 2 V."
    first = {"value": 110, "unit": "V", "tolerance": {"lower": 5, "upper": 5, "unit": "%"}}
    second = {"value": 230, "unit": "V", "tolerance": {"lower": 2, "upper": 2, "unit": "V"}}
    equivalent = {**second, "tolerance": {"lower": 2000, "upper": 2000, "unit": "mV"}}
    different = {**second, "tolerance": {"lower": 2, "upper": 3, "unit": "V"}}
    invalid = {**second, "tolerance": {"lower": 2, "upper": 2, "unit": "Hz"}}
    rows = [requirement(value={"type": "set", "values": values}, evidence=[citation(quote)]) for values in (
        [first, second], [equivalent, first], [first, different], [first, invalid],
    )]
    result = documentary_result(*rows, original={2: quote})
    diagnostic, = result.diagnostics
    assert diagnostic.location == "requirements[3]"
    assert "does not measure voltage" in diagnostic.reason
    voltage = [item.value for item in result.requirements if item.parameter == "voltage"]
    assert [item.values[1].tolerance.upper for item in voltage] == [2, 3]


@pytest.mark.parametrize("inclusive", [True, False], ids=["inclusive-becomes-numeric", "exclusive-is-rejected"])
def test_equal_range_bounds_normalize_or_are_rejected(inclusive):
    row = requirement(value={
        "type": "range", "min": {"value": 230, "unit": "V", "inclusive": True},
        "max": {"value": 0.23, "unit": "kV", "inclusive": inclusive},
        "tolerance": {"lower": 2, "upper": 3, "unit": "V"},
    })
    if inclusive:
        result = documentary_result(row)
        assert not result.diagnostics
        value = next(item.value for item in result.requirements if item.parameter == "voltage")
        assert value.model_dump() == {
            "type": "numeric", "value": 230, "unit": "V", "tolerance": {"lower": 2, "upper": 3, "unit": "V"},
        }
    else:
        with pytest.raises(UnusableExtractionError) as rejected:
            documentary_result(row)
        assert "excludes its only value" in rejected.value.diagnostics[0].reason


@pytest.mark.parametrize("upper_unit", ["VDC", "V"], ids=["explicit-dc-conflicts", "unqualified-is-accepted"])
def test_ac_range_rejects_explicit_dc_but_allows_unqualified_volts(upper_unit):
    row = requirement(value={
        "type": "range", "min": {"value": 100, "unit": "VAC", "inclusive": True},
        "max": {"value": 240, "unit": upper_unit, "inclusive": True},
    })
    if upper_unit == "VDC":
        with pytest.raises(UnusableExtractionError) as rejected:
            documentary_result(row)
        assert "incompatible AC and DC" in rejected.value.diagnostics[0].reason
    else:
        assert not documentary_result(row).diagnostics


def test_single_value_set_merges_with_numeric():
    member = {"value": 230, "unit": "VAC", "tolerance": {"lower": 5, "upper": 5, "unit": "%"}}
    result = documentary_result(requirement(value={"type": "set", "values": [member]}),
                                requirement(value={"type": "numeric", **member}))
    voltage, = [item.value for item in result.requirements if item.parameter == "voltage"]
    assert voltage.model_dump() == {"type": "numeric", **member}


def test_relative_and_absolute_humidity_tolerances_are_not_equivalent():
    rows = [requirement(
        category="environmental_conditions", parameter="operating_humidity",
        value={"type": "numeric", "value": 80, "unit": "% RH",
               "tolerance": {"lower": 5, "upper": 5, "unit": unit}},
    ) for unit in ("%", "% RH", "percentage points")]
    result = documentary_result(*rows)
    assert not result.diagnostics
    humidity = [item.value for item in result.requirements if item.parameter == "operating_humidity"]
    assert [value.tolerance.unit for value in humidity] == ["%", "% RH"]


@pytest.mark.parametrize("spacing", [" ", "\u202f"])
def test_letterspaced_cover_title_does_not_relax_literal_evidence(spacing):
    letters = spacing.join("PATIENTMONITORS")
    cover = f"BeneVision N12/N15/N17\n{letters}\nPerformance Speciﬁcations"
    title = "BeneVision N12/N15/N17 Patient Monitors — Performance Specifications"
    source = {"document_id": "doc_1", "title": title, "title_type": "original", "evidence": [citation(cover, page=1)]}
    assert documentary_result(original={1: cover}, sources=[source]).sources[0].title == title
    source["evidence"] = [citation("Patient Monitors", page=1)]
    invalid = documentary_result(original={1: cover}, sources=[source])
    assert invalid.sources[0].title_type == "descriptive"
    assert "not literal" in invalid.diagnostics[0].reason


@pytest.mark.parametrize(("scope", "other_scope"), [
    ({}, {"subject": "External adapter"}),
    ({"subject": "Main unit"}, {"subject": "External adapter"}),
    ({"alternative_group": "G1", "alternative_option": "A"},
     {"alternative_group": "G1", "alternative_option": "B"}),
], ids=["equipment", "component", "option"])
def test_no_electricity_omits_unknowns_only_in_the_confirmed_scope(scope, other_scope):
    quote = "No electrical power required."
    item = requirement(parameter="electricity_required", models=[], value="no",
                       evidence=[citation(quote)], **scope)
    unknown = requirement(value="unknown", obligation=None, evidence=[])
    result = documentary_result(item, {**unknown, **scope}, {**unknown, **other_scope}, original={2: quote})
    voltage, = [record for record in result.requirements if record.parameter == "voltage"]
    assert voltage == TechnicalRequirement.model_validate({**unknown, **other_scope})
    if scope:
        assert {"frequency", "current_type"} <= {record.parameter for record in result.requirements}
    else:
        assert not {"frequency", "current_type"} & {record.parameter for record in result.requirements}
    assert "training_required" in {record.parameter for record in result.requirements}


def test_invalid_equipment_type_does_not_discard_supported_description():
    equipment = {
        "type": {"value": "Oxygen concentrator", "evidence": [citation("Absent", page=2)]},
        "description": {"value": "Concentrates oxygen.", "evidence": [citation("Concentrates oxygen.")]},
    }
    result = documentary_result(original={2: "Concentrates oxygen."}, equipment=equipment)
    assert result.equipment.type.value == "unknown"
    assert result.equipment.description.value == "Concentrates oxygen."
    assert result.diagnostics[0].location == "equipment.type"


def test_invalid_envelope_is_not_reported_as_documentary_absence():
    with pytest.raises(ValueError, match="response envelope"):
        validate_extraction({"requirements": []}, {}, model="A-12")


_COVER_FRAGMENTS = ("User Manual", "Defibtech Automated External Defibrillator")
_ORIGINAL_TITLE = "Defibtech Automated External Defibrillator — User Manual"


@pytest.mark.parametrize(("title", "phrases", "accepted"), [
    (_ORIGINAL_TITLE, _COVER_FRAGMENTS, True),
    ("defibtech  automated external defibrillator / USER MANUAL", _COVER_FRAGMENTS, True),
    ("Defibtech User External Defibrillator", _COVER_FRAGMENTS, False),
    ("Defibtech Automated External Defibrillator — Service Manual", _COVER_FRAGMENTS, False),
    (_ORIGINAL_TITLE, ("User Manual for the device", "Product name: " + _COVER_FRAGMENTS[1]), True),
    (_ORIGINAL_TITLE, (), False),
    ("Safety instructions Safety instructions", ("Chapter 1: Safety instructions",), False),
], ids=["reordered", "formatting", "split-phrase", "invented-words", "longer-quotes", "no-evidence", "reused-quote"])
def test_original_title_is_kept_only_when_cover_quotes_support_it(title, phrases, accepted):
    cover = "\nFor comprehensive training on set-up,\n".join(phrases)
    record = {"document_id": "doc_1", "title": title,
              "title_type": "original", "evidence": [citation(phrase, page=1) for phrase in phrases]}
    result = documentary_result(original={1: cover}, sources=[record])
    source, = result.sources
    if accepted:
        assert (source.title, source.title_type) == (title, "original")
    else:
        assert (source.title, source.title_type, source.evidence) == ("A-12 — Document", "descriptive", [])
        assert result.diagnostics[0].location == "sources[0]"


def _authorized(texts, *, table=False, document_url=None):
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
                          pdf_review=PdfReview("authorized", pages=pages), pdf=data, document_url=document_url),
        DocumentIdentity("match", "Test fixture", []),
    )


def _doc(identifier, *texts):
    return r._Document(identifier, tuple(r._Page(i, text) for i, text in enumerate(texts, 1)))


def _rank(*pages):
    return (pages,) + ((),) * (len(r.RETRIEVAL_QUERIES) - 1)


def _count_pages(payload):
    return sum(len(doc["pages"]) for doc in payload)


@pytest.mark.parametrize("on_disk", [False, True], ids=["in-memory", "on-disk"])
def test_full_collection_counts_tables_but_preserves_original_text(monkeypatch, tmp_path, on_disk):
    def no_retrieval(*_args):
        pytest.fail("A fitting collection must bypass both retrieval methods")

    monkeypatch.setattr(r, "_run_timed", no_retrieval)
    document = _authorized(["Previously extracted cover.", "Existing page two."], table=True)
    if on_disk:
        path = tmp_path / "authorized.pdf"
        path.write_bytes(document.legal_review.pdf)
        document = replace(document, legal_review=replace(document.legal_review, pdf=None, pdf_path=path))
        monkeypatch.setattr(LegalReviewResult, "read_pdf", Mock(side_effect=AssertionError("Read in parent")))
    counted = []
    result = r.prepare_retrieval(
        [document], "A",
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


def test_table_reconstruction_reports_failed_page_without_discarding_other_tables(monkeypatch):
    find_tables = pymupdf.Page.find_tables

    def fail_on_second_page(page):
        if page.number == 1:
            raise RuntimeError("Cannot reconstruct this page")
        return find_tables(page)

    monkeypatch.setattr(pymupdf.Page, "find_tables", fail_on_second_page)
    document = _authorized(["Cover.", "Original page."], table=True)

    result = r.prepare_retrieval([document], "A", count_tokens=_count_pages)

    cover, second = result.payload()[0]["pages"]
    assert tuple(tuple(cell for cell in row if cell) for row in cover["tables"][0]) == (
        ("Model", "Voltage"), ("A", "230 V"),
    )
    assert second == {"page": 2, "text": "Original page."}
    assert result.diagnostics == ("Native table reconstruction failed: doc_1, page 2",)


def test_table_reconstruction_falls_back_to_original_text_on_timeout(monkeypatch):
    def timed_out(*_args):
        raise TimeoutError

    monkeypatch.setattr(r.pdf_isolation, "reconstruct_tables", timed_out)
    monkeypatch.setattr(r, "TECHNICAL_TABLE_TIMEOUT", 2)
    result = r.prepare_retrieval([_authorized(["Cover.", "Original page."])], "A", count_tokens=_count_pages)
    assert result.payload()[0]["pages"] == [{"page": 1, "text": "Cover."}, {"page": 2, "text": "Original page."}]
    assert result.diagnostics == ("Native table reconstruction timed out after 2 s; using original text",)


def test_bm25_matches_complete_pages_in_each_document():
    docs = (
        _doc("doc_1", "Cover", "Input voltage and accepted voltage ranges.", "Maintenance"),
        _doc("doc_2", "Voltage and mains supply."),
    )
    result = r._bm25(docs, ("input voltage", "nothing matches"))
    assert result == {"doc_1": ((2,), ()), "doc_2": ((1,), ())}


class _Tokenizer:

    def num_special_tokens_to_add(self, pair=False):
        return 2

    def __call__(self, text, **_kwargs):
        return {"offset_mapping": [match.span() for match in re.finditer(r"\S+", text)]}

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


def test_progressive_rankings_preserve_initial_priority_across_documents(monkeypatch):
    pages = ["full page"] * 20
    docs = (_doc("doc_1", *pages), _doc("doc_2", *pages))
    essential = next(i for i, query in enumerate(r.RETRIEVAL_QUERIES) if query.essential)
    conditional = next(i for i, query in enumerate(r.RETRIEVAL_QUERIES) if not query.essential)
    rankings = {}
    for doc in docs:
        topics = [()] * len(r.RETRIEVAL_QUERIES)
        topics[essential] = (3, 5, 15, 17)
        topics[conditional] = (8, 10, 15, 19)
        rankings[doc.identifier] = tuple(topics)
    order = r._select_pages(docs, rankings, rankings)
    expected_order = (
        *((doc.identifier, page) for page in (1, 3, 8, 5, 10) for doc in docs),
        *((doc.identifier, page) for neighbors in ((2, 4), (7, 9), (6,), (11,))
          for doc in docs for page in neighbors),
        *((doc.identifier, page) for page in (15, 17, 19) for doc in docs),
    )
    assert order == expected_order

    rank = Mock(return_value=rankings)
    monkeypatch.setattr(r, "_run_timed", rank)
    counter = Mock(side_effect=_count_pages)
    result = r.prepare_retrieval([_authorized(pages), _authorized(pages)], "A",
                                 count_tokens=counter, max_tokens=25)
    assert result.input_tokens == 25
    assert rank.call_count == 2
    assert counter.call_count < 10
    selected = {(doc["document_id"], page["page"]) for doc in result.payload() for page in doc["pages"]}
    assert selected == set(expected_order[:25])
    assert all([page["page"] for page in doc["pages"]] == sorted(page["page"] for page in doc["pages"])
               for doc in result.payload())


def test_hybrid_budget_trims_full_pages_in_priority_order(monkeypatch):
    def rank(worker, *_args):
        return {"doc_1": _rank(5, 3) if worker == r._bm25 else _rank(3, 5)}

    monkeypatch.setattr(r, "_run_timed", rank)
    result = r.prepare_retrieval([_authorized(["page"] * 7)], "A", count_tokens=_count_pages, max_tokens=3)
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


@pytest.mark.parametrize("have_rankings", [True, False], ids=["mandatory-cover", "full-text-fallback"])
def test_retrieval_recounts_mandatory_original_text_without_tables(monkeypatch, have_rankings):
    rankings = {"doc_1": _rank(2)} if have_rankings else {}
    monkeypatch.setattr(r, "_run_timed", Mock(return_value=rankings))
    expected_pages = [{"page": 1, "text": "Complete cover text."}]
    if not have_rankings:
        expected_pages.append({"page": 2, "text": "Complete body text."})

    def count(payload):
        pages = payload[0]["pages"]
        return len(pages) + 10 * sum("tables" in page for page in pages)

    counter = Mock(side_effect=count)
    result = r.prepare_retrieval(
        [_authorized(["Complete cover text.", "Complete body text."], table=True)],
        "A", count_tokens=counter, max_tokens=len(expected_pages),
    )
    assert result.payload()[0]["pages"] == expected_pages
    assert result.input_tokens == len(expected_pages)
    assert counter.call_args.args == (result.payload(),)


@pytest.mark.parametrize(("unranked", "diagnostic"), [
    ({}, "Both retrieval methods failed for doc_2"),
    ({"doc_2": _rank()}, "BM25 found no matches for doc_2"),
], ids=["worker-failure", "no-matches"])
def test_unranked_document_keeps_all_text_or_fails_when_it_cannot_fit(monkeypatch, unranked, diagnostic):
    monkeypatch.setattr(r, "_run_timed", lambda *_args: {"doc_1": _rank(4), **unranked})
    docs = [_authorized(["page"] * 7), _authorized(["cover", "body not ranked"])]
    result = r.prepare_retrieval(docs, "A", count_tokens=_count_pages, max_tokens=4)
    assert [page["text"] for page in result.payload()[1]["pages"]] == ["cover", "body not ranked"]
    assert len(result.payload()[0]["pages"]) == 2
    assert any(diagnostic in message for message in result.diagnostics)
    assert any("coverage unavailable" in message for message in result.diagnostics)
    with pytest.raises(r.RetrievalError, match="coverage unavailable for doc_2"):
        r.prepare_retrieval(docs, "A", count_tokens=_count_pages, max_tokens=2)


def _block(pid_file):
    Path(pid_file).write_text(str(os.getpid()), encoding="ascii")
    sleep(120)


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
    assert calls.count(("voltage", "packaging")) == 1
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
    api.count.return_value = TECHNICAL_INPUT_TOKENS
    api.generate.return_value = _extraction_response()
    monkeypatch.setattr(extraction, "count_input_tokens", api.count)
    monkeypatch.setattr(extraction, "run_timed", api.generate)
    return api


def test_manual_retry_reuses_preparation_but_checks_the_new_model_response(extraction_api):
    documents = [_authorized(["A-12 manual", "Input: 230 VAC."])]
    extraction_api.generate.side_effect = [
        _extraction_response(requirement(evidence=[citation("Unsupported citation.")])),
        _extraction_response(requirement()),
    ]
    cache = {}
    with extraction.retain_prepared_extraction(cache):
        with pytest.raises(UnusableExtractionError):
            extraction.extract_technical_requirements("Acme", "A-12", "specified", documents)
        result = extraction.extract_technical_requirements("Acme", "A-12", "specified", documents)

    extraction_api.count.assert_called_once()
    assert extraction_api.generate.call_count == 2
    voltage, = [item for item in result.requirements if item.parameter == "voltage"]
    assert [item.quote for item in voltage.evidence] == ["Input: 230 VAC."]


def test_joint_extraction_generates_from_the_counted_request(extraction_api, monkeypatch):
    monkeypatch.setattr(r, "_run_timed", Mock(side_effect=AssertionError("Full collection fits.")))
    extraction_api.generate.return_value = _extraction_response(
        requirement(),
        requirement(evidence=[{"document_id": "doc_2", "page": 2, "quote": "Input: 230 VAC."}]),
    )
    documents = [
        _authorized(["A-12 manual", "Input: 230 VAC."]),
        _authorized(["A-12 second manual", "Input: 230 VAC."]),
    ]

    result = extraction.extract_technical_requirements("Acme", "A-12", "specified", documents)

    payload = extraction_api.count.call_args.args[0]
    assert extraction_api.mock_calls == [
        call.count(payload),
        call.generate(extraction.create_response, TECHNICAL_EXTRACTION_TIMEOUT, payload, TECHNICAL_EXTRACTION_TIMEOUT),
    ]
    assert payload["model"] == TECHNICAL_EXTRACTION_MODEL
    assert payload["reasoning"] == {"effort": TECHNICAL_EXTRACTION_REASONING_EFFORT}
    assert payload["store"] is False
    assert payload["truncation"] == "disabled"
    assert payload["max_output_tokens"] == TECHNICAL_OUTPUT_TOKENS
    assert "tools" not in payload
    assert payload["text"]["format"]["schema"] == structured_output_schema()
    assert payload["text"]["format"]["strict"] is True
    assert "{{" not in payload["instructions"]
    _, _, catalogue_json = payload["instructions"].partition("Use the supplied technical catalogue:\n\n")
    catalogue, _ = json.JSONDecoder().raw_decode(catalogue_json)
    assert set(catalogue) == set(CATEGORIES)
    assert all(group["additional_guidance"] for group in catalogue.values())
    assert {name for group in catalogue.values() for name in group["essential"]} == set(PARAMETERS)
    supply = catalogue["power_supply"]["essential"]
    assert supply["voltage"] == {
        "description": PARAMETERS["voltage"].description,
        "formats": ["numeric", "range", "set"],
    }
    assert supply["current_type"]["allowed_values"] == ["AC", "DC", "both", "unknown"]
    data = json.loads(payload["input"])
    assert set(data) == {"manufacturer", "model", "variant_status", "documents"}
    assert (data["manufacturer"], data["model"], data["variant_status"]) == ("Acme", "A-12", "specified")
    assert [doc["document_id"] for doc in data["documents"]] == ["doc_1", "doc_2"]
    voltage, = [item for item in result.requirements if item.parameter == "voltage"]
    assert [citation.document_id for citation in voltage.evidence] == ["doc_1", "doc_2"]


def test_authorized_document_urls_reach_the_report_without_entering_model_requests(extraction_api, monkeypatch):
    first = "https://example.test/first.pdf"
    second = "https://example.test/second.pdf?revision=2&lang=en"
    extraction_api.generate.return_value = _extraction_response(
        requirement(evidence=[citation("Input: 230 VAC.", document_id="doc_2")]),
    )
    documents = [
        _authorized(["Unused guide"], document_url=first),
        _authorized(["A-12 manual", "Input: 230 VAC."], document_url=second),
    ]
    result = extraction.extract_technical_requirements("Acme", "A-12", "specified", documents)

    assert result.document_urls == (("doc_1", first), ("doc_2", second))
    for request in (extraction_api.count.call_args.args[0], extraction_api.generate.call_args.args[2]):
        assert first not in request["input"] and second not in request["input"]

    assessment_input = AssessmentInput(
        "Acme", "A-12", "specified", result,
        ReviewedAnswers(
            equipment_condition="used_functional", country="ES", locality="Bilbao",
            electricity_supply="reliable", main_source="grid", voltage=230, frequency=50,
            indoor_temperature_control="yes", indoor_humidity_control="yes", clean_water="unknown",
            cleaning_disinfection="unknown", sterilization="unknown", technical_maintenance="unknown",
            trained_staff="unknown",
        ),
        document_urls=result.document_urls,
    )
    monkeypatch.setattr(contextual_evaluation, "evaluate", Mock(return_value={
        "evaluations": [{
            "requirement_id": "R1", "status": "not_confirmed", "applicability": "applicable",
            "reason": "The supply needs confirmation.", "evidence": ["doc:R1:0"], "compatible_option": None,
        }],
        "deterministic_revisions": [],
    }))
    reporting_data = assess(assessment_input).reporting_data
    assert reporting_data.document_urls == (("doc_2", second),)
    assert [source.document_id for source in reporting_data.sources] == ["doc_2"]

    def write_report(request):
        assert first not in request["input"] and second not in request["input"]
        predefined_names = json.loads(request["input"])["predefined_public_names"]
        rows = [
            {
                "finding_ids": [finding.requirement_id],
                "name": None if finding.requirement_id in predefined_names else "Supply voltage",
                "equipment_requirements": "Example requirement.", "assessment": "Example finding.",
            }
            for finding in reporting_data.findings
        ]
        wording = {
            "equipment_description": None, "assessment_summary": "Example summary.",
            "findings": rows, "recommended_actions": [],
        }
        return {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(wording)}]},
        ]}

    monkeypatch.setattr(generator.openai, "create_response", write_report)
    report = generator.generate_report(reporting_data, date(2026, 12, 1))
    assert [(source.title, source.url) for source in report.sources] == [
        (reporting_data.sources[0].title, second),
    ]


def test_extraction_recounts_reduced_context_and_does_not_validate_unsent_pages(extraction_api, monkeypatch):
    documents = [_authorized(["A-12 cover", "Unsent", "General", "Input: 230 VAC.", "Appendix", "Last"])]
    rankings = Mock(return_value={"doc_1": _rank(4)})
    monkeypatch.setattr(r, "_run_timed", rankings)

    def count(payload):
        document, = json.loads(payload["input"])["documents"]
        return TECHNICAL_INPUT_TOKENS + (len(document["pages"]) > 2)

    extraction_api.count.side_effect = count
    extraction_api.generate.return_value = _extraction_response(
        requirement(evidence=[{"document_id": "doc_1", "page": 2, "quote": "Unsent"}]),
    )

    with pytest.raises(UnusableExtractionError) as rejected:
        extraction.extract_technical_requirements("Acme", "A-12", "unknown", documents)

    payload = extraction_api.generate.call_args.args[2]
    assert payload in [entry.args[0] for entry in extraction_api.count.call_args_list]
    assert extraction_api.count.call_count <= 5
    document, = json.loads(payload["input"])["documents"]
    assert [page["page"] for page in document["pages"]] == [1, 4]
    assert any(item.location == "requirements[0]" for item in rejected.value.diagnostics)


def test_extraction_gates_count_and_generation_on_legal_review_and_identity(extraction_api):
    allowed = _authorized(["A-12 manual"])
    denied = replace(allowed, legal_review=replace(allowed.legal_review, decision="restricted"))
    unconfirmed = replace(allowed, identity=replace(allowed.identity, status="not_confirmed"))
    mismatch = replace(allowed, identity=replace(allowed.identity, status="mismatch"))
    assert extraction.extract_technical_requirements("Acme", "A-12", "unknown", []) is None
    for rejected in (denied, unconfirmed, mismatch):
        with pytest.raises(r.RetrievalError, match="authorized, identity-matched"):
            extraction.extract_technical_requirements("Acme", "A-12", "unknown", [allowed, rejected])
    assert extraction_api.mock_calls == []


@pytest.mark.parametrize("count", [None, True, RuntimeError("Counter unavailable.")])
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
    {"usage": {"output_tokens": TECHNICAL_OUTPUT_TOKENS}},
    {"output": [{"type": "function_call"}]},
    {"output": [{"type": "message", "content": [{"type": "refusal"}]}]},
    {"output": [{"type": "message", "content": [{"type": "output_text", "text": '{"equipment":'}]}]},
    {"output": [{"type": "message", "content": [{"type": "output_text", "text": "[]"}]}]},
    {"output": [{"type": "message", "content": [{"type": "output_text", "text":
        '{"equipment":{"type":{"value":"unknown","evidence":[]},'
        '"description":{"value":"unknown","evidence":[]}},"sources":[],"requirements":[],"requirements":[]}'
    }]}]},
], ids=["incomplete", "output-limit", "tool-call", "refusal", "invalid-json", "invalid-envelope", "duplicate-keys"])
def test_unusable_extraction_is_an_error_not_an_unknown_result(extraction_api, changes):
    extraction_api.generate.return_value = {**_extraction_response(), **changes}
    with pytest.raises(ValueError):
        extraction.extract_technical_requirements("Acme", "A-12", "unknown", [_authorized(["A-12 manual"])])
    extraction_api.generate.assert_called_once()


def test_generation_logs_reported_usage_before_rejecting_incomplete_output(extraction_api, caplog):
    response = _extraction_response()
    extraction_api.generate.return_value = {**response, "status": "incomplete"}
    with caplog.at_level("INFO", logger=extraction.__name__):
        with pytest.raises(ValueError, match="did not complete"):
            extraction.extract_technical_requirements("Acme", "A-12", "unknown", [_authorized(["A-12 manual"])])
    assert f"counted input tokens={TECHNICAL_INPUT_TOKENS}" in caplog.text
    assert f"reported usage: {response['usage']}" in caplog.text


def test_generation_timeout_records_unknown_usage_not_zero(extraction_api, caplog):
    extraction_api.generate.side_effect = TimeoutError("deadline exceeded")
    with caplog.at_level("INFO", logger=extraction.__name__):
        with pytest.raises(TimeoutError):
            extraction.extract_technical_requirements("Acme", "A-12", "unknown", [_authorized(["A-12 manual"])])
    assert f"counted input tokens={TECHNICAL_INPUT_TOKENS}" in caplog.text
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
    monkeypatch.setattr(r, "_with_tables", lambda original, *_: original)
    documents = [_authorized(["A-12 manual"])]
    started = monotonic()

    with pytest.raises(TimeoutError, match="deadline"):
        extraction.extract_technical_requirements(str(pid_file), "A-12", "unknown", documents)

    assert monotonic() - started < 6
    assert int(pid_file.read_text(encoding="ascii")) not in {child.pid for child in multiprocessing.active_children()}
