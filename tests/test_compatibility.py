"""Tests compatibility rules and overall assessment outcomes."""


from dataclasses import replace
import json
import os
from pathlib import Path

import pytest

from backend.compatibility import contextual_evaluation
from backend.compatibility.assessment import assess
from backend.compatibility.schema import AssessmentInput, EnvironmentalData, ReviewedAnswers
from backend.technical_extraction.schema import DocumentSource, EquipmentOverview, TechnicalRequirement
from backend.technical_extraction.validation import ValidatedExtraction, ValidationDiagnostic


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
             status="not_confirmed", reason="More information is needed.",
             evidence=documentary_references(context, row["members"]),
             compatible_option=None)
        for row in context["assignments"]
    ], "contradictions": []}


def documentary_references(context, members):
    requirements = context["requirements"]
    groups = {requirements[key]["conflict_group"] for key in members} - {None}
    return [ref for key, item in requirements.items()
            if key in members or item["conflict_group"] in groups for ref in item["evidence"]]


def get(result, key="R1"):
    return next(row for row in result.reporting_data.findings if row.requirement_id == key)


@pytest.mark.parametrize(("frequency", "obligation", "expected"), [
    (50, "required", "compatible"), (60, "required", "incompatible"),
    (60, "recommended", "potential_risk"),
])
def test_frequency_range_and_precedence(frequency, obligation, expected):
    result = assess(inputs([requirement(obligation=obligation)], frequency=frequency))
    assert get(result).status == expected
    assert (result.reporting_data.outcome == "Incompatibilities identified") == (expected == "incompatible")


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
    assert result.reporting_data.outcome == "Further assessment required"


def test_timeout_preserves_valid_incompatibility(monkeypatch):
    def timeout(_):
        raise TimeoutError
    monkeypatch.setattr(contextual_evaluation, "evaluate", timeout)
    result = assess(inputs([requirement(), requirement(subject="Optional component")],
                           frequency=65, facility_notes="Generator installed."))
    assert get(result).status == "incompatible"
    assert get(result, "R2").synthetic
    assert result.reporting_data.outcome == "Incompatibilities identified"
    assert any("conflicts" in limitation for limitation in result.reporting_data.limitations)
    assert assess(inputs([requirement(subject="Optional component")])).reporting_data.outcome == "Something went wrong"
    assert assess(inputs([requirement(value="unknown", obligation=None, evidence=[])])).reporting_data.outcome == "Unable to assess"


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
    assert not any(item.requirement_id in {"R1", "R2"} for item in result.reporting_data.findings)


@pytest.mark.parametrize(("case", "manufacturer", "model"), [
    ("breas", "Breas", "Vivo 45"),
    ("defibtech", "Defibtech", "DDU-2300"),
    ("edwards", "Edwards", "HemoSphere"),
])
def test_assessment_with_real_extraction_preserves_all_requirements(monkeypatch, case, manufacturer, model):
    root = os.getenv("DONAPT_VALIDATION_ROOT")
    if not root:
        pytest.skip("Optional validated extraction archive not configured")
    path = Path(root) / f"technical_extraction/archive/final_comparison/{case}-terra.json"
    archived = json.loads(path.read_text(encoding="utf-8"))["validated"]
    extraction = ValidatedExtraction(
        EquipmentOverview.model_validate(archived["equipment"]),
        tuple(DocumentSource.model_validate(item) for item in archived["sources"]),
        tuple(TechnicalRequirement.model_validate(item) for item in archived["requirements"]),
        frozenset(map(tuple, archived["incomplete_options"])), (),
    )
    monkeypatch.setattr(contextual_evaluation, "evaluate", response)
    result = assess(replace(inputs([]), manufacturer=manufacturer, model=model, extraction=extraction))
    assert len(result.reporting_data.requirements) == len(extraction.requirements)
    assert result.reporting_data.outcome == "Further assessment required"
    assert not result.diagnostics
    assert {item.requirement_id for item in result.reporting_data.findings} >= result.reporting_data.assignments.keys()
    assert all(not item.synthetic for item in result.reporting_data.findings)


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
    assert result.reporting_data.outcome == "Further assessment required"


@pytest.mark.parametrize(("evaluations", "contradictions", "direct_status", "synthetic", "general_limit"), [
    ("invalid", "valid", "not_confirmed", True, False),
    ("valid", "invalid_section", "incompatible", False, True),
    ("valid", "identified", "not_confirmed", False, False),
    ("valid", "unknown_id", "incompatible", False, True),
])
def test_response_sections_fail_independently(monkeypatch, evaluations, contradictions,
                                              direct_status, synthetic, general_limit):
    def contextual(context):
        raw = response(context)
        raw["contradictions"] = [{
            "requirement_id": "R1",
            "reason": "The notes report a power supply.",
            "evidence": ["form:electricity_supply", "form:facility_notes"],
        }]
        if evaluations == "invalid":
            raw["evaluations"] = None
        if contradictions == "invalid_section":
            raw["contradictions"] = {}
        elif contradictions == "identified":
            raw["contradictions"][0]["evidence"] = ["form:missing"]
        elif contradictions == "unknown_id":
            raw["contradictions"][0]["requirement_id"] = "missing"
        return raw

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    request = inputs([requirement("electricity_required", "yes"), requirement(subject="heater")],
                     electricity_supply="none", facility_notes="The facility has a power supply.")
    result = assess(request)
    direct = get(result)
    assert direct.status == direct_status
    assert get(result, "R2").synthetic == synthetic
    assert any("conflicts" in limitation for limitation in result.reporting_data.limitations) == general_limit
    if direct_status == "not_confirmed":
        assert direct.evaluated_by == "gpt"
        assert result.original_findings[0].status == "incompatible"
    if contradictions == "identified":
        assert "could not be checked" in direct.reason
        assert result.diagnostics[0].requirement_id == "R1"
        assert result.diagnostics[0].reason == "Unknown evidence reference"
        assert "Unknown evidence reference" not in direct.reason
    if direct_status == "incompatible":
        assert result.reporting_data.outcome == "Incompatibilities identified"


@pytest.mark.parametrize(("applicability", "status", "evidence"), [
    ("not_applicable", None, []),
    ("applicable", "incompatible", ["form:country"]),
    ("applicable", "incompatible", ["doc:R1:0"]),
    ("applicable", "compatible", ["doc:R2:0"]),
    ("uncertain", "compatible", ["doc:R1:0"]),
])
def test_invalid_contextual_rows_are_not_repaired(monkeypatch, applicability, status, evidence):
    def contextual(context):
        raw = response(context)
        raw["evaluations"][0].update(applicability=applicability, status=status, evidence=evidence)
        return raw
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    result = assess(inputs([requirement(subject="heater"), requirement()]))
    finding = get(result)
    assert finding.status == "not_confirmed"
    assert finding.synthetic
    assert finding.evidence == ()
    assert result.diagnostics[0].requirement_id == "R1"
    assert get(result, "R2").status == "compatible"


def test_duplicate_complementary_evidence_merges_only_returned_references(monkeypatch):
    def contextual(context):
        raw = response(context)
        row = dict(raw["evaluations"][0], evidence=["doc:R1:0", "form:frequency"])
        duplicate = dict(row, evidence=["doc:R1:0", "form:facility_notes"])
        raw["evaluations"] = [row, duplicate, row]
        return raw
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    record = requirement(subject="heater", evidence=[
        {"document_id": "D1", "page": 1, "quote": "First specification."},
        {"document_id": "D2", "page": 1, "quote": "Second specification."},
    ])
    result = assess(inputs([record], facility_notes="A heater has been ordered."))
    assert not result.diagnostics
    assert get(result).evidence == ("doc:R1:0", "form:frequency", "form:facility_notes")


def test_alternative_cannot_cite_only_a_different_option(monkeypatch):
    def contextual(context):
        raw = response(context)
        raw["evaluations"][0].update(status="compatible", compatible_option="A", evidence=["doc:R2:0"])
        return raw
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    records = [requirement(alternative_group="G", alternative_option=key) for key in ("A", "B")]
    result = assess(inputs(records))
    assert get(result, "G").synthetic
    assert result.diagnostics[0].reason == "Missing evidence for the selected option"


def test_rejected_documentary_conflict_does_not_change_routing(monkeypatch):
    def unexpected(_):
        pytest.fail("A rejected record must not route a supported direct finding to context")
    monkeypatch.setattr(contextual_evaluation, "evaluate", unexpected)
    record = requirement()
    rejected = {"parameter": "frequency", "value": "rejected statement"}
    diagnostic = ValidationDiagnostic("conflict_group", "Invalid conflict", {
        "group": "C1", "members": [record.model_dump(), rejected],
    })
    request = inputs([record])
    request = replace(request, extraction=replace(request.extraction, diagnostics=(diagnostic,)))
    result = assess(request)
    assert get(result).evaluated_by == "python"
    assert result.reporting_data.outcome == "No incompatibilities identified"
    assert result.extraction_diagnostics == (diagnostic,)


def test_group_and_condition_ids_do_not_collide(monkeypatch):
    monkeypatch.setattr(contextual_evaluation, "evaluate", response)
    records = [
        requirement(alternative_group="reported_condition", alternative_option="A"),
        requirement(alternative_group="R1", alternative_option="A"),
        requirement(alternative_group="reported_condition", alternative_option="B"),
        requirement(alternative_group="R1", alternative_option="B"),
    ]
    reporting_data = assess(inputs(records)).reporting_data
    assert set(reporting_data.assignments) == {"reported_condition", "R1"}
    assert "_R1" in reporting_data.requirements
    assert reporting_data.categories["reported_condition"] == ("power_supply",)
    assert reporting_data.categories["_reported_condition"] == ("equipment_condition_and_service_life",)
    assert len({item.requirement_id for item in reporting_data.findings}) == len(reporting_data.findings)


@pytest.mark.parametrize(("parameter", "unit", "category", "lower", "upper"), [
    ("voltage", "V", "power_supply", 100, 240),
    ("frequency", "Hz", "power_supply", 50, 60),
    ("operating_temperature", "°C", "environmental_conditions", 10, 30),
])
def test_range_with_tolerance_is_contextual(monkeypatch, parameter, unit, category, lower, upper):
    monkeypatch.setattr(contextual_evaluation, "evaluate", response)
    record = requirement(parameter, {
        "type": "range", "min": {"value": lower, "unit": unit, "inclusive": True},
        "max": {"value": upper, "unit": unit, "inclusive": True},
        "tolerance": {"lower": 20, "upper": 10, "unit": "%"},
    }, category=category)
    request = inputs([record, requirement("current_type", "AC")], voltage=85)
    if parameter == "operating_temperature":
        request = replace(request, locality_id="bilbao", environment=EnvironmentalData(
            locality_id="bilbao", outdoor_temperature_c=(8, 25), provenance={},
        ))
    assert get(assess(request)).evaluated_by == "gpt"


@pytest.mark.parametrize(("altitude", "locality", "status"), [
    (3048, "bilbao", "compatible"), (3049, "bilbao", "incompatible"),
    (None, "bilbao", "not_confirmed"), (3049, "elsewhere", "not_confirmed"),
])
def test_altitude_limit_with_units_and_missing_data(altitude, locality, status):
    record = requirement("operating_altitude", {
        "type": "range", "min": None, "max": {"value": 10000, "unit": "ft", "inclusive": True},
    }, category="environmental_conditions")
    environment = EnvironmentalData(locality_id=locality, altitude_m=altitude, provenance={})
    request = replace(inputs([record]), locality_id="bilbao", environment=environment)
    assert get(assess(request)).status == status


@pytest.mark.parametrize(("unit", "status"), [("% RH", "compatible"), ("%", "not_confirmed")])
def test_humidity_point_and_relative_tolerances(unit, status):
    record = requirement("operating_humidity", {
        "type": "numeric", "value": 80, "unit": "% RH",
        "tolerance": {"lower": 5, "upper": 5, "unit": unit},
    }, category="environmental_conditions")
    environment = EnvironmentalData(locality_id="bilbao", outdoor_humidity_pct=(75, 84), provenance={})
    request = replace(inputs([record]), locality_id="bilbao", environment=environment)
    assert get(assess(request)).status == status


@pytest.mark.parametrize(("condition", "status"), [
    ("new", "compatible"), ("used_functional", "compatible"),
    ("used_with_faults_or_nonfunctional", "potential_risk"),
    ("used_unknown_functionality", "not_confirmed"), ("unknown", "not_confirmed"),
])
def test_reported_condition_does_not_establish_sufficiency(condition, status):
    result = assess(inputs([], equipment_condition=condition))
    assert get(result, "reported_condition").status == status
    assert result.reporting_data.outcome == "Unable to assess"


@pytest.mark.parametrize(("applicability", "obligation"), [
    ("not_applicable", "required"), ("applicable", "informative"),
])
def test_null_status_does_not_count_toward_sufficiency(monkeypatch, applicability, obligation):
    def contextual(context):
        raw = response(context)
        raw["evaluations"][0].update(applicability=applicability, status=None)
        return raw
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    result = assess(inputs([requirement(subject="heater", obligation=obligation)]))
    assert not result.diagnostics
    assert result.reporting_data.outcome == "Unable to assess"
    assert [item.requirement_id for item in result.reporting_data.findings] == ["reported_condition"]
    assert ("R1" in result.reporting_data.requirements) == (applicability == "applicable")


def test_reporting_receives_only_visible_and_matched_data(monkeypatch):
    def contextual(context):
        assert context["visible_answers"]["facility_notes"] == "form:facility_notes"
        assert context["evidence"]["form:facility_notes"] == "The heater is optional."
        assert "voltage" not in context["visible_answers"]
        assert context["environment"] is None
        assert not any(key.startswith("geo:") for key in context["evidence"])
        return response(context)
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    request = inputs([requirement(subject="heater")], electricity_supply="none",
                     facility_notes="The heater is optional.")
    request = replace(request, locality_id="bilbao", environment=EnvironmentalData(
        locality_id="elsewhere", altitude_m=1000, provenance={},
    ))
    reporting_data = assess(request).reporting_data
    assert reporting_data.environment is None
    assert not {"voltage", "frequency", "main_source", "backup_power"} & reporting_data.answers.keys()
    assert not any(ref.startswith("geo:") for ref in reporting_data.evidence)


@pytest.mark.parametrize("generation", ["valid", "timeout", "truncated"])
def test_admitted_contextual_request_is_sent_once(monkeypatch, generation):
    calls = []

    def count(request):
        calls.append(("count", request))
        return 32000

    def dispatch(function, timeout, request, request_timeout):
        calls.append(("send", request))
        assert timeout == request_timeout == 180
        if generation == "timeout":
            raise TimeoutError
        if generation == "truncated":
            return {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
        return {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": '{"evaluations":[],"contradictions":[]}'},
        ]}]}

    monkeypatch.setattr(contextual_evaluation, "count_input_tokens", count)
    monkeypatch.setattr(contextual_evaluation, "run_timed", dispatch)
    if generation == "valid":
        assert contextual_evaluation.evaluate({}) == {"evaluations": [], "contradictions": []}
    else:
        with pytest.raises(contextual_evaluation.ContextualFailure):
            contextual_evaluation.evaluate({})
    assert [action for action, _ in calls] == ["count", "send"]
    assert calls[0][1] == calls[1][1]
