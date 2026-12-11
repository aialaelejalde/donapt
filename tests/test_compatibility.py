"""Tests compatibility rules and overall assessment outcomes."""


import json
import os
from pathlib import Path

import pytest

from backend.compatibility import contextual_evaluation
from backend.compatibility.assessment import assess
from backend.compatibility.schema import AssessmentInput, EnvironmentalData, ReviewedAnswers
from backend.technical_extraction.schema import DocumentSource, EquipmentOverview, TechnicalRequirement
from backend.technical_extraction.validation import ValidatedExtraction


def requirement(parameter="frequency", value=None, **changes):
    defaults = {
        "category": "power_supply", "parameter": parameter,
        "value": value if value is not None else {
            "type": "range", "min": {"value": 50, "unit": "Hz", "inclusive": True},
            "max": {"value": 60, "unit": "Hz", "inclusive": False},
        },
        "obligation": "required", "applicability": "applicable", "models": [],
        "subject": None, "conditions": [], "alternative_group": None,
        "alternative_option": None, "conflict_group": None,
        "evidence": [{"document_id": "D1", "page": 1, "quote": "Test specification."}],
    }
    return TechnicalRequirement.model_validate(defaults | changes)


def inputs(requirements, **changes):
    defaults = dict(
        equipment_condition="used_functional", country="ES", locality="Bilbao",
        electricity_supply="reliable", main_source="grid", voltage=230, frequency=50,
        indoor_temperature_control="yes", indoor_humidity_control="yes",
        clean_water="unknown", cleaning_disinfection="unknown", sterilization="unknown",
        technical_maintenance="unknown", trained_staff="unknown",
    )
    unknown = {"value": "unknown", "evidence": []}
    return AssessmentInput(
        "Maker", "Model", "specified", ValidatedExtraction(
            EquipmentOverview.model_validate({"type": unknown, "description": unknown}), (),
            tuple(requirements), frozenset(), (),
        ), ReviewedAnswers(**(defaults | changes)),
    )


def response(context):
    return {"evaluations": [
        dict(requirement_id=row["requirement_id"], applicability="applicable",
             status="not_confirmed", reason="More information is needed.", evidence=[],
             compatible_option=None)
        for row in context["assignments"]
    ], "contradictions": []}


def get(result, key="R1"):
    return next(row for row in result.findings if row.requirement_id == key)


@pytest.mark.parametrize(("frequency", "obligation", "expected"), [
    (50, "required", "compatible"), (60, "required", "incompatible"),
    (60, "recommended", "potential_risk"),
])
def test_frequency_range_and_precedence(frequency, obligation, expected):
    result = assess(inputs([requirement(obligation=obligation)], frequency=frequency))
    assert get(result).status == expected
    assert (result.outcome == "Incompatibilities identified") == (expected == "incompatible")


def test_isolated_different_value_and_missing_field_use_context(monkeypatch):
    monkeypatch.setattr(contextual_evaluation, "evaluate", response)
    record = requirement(value={"type": "numeric", "value": 50, "unit": "Hz"})
    assert get(assess(inputs([record]))).evaluated_by == "python"
    assert get(assess(inputs([record], frequency=60))).evaluated_by == "gpt"
    assert get(assess(inputs([record], frequency=None, facility_notes="The supply is 50 Hz."))).evaluated_by == "gpt"


def test_hidden_fields_and_notes_contradiction(monkeypatch):
    def contextual(context):
        assert not {"voltage", "frequency", "main_source", "backup_power"} & context["visible_answers"].keys()
        assert "form:voltage" not in context["evidence"]
        return {"evaluations": [], "contradictions": [{
            "requirement_id": "R1", "reason": "The notes report a supply.",
            "evidence": ["form:electricity_supply", "form:facility_notes"],
        }]}
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    result = assess(inputs([requirement("electricity_required", "yes")],
                           electricity_supply="none", facility_notes="Electricity is available."))
    assert get(result).status == "not_confirmed"
    assert result.outcome == "Further assessment required"


def test_timeout_preserves_valid_incompatibility(monkeypatch):
    def timeout(_):
        raise TimeoutError
    monkeypatch.setattr(contextual_evaluation, "evaluate", timeout)
    result = assess(inputs([requirement(), requirement(subject="Optional component")],
                           frequency=65, facility_notes="Generator installed."))
    assert get(result).status == "incompatible"
    assert get(result, "R2").synthetic
    assert result.outcome == "Incompatibilities identified"
    assert any("conflicts" in limitation for limitation in result.limitations)
    assert assess(inputs([requirement(subject="Optional component")])).outcome == "Something went wrong"
    assert assess(inputs([requirement(value="unknown", obligation=None, evidence=[])])).outcome == "Unable to assess"


def test_alternative_duplicates_and_partial_record_salvage(monkeypatch):
    def contextual(context):
        raw = response(context)
        by_id = {row["requirement_id"]: row for row in raw["evaluations"]}
        row = dict(by_id["G1"], status="compatible", compatible_option="A", evidence=["doc:R1:0"])
        raw["evaluations"] = [row, dict(row, compatible_option="B", evidence=["doc:R2:0"]), by_id["R3"], {"bad": True}]
        return raw
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    records = [requirement(alternative_group="G1", alternative_option=option) for option in ("A", "B")]
    result = assess(inputs([*records, requirement(subject="Optional accessory")]))
    assert get(result, "G1").synthetic
    assert not get(result, "R3").synthetic
    assert not any(item.requirement_id in {"R1", "R2"} for item in result.findings)


def test_assessment_with_real_extraction_preserves_all_requirements(monkeypatch):
    root = os.getenv("DONAPT_VALIDATION_ROOT")
    if not root:
        pytest.skip("Optional validated extraction archive not configured")
    path = Path(root) / "technical_extraction/archive/final_comparison/breas-terra.json"
    archived = json.loads(path.read_text(encoding="utf-8"))["validated"]
    extraction = ValidatedExtraction(
        EquipmentOverview.model_validate(archived["equipment"]),
        tuple(DocumentSource.model_validate(item) for item in archived["sources"]),
        tuple(TechnicalRequirement.model_validate(item) for item in archived["requirements"]),
        frozenset(map(tuple, archived["incomplete_options"])), (),
    )
    from dataclasses import replace
    monkeypatch.setattr(contextual_evaluation, "evaluate", response)
    result = assess(replace(inputs([]), manufacturer="Breas", model="Vivo 45", extraction=extraction))
    assert len(result.requirements) == len(extraction.requirements)
    assert result.outcome == "Further assessment required"
    assert all(not item.synthetic for item in result.findings)


def test_voltage_requires_unambiguous_ac_scope(monkeypatch):
    monkeypatch.setattr(contextual_evaluation, "evaluate", response)
    voltage = requirement("voltage", {
        "type": "range", "min": {"value": 100, "unit": "V", "inclusive": True},
        "max": {"value": 240, "unit": "V", "inclusive": True},
    })
    ac = requirement("current_type", "AC")
    assert get(assess(inputs([voltage, ac]))).evaluated_by == "python"
    assert get(assess(inputs([voltage, ac], frequency=None))).evaluated_by == "gpt"
    assert get(assess(inputs([voltage.model_copy(update={"subject": "Adapter"}), ac]))).evaluated_by == "gpt"


def test_contextual_request_is_counted_and_never_retried(monkeypatch):
    from backend.compatibility import contextual_evaluation as contextual
    calls = []

    def count(request):
        calls.append(request)
        return 32001

    def unexpected(*args):
        pytest.fail("A generation must not run when the exact request exceeds budget")

    monkeypatch.setattr(contextual, "count_input_tokens", count)
    monkeypatch.setattr(contextual, "run_timed", unexpected)
    with pytest.raises(ValueError, match="budget"):
        contextual.evaluate({"test": "payload"})
    assert len(calls) == 1
    request = calls[0]
    assert request["store"] is False
    assert request["truncation"] == "disabled"
    assert request["max_output_tokens"] == 16000
    schema = request["text"]["format"]["schema"]
    assert "compatible_option" in schema["$defs"]["Evaluation"]["required"]


@pytest.mark.parametrize(("option", "accepted"), [("A", False), ("B", True), ("foreign", False), (None, False)])
def test_compatible_group_requires_complete_option(monkeypatch, option, accepted):
    from dataclasses import replace

    def contextual(_):
        return {"evaluations": [{
            "requirement_id": "G1", "applicability": "applicable", "status": "compatible",
            "reason": "The option is supported.", "evidence": ["doc:R2:0"], "compatible_option": option,
        }], "contradictions": []}

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    request = inputs([requirement(alternative_group="G1", alternative_option=key) for key in ("A", "B")])
    request = replace(request, extraction=replace(request.extraction, incomplete_options=frozenset({("G1", "A")})))
    finding = get(assess(request), "G1")
    assert (finding.status == "compatible") == accepted


def test_discrete_tolerance_does_not_fill_the_gap():
    record = requirement(value={"type": "set", "values": [
        {"value": 50, "unit": "Hz", "tolerance": {"lower": 1, "upper": 2, "unit": "Hz"}},
        {"value": 0.06, "unit": "kHz"},
    ]})
    assert get(assess(inputs([record], frequency=52))).status == "compatible"
    assert get(assess(inputs([record], frequency=55))).status == "incompatible"
    assert get(assess(inputs([record], frequency=60))).status == "compatible"


def test_conflicting_specs_are_not_compared_as_independent_limits(monkeypatch):
    monkeypatch.setattr(contextual_evaluation, "evaluate", response)
    specs = [requirement(
        value={"type": "numeric", "value": frequency, "unit": "Hz"}, conflict_group="C1",
    ) for frequency in (50, 60)]
    result = assess(inputs(specs))
    assert get(result).status == get(result, "R2").status == "not_confirmed"
    assert set(get(result).evidence) == {"doc:R1:0", "doc:R2:0"}
    assert result.outcome == "Further assessment required"
