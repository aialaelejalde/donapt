"""Tests document retrieval, technical extraction and validation."""


from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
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

from backend.compatibility import contextual_evaluation
from backend.compatibility.assessment import assess
from backend.document_identity.identity import DocumentIdentity
from backend.document_search.collection import AuthorizedDocument, LegalReviewResult
from backend.document_search.provenance import DocumentCandidate
from backend.legal_review.interpreter import PdfReview, WebReview
from backend.reporting import generator
from backend.settings import TECHNICAL_EXTRACTION_MODEL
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
from test_compatibility import inputs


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


def test_catalogue_and_query_priorities():
    assert set(CATEGORIES) == {parameter.category for parameter in PARAMETERS.values()}
    assert len(PARAMETERS) == 19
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
    assert [query.topic for query in RETRIEVAL_QUERIES if query.include_model] == [
        "Model and variant scope",
    ]
    assert all(query.endswith(" GE  620/A1") for query in RETRIEVAL_QUERIES[21].for_model("GE  620/A1"))


def test_requirement_preserves_independent_text_conditions_and_subject():
    conditions = ["When operating on backup power.", "Below 2000 m."]
    record = TechnicalRequirement.model_validate(requirement(conditions=conditions, subject="External adapter"))
    assert record.conditions == conditions
    assert record.subject == "External adapter"


@pytest.mark.parametrize("value", [
    "yes",
    "unknown",
    {"type": "numeric", "value": 2500, "unit": "m", "tolerance": None},
    {"type": "range", "min": {"value": 2000, "unit": "m", "inclusive": False}, "max": None, "tolerance": None},
    {"type": "set", "values": [{"value": 0.11, "unit": "kV", "tolerance": None},
                               {"value": 230, "unit": "V", "tolerance": {"lower": 5, "upper": 10, "unit": "%"}}]},
    "After servicing.",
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


def test_text_cycle_count_unknown_and_additional_requirement():
    cycle_value = "Maximum 500 cycles under normal use."
    cycle = TechnicalRequirement.model_validate(requirement(
        parameter="usage_cycles_limit", category="equipment_condition_and_service_life", value=cycle_value,
    ))
    assert cycle.value == cycle_value
    unknown = TechnicalRequirement.model_validate(requirement(
        value="unknown", evidence=[], obligation=None,
    ))
    assert unknown.value == "unknown"
    extra = TechnicalRequirement.model_validate(requirement(
        parameter="Radiation shielding", category="infrastructure_and_installation",
        value="Use a shielded installation.",
    ))
    assert extra.parameter == "Radiation shielding"


def test_response_overview_and_title_contract():
    fact = {"value": "unknown", "evidence": []}
    source = {"document_id": "doc_1", "title": "A-12 — Documentation", "title_type": "descriptive", "evidence": []}
    data = {"equipment": {"type": fact, "description": fact}, "sources": [source], "requirements": [requirement()]}
    parsed = TechnicalExtractionResult.model_validate(data)
    assert parsed.requirements[0].value.tolerance is None
    data["requirements"][0]["value"]["tolerance"] = None
    assert parsed.model_dump() == data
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
    assert "component" not in requirement_properties
    assert requirement_properties["conditions"]["items"] == {"type": "string"}
    member_ref = schema["$defs"]["SetValue"]["properties"]["values"]["items"]["$ref"]
    member = schema["$defs"][member_ref.split("/")[-1]]
    assert member["properties"]["unit"]["type"] == "string"
    assert {"type": "null"} in member["properties"]["tolerance"]["anyOf"]
    assert len(requirement_properties["value"]["anyOf"]) == len(get_args(Value)) == 4
    numeric_schema = member["properties"]["value"]
    assert {variant["type"] for variant in numeric_schema["anyOf"]} == {"integer", "number"}
    assert "discriminator" not in str(schema) and "oneOf" not in str(schema)


@pytest.mark.parametrize("value, unit, quantity, expected, target", [
    (2.5, "km", "length", "2500", "m"),
    (104, "°F", "temperature", "40", "°C"),
    (-40, "degrees F", "temperature", "-40", "°C"),
    (273.15, "K", "temperature", "0", "°C"),
    (230, " V AC ", "voltage", "230", "V"),
    (0.05, "kHz", "frequency", "50", "Hz"),
    (90, "% RH", "relative_humidity", "90", "%"),
])
def test_unit_normalization(value, unit, quantity, expected, target):
    assert normalize_measurement(value, unit, quantity=quantity) == (Decimal(expected), target, quantity)


@pytest.mark.parametrize("unit, quantity", [
    ("W", "voltage"), ("Pa", "length"), ("s", "frequency"), ("Hz", "temperature"), ("", "voltage"),
])
def test_units_reject_cross_dimension_or_unapproved_notation(unit, quantity):
    with pytest.raises(ValueError):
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
    assert not documentary_result().diagnostics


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


def test_range_tolerance_keeps_scope():
    quote = "10 to 20 V ± 2 V above 100 m."
    value = {"type": "range", "min": {"value": 10, "unit": "V", "inclusive": True},
             "max": {"value": 20, "unit": "V", "inclusive": True},
             "tolerance": {"lower": 2, "upper": 2, "unit": "V"}}
    row = requirement(
        value=value, evidence=[citation(quote)], subject="Adapter",
        conditions=["Above 100 m."],
    )
    result = documentary_result(row, original={2: quote})
    assert not result.diagnostics
    assert result.requirements[0].subject == "Adapter"
    assert result.requirements[0].conditions == ["Above 100 m."]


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


def test_equivalent_values_merge_evidence_and_replace_same_scope_unknown():
    pages = {2: "Input: 230 V.", 3: "Input: 0.23 kV."}
    first = requirement(value={"type": "numeric", "value": 230, "unit": "V"}, evidence=[citation(pages[2])])
    second = requirement(
        value={"type": "numeric", "value": 0.23, "unit": "kV"}, evidence=[citation(pages[3], page=3)],
    )
    unknown = requirement(value="unknown", obligation=None, evidence=[])
    result = documentary_result(first, second, first, unknown, original=pages)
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


def test_equivalent_records_do_not_join_distinct_explicit_groups():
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
    for ordering in (records, list(reversed(records))):
        result = documentary_result(*ordering, original=quotes)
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
    assert len(result.diagnostics) == 1
    voltage = [item.value for item in result.requirements if item.parameter == "voltage"]
    assert [item.values[1].tolerance.upper for item in voltage] == [2, 3]


@pytest.mark.parametrize("inclusive", [True, False])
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


def test_range_rejects_mixed_ac_dc_units():
    row = requirement(value={
        "type": "range", "min": {"value": 100, "unit": "VAC", "inclusive": True},
        "max": {"value": 240, "unit": "VDC", "inclusive": True},
    })
    with pytest.raises(UnusableExtractionError) as rejected:
        documentary_result(row)
    assert "incompatible AC and DC" in rejected.value.diagnostics[0].reason
    row["value"]["max"]["unit"] = "V"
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


def test_confirmed_no_electricity_omits_inapplicable_essentials_not_other_unknowns():
    quote = "No electrical power required."
    item = requirement(parameter="electricity_required", models=[], value="no",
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


@pytest.mark.parametrize(("title", "expected"), [
    ("Defibtech Automated External Defibrillator — User Manual", "original"),
    ("defibtech  automated external defibrillator / USER MANUAL", "original"),
    ("Defibtech User External Defibrillator", "descriptive"),
    ("Defibtech Automated External Defibrillator — Service Manual", "descriptive"),
])
def test_original_title_uses_complete_reordered_cover_fragments(title, expected):
    phrases = ("User Manual", "Defibtech Automated External Defibrillator")
    cover = "\nFor comprehensive training on set-up,\n".join(phrases)
    record = {"document_id": "doc_1", "title": title, "title_type": "original",
              "evidence": [citation(phrase, page=1) for phrase in phrases]}
    result = documentary_result(original={1: cover}, sources=[record])
    assert result.sources[0].title_type == expected


def test_original_title_can_use_contiguous_phrases_from_longer_cover_quotes():
    phrases = ("User Manual for the device", "Product name: Defibtech Automated External Defibrillator")
    cover = "\n".join(phrases)
    record = {"document_id": "doc_1", "title": "Defibtech Automated External Defibrillator — User Manual",
              "title_type": "original", "evidence": [citation(phrase, page=1) for phrase in phrases]}
    assert documentary_result(original={1: cover}, sources=[record]).sources[0].title_type == "original"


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


def _blocked_table_reconstruction(original, pdfs):
    sleep(120)


def test_table_timeout_falls_back_to_original_text_and_reaps_worker(monkeypatch):
    children = set(multiprocessing.active_children())
    monkeypatch.setattr(r, "_reconstruct_tables", _blocked_table_reconstruction)
    monkeypatch.setattr(r, "TECHNICAL_TABLE_TIMEOUT", 2)
    result = r.prepare_retrieval([_authorized(["Cover.", "Original page."])], "A", count_tokens=_count_pages)
    assert result.payload()[0]["pages"] == [{"page": 1, "text": "Cover."}, {"page": 2, "text": "Original page."}]
    assert result.diagnostics == ("Native table reconstruction timed out after 2 s; using original text",)
    assert set(multiprocessing.active_children()) == children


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
    assert [page for identifier, page in order if identifier == "doc_1"] == [
        1, 3, 8, 5, 10, 2, 4, 7, 9, 6, 11, 15, 17, 19,
    ]
    assert order[-6:] == tuple((doc.identifier, page) for page in (15, 17, 19) for doc in docs)
    assert len(order) == len(set(order))

    rank = Mock(return_value=rankings)
    monkeypatch.setattr(r, "_run_timed", rank)
    counter = Mock(side_effect=_count_pages)
    result = r.prepare_retrieval([_authorized(pages), _authorized(pages)], "A",
                                 count_tokens=counter, max_tokens=25)
    assert result.input_tokens == 25
    assert rank.call_count == 2
    assert counter.call_count < 10
    selected = {(doc["document_id"], page["page"]) for doc in result.payload() for page in doc["pages"]}
    assert selected == set(order[:25])
    assert all([page["page"] for page in doc["pages"]] == sorted(page["page"] for page in doc["pages"])
               for doc in result.payload())


def test_hybrid_budget_trims_full_pages_in_priority_order(monkeypatch):
    def rank(worker, timeout, _docs, _queries):
        calls.append((worker, timeout))
        return {"doc_1": _rank(5, 3) if worker == r._bm25 else _rank(3, 5)}

    calls = []
    monkeypatch.setattr(r, "_run_timed", rank)
    result = r.prepare_retrieval([_authorized(["page"] * 7)], "A", count_tokens=_count_pages, max_tokens=3)
    assert calls == [(r._bm25, 15), (r._semantic, 120)]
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


def test_empty_rankings_report_unavailable_coverage_and_use_full_text(monkeypatch):
    monkeypatch.setattr(r, "_run_timed", lambda *_args: {"doc_1": _rank(4), "doc_2": _rank()})
    docs = [_authorized(["page"] * 7), _authorized(["cover", "body not ranked"])]
    result = r.prepare_retrieval(docs, "A", count_tokens=_count_pages, max_tokens=4)
    assert [page["text"] for page in result.payload()[1]["pages"]] == ["cover", "body not ranked"]
    assert "BM25 found no matches for doc_2" in result.diagnostics
    assert any("coverage unavailable" in message for message in result.diagnostics)
    with pytest.raises(r.RetrievalError, match="coverage unavailable for doc_2"):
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
        call.count(payload), call.generate(extraction.create_response, 600, payload, 600),
    ]
    assert payload["model"] == TECHNICAL_EXTRACTION_MODEL
    assert payload["reasoning"] == {"effort": "high"}
    assert payload["store"] is False
    assert payload["truncation"] == "disabled"
    assert payload["max_output_tokens"] == 48_000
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
        "description": "Voltage of the external electrical power supply.",
        "formats": ["numeric", "range", "set"],
    }
    assert supply["current_type"]["allowed_values"] == ["AC", "DC", "both", "unknown"]
    data = json.loads(payload["input"])
    assert set(data) == {"manufacturer", "model", "variant_status", "documents"}
    assert (data["manufacturer"], data["model"], data["variant_status"]) == ("Acme", "A-12", "specified")
    assert [doc["document_id"] for doc in data["documents"]] == ["doc_1", "doc_2"]
    assert [cell for cell in data["documents"][0]["pages"][0]["tables"][0][1] if cell] == ["A", "230 V"]
    voltage, = [item for item in result.requirements if item.parameter == "voltage"]
    assert [citation.document_id for citation in voltage.evidence] == ["doc_1", "doc_2"]
    assert "counted input tokens=50000" in caplog.text
    assert "'input_tokens': 49999" in caplog.text and "'output_tokens': 400" in caplog.text


def test_document_urls_follow_assigned_ids_without_entering_model_requests(extraction_api, monkeypatch):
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

    assessment_input = replace(inputs([]), extraction=result, document_urls=result.document_urls)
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
        return 50_000 if len(document["pages"]) <= 2 else 50_001

    extraction_api.count.side_effect = count
    extraction_api.generate.return_value = _extraction_response(
        requirement(evidence=[{"document_id": "doc_1", "page": 2, "quote": "Unsent"}]),
    )

    with pytest.raises(UnusableExtractionError) as rejected:
        extraction.extract_technical_requirements("Acme", "A-12", "unknown", documents)

    assert [entry.args[:2] for entry in rankings.call_args_list] == [(r._bm25, 15), (r._semantic, 120)]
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
    {"usage": {"output_tokens": 48_000}},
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
    monkeypatch.setattr(r, "_with_tables", lambda original, *_: original)
    documents = [_authorized(["A-12 manual"])]
    started = monotonic()

    with pytest.raises(TimeoutError, match="deadline"):
        extraction.extract_technical_requirements(str(pid_file), "A-12", "unknown", documents)

    assert monotonic() - started < 6
    assert int(pid_file.read_text(encoding="ascii")) not in {child.pid for child in multiprocessing.active_children()}
