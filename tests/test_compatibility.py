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


def immersion_warning(**changes):
    return requirement(
        "cleaning_requirements", "Do not immerse the equipment in liquid.",
        category="cleaning_and_reprocessing",
        evidence=[{"document_id": "D1", "page": 1, "quote": "Do not immerse the equipment in liquid."}],
        **changes,
    )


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
    ], "deterministic_revisions": []}


def documentary_references(context, members):
    requirements = context["requirements"]
    groups = {requirements[key]["conflict_group"] for key in members} - {None}
    return [ref for key, item in requirements.items()
            if key in members or item["conflict_group"] in groups for ref in item["evidence"]]


def get(result, key="R1"):
    return next(row for row in result.reporting_data.findings if row.requirement_id == key)


def test_unknown_variant_keeps_scoped_requirement_unconfirmed(monkeypatch):
    def evaluate(_):
        pytest.fail("A variant-specific requirement should not be assigned when the variant is unknown")

    monkeypatch.setattr(contextual_evaluation, "evaluate", evaluate)
    assessment = replace(inputs([requirement(models=["Model-A"])]), variant_status="unknown")

    assert get(assess(assessment)).status == "not_confirmed"


@pytest.mark.parametrize(("variant_status", "option", "expected"), [
    ("unknown", "common", "compatible"),
    ("unknown", "scoped", "not_confirmed"),
    ("specified", "scoped", "compatible"),
    ("not_specified", "scoped", "compatible"),
])
def test_variant_scope_limits_alternatives_only_when_unknown(monkeypatch, variant_status, option, expected):
    rows = [
        requirement(alternative_group="G", alternative_option="common"),
        requirement(alternative_group="G", alternative_option="scoped", models=["Model-A"]),
    ]

    def evaluate(context):
        reply = response(context)
        reply["evaluations"][0].update(status="compatible", compatible_option=option)
        return reply

    monkeypatch.setattr(contextual_evaluation, "evaluate", evaluate)
    result = assess(replace(inputs(rows), model="Model-A", variant_status=variant_status))
    finding = get(result, "G")
    assert finding.status == expected
    assert finding.compatible_option == (option if expected == "compatible" else None)


@pytest.mark.parametrize(("frequency", "obligation", "expected", "outcome"), [
    (50, "required", "compatible", "No incompatibilities identified"),
    (60, "required", "incompatible", "Incompatibilities identified"),
    (60, "recommended", "potential_risk", "Further assessment required"),
])
def test_frequency_limits_set_the_finding_and_outcome(frequency, obligation, expected, outcome):
    result = assess(inputs([requirement(obligation=obligation)], frequency=frequency))
    finding = get(result)
    assert finding.status == expected
    assert "at least 50" in finding.reason
    assert "below 60" in finding.reason
    assert result.reporting_data.outcome == outcome


@pytest.mark.parametrize(("frequency", "notes", "status", "assigned"), [
    (50, "", "compatible", False),
    (60, "", "not_confirmed", True),
    (None, "The supply is 50 Hz.", "not_confirmed", True),
], ids=["matches", "differs", "missing-with-notes"])
def test_isolated_frequency_is_assigned_when_different_or_missing_with_notes(
    monkeypatch, frequency, notes, status, assigned,
):
    assignments = []

    def contextual(context):
        assignments.extend(row["requirement_id"] for row in context["assignments"])
        return response(context)

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    record = requirement(value={"type": "numeric", "value": 50, "unit": "Hz"})
    result = assess(inputs([record], frequency=frequency, facility_notes=notes))
    assert get(result).status == status
    assert assignments == (["R1"] if assigned else [])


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


def test_timeout_without_a_usable_finding_returns_technical_failure(monkeypatch):
    def timeout(_):
        raise TimeoutError

    monkeypatch.setattr(contextual_evaluation, "evaluate", timeout)
    result = assess(inputs([requirement(subject="Optional component")]))
    assert result.reporting_data.outcome == "Something went wrong"


def test_undocumented_requirement_does_not_make_assessment_usable():
    result = assess(inputs([requirement(value="unknown", obligation=None, evidence=[])]))
    assert result.reporting_data.outcome == "Unable to assess"


def test_conflicting_option_selections_leave_group_unconfirmed_and_keep_other_rows(monkeypatch):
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
    assert get(result, "G1").status == "not_confirmed"
    assert not get(result, "R3").synthetic
    assert not any(item.requirement_id in {"R1", "R2"} for item in result.reporting_data.findings)


@pytest.mark.parametrize(("case", "manufacturer", "model"), [
    ("breas", "Breas", "Vivo 45"),
    ("defibtech", "Defibtech", "DDU-2300"),
    ("edwards", "Edwards", "HemoSphere"),
])
def test_replay_preserves_archived_requirements_and_assignments(monkeypatch, case, manufacturer, model):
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
    reporting = result.reporting_data
    expected_requirements = {f"R{i}": item for i, item in enumerate(extraction.requirements, 1)}
    assert reporting.requirements == expected_requirements
    assert result.reporting_data.outcome == "Further assessment required"
    assert not result.diagnostics
    assert {item.requirement_id for item in reporting.findings} == {*reporting.assignments, "reported_condition"}
    expected_assignments = {}
    for key, item in expected_requirements.items():
        expected_assignments.setdefault(item.alternative_group or key, []).append(key)
    assert {key: list(item.members) for key, item in reporting.assignments.items()} == expected_assignments
    assert all(not item.synthetic for item in result.reporting_data.findings)


@pytest.mark.parametrize(("frequency", "subject", "origin"), [
    (50, None, "python"), (None, None, "gpt"), (50, "Adapter", "gpt"),
], ids=["main-ac-supply", "no-frequency", "adapter-specific"])
def test_voltage_is_evaluated_directly_only_for_unambiguous_ac(monkeypatch, frequency, subject, origin):
    monkeypatch.setattr(contextual_evaluation, "evaluate", response)
    voltage = requirement("voltage", {
        "type": "range", "min": {"value": 100, "unit": "V", "inclusive": True},
        "max": {"value": 240, "unit": "V", "inclusive": True},
    }, subject=subject)
    ac = requirement("current_type", "AC")
    assert get(assess(inputs([voltage, ac], frequency=frequency))).evaluated_by == origin


def test_contextual_request_is_not_sent_over_input_limit(monkeypatch):
    from backend.settings import COMPATIBILITY_INPUT_TOKENS, COMPATIBILITY_OUTPUT_TOKENS
    calls = []

    def count(request):
        calls.append(request)
        return COMPATIBILITY_INPUT_TOKENS + 1

    def unexpected(*args):
        pytest.fail("A generation must not run when the exact request exceeds budget")

    monkeypatch.setattr(contextual_evaluation, "count_input_tokens", count)
    monkeypatch.setattr(contextual_evaluation, "run_timed", unexpected)
    with pytest.raises(contextual_evaluation.ContextualFailure, match="budget"):
        contextual_evaluation.evaluate({"test": "payload"})
    assert len(calls) == 1
    request = calls[0]
    assert request["store"] is False
    assert request["truncation"] == "disabled"
    assert request["max_output_tokens"] == COMPATIBILITY_OUTPUT_TOKENS
    schema = request["text"]["format"]["schema"]
    assert "compatible_option" in schema["$defs"]["Evaluation"]["required"]


@pytest.mark.parametrize(("option", "accepted"), [("A", False), ("B", True), ("foreign", False), (None, False)])
def test_compatible_group_requires_complete_option(monkeypatch, option, accepted):

    def contextual(_):
        return {"evaluations": [{
            "requirement_id": "G1", "applicability": "applicable", "status": "compatible",
            "reason": "The option is supported.",
            "evidence": ["doc:R1:0" if option == "A" else "doc:R2:0"], "compatible_option": option,
        }], "deterministic_revisions": []}

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    request = inputs([requirement(alternative_group="G1", alternative_option=key) for key in ("A", "B")])
    request = replace(request, extraction=replace(request.extraction, incomplete_options=frozenset({("G1", "A")})))
    finding = get(assess(request), "G1")
    assert (finding.status == "compatible") == accepted
    assert finding.synthetic is not accepted


@pytest.mark.parametrize(("frequency", "status"), [
    (52, "compatible"), (55, "incompatible"), (60, "compatible"),
], ids=["tolerance-edge", "gap", "converted-discrete-value"])
def test_discrete_tolerance_accepts_values_but_not_the_gap(frequency, status):
    record = requirement(value={"type": "set", "values": [
        {"value": 50, "unit": "Hz", "tolerance": {"lower": 1, "upper": 2, "unit": "Hz"}},
        {"value": 0.06, "unit": "kHz"},
    ]})
    assert get(assess(inputs([record], frequency=frequency))).status == status




@pytest.mark.parametrize(("applicability", "status", "references", "rejection"), [
    ("applicable", "not_confirmed", ("own", "peer"), None),
    ("uncertain", "not_confirmed", ("own", "peer"), None),
    ("applicable", "not_confirmed", ("own",), "evidence for each member"),
    ("uncertain", "not_confirmed", ("own",), "evidence for each member"),
    ("not_applicable", None, ("own", "peer"), None),
    ("not_applicable", None, ("own",), None),
    ("not_applicable", None, ("peer",), "Missing documentary evidence"),
    ("not_applicable", None, ("own", "unknown"), "Unknown evidence reference"),
    ("not_applicable", "not_confirmed", ("own", "peer"), "no status"),
    ("applicable", "compatible", ("own", "peer"), "requires Not confirmed"),
])
def test_documentary_conflict_respects_applicability(monkeypatch, applicability, status, references, rejection):
    def contextual(context):
        raw = response(context)
        for row in raw["evaluations"]:
            key = row["requirement_id"]
            peer = "R2" if key == "R1" else "R1"
            ids = {"own": f"doc:{key}:0", "peer": f"doc:{peer}:0", "unknown": f"doc:{peer}:99"}
            extra_ref = "form:equipment_notes" if applicability == "not_applicable" else "doc:R3:0"
            row.update(applicability=applicability, status=status,
                       evidence=[*(ids[ref] for ref in references), extra_ref])
        return raw

    conflict_evidence = [
        {"document_id": "D1", "page": 1, "quote": "First specification."},
        {"document_id": "D1", "page": 2, "quote": "Supporting specification."},
    ]
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    records = [
        requirement(subject="Optional heater", conflict_group="C1", evidence=conflict_evidence,
                    value={"type": "numeric", "value": frequency, "unit": "Hz"})
        for frequency in (50, 60)
    ]
    result = assess(inputs([*records, requirement()], equipment_notes="The option is excluded."))
    reporting = result.reporting_data
    if rejection is None:
        assert not result.diagnostics
    else:
        assert len(result.diagnostics) == 2
        assert all(rejection in diagnostic.reason for diagnostic in result.diagnostics)
    if rejection is None and applicability == "not_applicable":
        assert reporting.outcome == "No incompatibilities identified"
        assert {item.requirement_id for item in result.trace.non_applicable_findings} == {"R1", "R2"}
        assert all(item.status is None for item in result.trace.non_applicable_findings)
        assert all(len(item.evidence) == len(references) + 1 for item in result.trace.non_applicable_findings)
        assert not {"R1", "R2"} & reporting.assignments.keys()
        assert {ref for ref in result.trace.evidence if ref.startswith(("doc:R1:", "doc:R2:"))} == {
            f"doc:{key}:{i}" for key in ("R1", "R2") for i in range(2)
        }
        assert result.trace.requirements["R1"].conflict_group == "C1"
        assert not {"R1", "R2"} & reporting.requirements.keys()
        assert not any(ref.startswith(("doc:R1:", "doc:R2:")) for ref in reporting.evidence)
    else:
        if rejection is None:
            assert get(result).evidence == ("doc:R1:0", "doc:R2:0", "doc:R3:0")
        assert not result.trace.non_applicable_findings
        assert reporting.outcome == "Further assessment required"


@pytest.mark.parametrize(("evaluations", "revisions", "direct_status", "synthetic", "general_limit"), [
    ("valid", "valid", "not_confirmed", False, False),
    ("invalid", "valid", "not_confirmed", True, False),
    ("valid", "invalid_section", "incompatible", False, True),
    ("valid", "identified", "not_confirmed", False, False),
    ("valid", "missing_own_document", "not_confirmed", False, False),
    ("valid", "unknown_id", "incompatible", False, True),
])
def test_invalid_contextual_sections_or_revisions_do_not_discard_unaffected_findings(monkeypatch, evaluations, revisions,
                                              direct_status, synthetic, general_limit):
    def contextual(context):
        raw = response(context)
        raw["deterministic_revisions"] = [{
            "requirement_id": "R1",
            "applicability": "applicable", "status": "not_confirmed",
            "reason": "The notes report a power supply.",
            "evidence": ["doc:R1:0", "form:electricity_supply", "form:facility_notes"],
        }]
        if evaluations == "invalid":
            raw["evaluations"] = None
        if revisions == "invalid_section":
            raw["deterministic_revisions"] = {}
        elif revisions == "identified":
            raw["deterministic_revisions"][0]["evidence"] = ["form:missing"]
        elif revisions == "missing_own_document":
            raw["deterministic_revisions"][0]["evidence"].remove("doc:R1:0")
            raw["deterministic_revisions"][0]["evidence"].append("doc:R2:0")
        elif revisions == "unknown_id":
            raw["deterministic_revisions"][0]["requirement_id"] = "missing"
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
        assert direct.evaluated_by == ("gpt" if revisions == "valid" else "python")
        assert result.original_findings[0].status == "incompatible"
    if revisions == "identified":
        assert "could not be checked" in direct.reason
        assert result.diagnostics[0].requirement_id == "R1"
        assert result.diagnostics[0].reason == "Unknown evidence reference"
        assert "Unknown evidence reference" not in direct.reason
    if revisions == "missing_own_document":
        assert result.diagnostics[0].reason == "Missing documentary evidence for the assignment"
        assert "doc:R2:0" not in direct.evidence
    if revisions == "valid":
        assert result.reporting_data.outcome == "Further assessment required"
    if direct_status == "incompatible":
        assert result.reporting_data.outcome == "Incompatibilities identified"


@pytest.mark.parametrize(("applicability", "status", "evidence"), [
    ("not_applicable", None, []),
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


@pytest.mark.parametrize(("reference", "allowed"), [
    ("form:country", False), ("form:technical_maintenance", False),
    ("geo:outdoor_temperature_c", False), ("geo:outdoor_humidity_pct", False),
    ("geo:provenance", False), ("geo:altitude_m", True),
    ("form:equipment_notes", True), ("form:clean_water", True),
])
def test_contextual_incompatibility_accepts_only_known_condition_references(monkeypatch, reference, allowed):
    def contextual(context):
        raw = response(context)
        raw["evaluations"][0].update(status="incompatible", evidence=["doc:R1:0", reference, "form:locality"])
        return raw

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    request = replace(inputs([requirement(subject="heater")], equipment_notes="No heater is installed.",
                             clean_water="no"), locality_id="bilbao", environment=EnvironmentalData(
        locality_id="bilbao", altitude_m=1000, outdoor_temperature_c=(8, 25),
        outdoor_humidity_pct=(65, 75), provenance={"source": "fixture"},
    ))
    result = assess(request)
    assert get(result).status == ("incompatible" if allowed else "not_confirmed")
    assert bool(result.diagnostics) is not allowed


def test_informative_status_does_not_establish_sufficiency(monkeypatch):
    def contextual(context):
        raw = response(context)
        raw["evaluations"][0]["status"] = "compatible"
        return raw

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    result = assess(inputs([requirement(subject="heater", obligation="informative")]))
    assert result.reporting_data.outcome == "Unable to assess"




@pytest.mark.parametrize(("notes", "status", "applicability", "revision_refs", "expected"), [
    ("The equipment will run on batteries only.", None, "not_applicable", ["doc:R1:0", "form:facility_notes"], None),
    ("The current installation is at 800 m.", "compatible", "applicable",
     ["doc:R1:0", "form:facility_notes"], "compatible"),
    ("The current installation is at 800 m.", "compatible", "applicable", ["doc:R1:0"], "not_confirmed"),
    ("", "compatible", "applicable", ["doc:R1:0"], "incompatible"),
])
def test_deterministic_revision_requires_notes_and_uses_supported_clarification(
    monkeypatch, notes, status, applicability, revision_refs, expected,
):
    def contextual(context):
        raw = response(context)
        raw["deterministic_revisions"] = [{
            "requirement_id": "R1", "applicability": applicability, "status": status,
            "reason": "The notes clarify the intended installation.", "evidence": revision_refs,
        }]
        return raw

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    limit = requirement("operating_altitude", {"type": "range", "min": None,
                        "max": {"value": 900, "unit": "m", "inclusive": True}},
                        category="environmental_conditions")
    record = requirement() if applicability == "not_applicable" else limit
    request = replace(inputs([record, requirement(subject="heater")], facility_notes=notes, frequency=65),
                      locality_id="bilbao", environment=EnvironmentalData(
                          locality_id="bilbao", altitude_m=1000, provenance={},
                      ))
    result = assess(request)
    if expected is None:
        assert result.trace.non_applicable_findings[0].requirement_id == "R1"
        assert "R1" not in result.reporting_data.requirements
    else:
        finding = get(result)
        assert finding.status == expected
        assert finding.evaluated_by == ("gpt" if "form:facility_notes" in revision_refs else "python")
    assert get(result, "reported_condition").status == "compatible"
    assert [row.status for row in result.original_findings] == (["incompatible"] if notes else [])


@pytest.mark.parametrize(("applicability", "status", "rejected"), [
    ("not_applicable", None, True),
    ("uncertain", "not_confirmed", True),
    ("applicable", "not_confirmed", False),
])
def test_reported_condition_stays_applicable_and_unconfirmed_after_revision(monkeypatch, applicability, status, rejected):
    def contextual(context):
        raw = response(context)
        raw["deterministic_revisions"] = [{
            "requirement_id": "reported_condition", "applicability": applicability, "status": status,
            "reason": "The notes report a fault.", "evidence": ["form:equipment_notes"],
        }]
        return raw

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    result = assess(inputs([requirement()], equipment_notes="The equipment has a fault."))
    finding = get(result, "reported_condition")
    assert (finding.applicability, finding.status) == ("applicable", "not_confirmed")
    assert finding.evaluated_by == ("python" if rejected else "gpt")
    assert not result.trace.non_applicable_findings
    assert [original.status for original in result.original_findings] == ["compatible"]
    assert [diagnostic.reason for diagnostic in result.diagnostics] == (
        ["Reported equipment condition must remain applicable"] if rejected else []
    )


def test_excluded_sources_are_kept_only_in_trace(monkeypatch):
    def contextual(context):
        raw = response(context)
        raw["evaluations"][0].update(applicability="not_applicable", status=None)
        return raw

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    record = requirement(subject="heater", evidence=[{"document_id": "D2", "page": 1, "quote": "Heater."}])
    request = inputs([record, requirement()])
    sources = tuple(DocumentSource(document_id=key, title=key, title_type="descriptive", evidence=[])
                    for key in ("D1", "D2"))
    request = replace(request, extraction=replace(request.extraction, sources=sources),
                      document_urls=(("D1", "https://example.com/1"), ("D2", "https://example.com/2")))
    result = assess(request)
    assert [source.document_id for source in result.reporting_data.sources] == ["D1"]
    assert [source.document_id for source in result.trace.sources] == ["D2"]
    assert result.reporting_data.document_urls == (("D1", "https://example.com/1"),)
    assert result.trace.document_urls == (("D2", "https://example.com/2"),)
    assert result.trace.assignments["R1"].members == ("R1",)


def test_contextual_diagnostic_preserves_safe_worker_cause(monkeypatch):
    from backend.integrations.temporary_process import SafeWorkerError

    def fail(_):
        raise SafeWorkerError("OpenAI API returned HTTP 429.")

    monkeypatch.setattr(contextual_evaluation, "count_input_tokens", fail)
    result = assess(inputs([requirement(subject="heater")]))
    diagnostic, = result.diagnostics
    assert (diagnostic.section, diagnostic.reason, diagnostic.cause) == (
        "response", "token_count_failed", "OpenAI API returned HTTP 429.",
    )
    assert result.reporting_data.outcome == "Something went wrong"


def test_duplicate_complementary_evidence_merges_only_returned_references(monkeypatch):
    def contextual(context):
        raw = response(context)
        row = dict(raw["evaluations"][0], evidence=["doc:R1:0", "form:frequency"])
        duplicate = dict(row, evidence=["doc:R1:0", "form:facility_notes"])
        raw["evaluations"] = [row, duplicate]
        return raw
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    record = requirement(subject="heater", evidence=[
        {"document_id": "D1", "page": 1, "quote": "First specification."},
        {"document_id": "D2", "page": 1, "quote": "Second specification."},
    ])
    result = assess(inputs([record], facility_notes="A heater has been ordered."))
    assert not result.diagnostics
    assert get(result).evidence == ("doc:R1:0", "form:frequency", "form:facility_notes")


@pytest.mark.parametrize(("evidence", "reason"), [
    (["doc:R1:0", "doc:R2:0", "doc:R4:0"], None),
    (["doc:R3:0", "doc:R4:0"], "Missing evidence for the selected option"),
    (["doc:R4:0"], "Missing documentary evidence for the assignment"),
    (["doc:R1:0"], "Missing documentary evidence for a mandatory requirement of the selected option"),
], ids=["complete-with-supplement", "wrong-option", "only-supplement", "missing-mandatory-member"])
def test_compatible_alternative_requires_documentary_evidence_for_each_mandatory_member(monkeypatch, evidence, reason):
    def contextual(context):
        raw = response(context)
        group = next(row for row in raw["evaluations"] if row["requirement_id"] == "G")
        group.update(status="compatible", compatible_option="A", evidence=evidence)
        return raw

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    records = [requirement(alternative_group="G", alternative_option=key) for key in ("A", "A", "B")]
    result = assess(inputs([*records, requirement(subject="heater")]))
    finding = get(result, "G")
    if reason is None:
        assert not result.diagnostics
        assert finding.status == "compatible"
        assert finding.evidence == tuple(evidence)
    else:
        assert finding.status == "not_confirmed"
        assert finding.synthetic
        assert result.diagnostics[0].reason == reason


@pytest.mark.parametrize(("reference", "reason"), [
    ("doc:R2:0", None),
    ("doc:R2:1", "Unknown evidence reference"),
    ("doc:R99:0", "Unknown evidence reference"),
])
def test_contextual_evaluation_accepts_only_existing_supplemental_evidence(monkeypatch, reference, reason):
    def contextual(context):
        raw = response(context)
        raw["evaluations"][0]["evidence"] = ["doc:R1:0", reference]
        return raw

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    result = assess(inputs([requirement(subject="heater"), requirement()]))
    finding = get(result)
    if reason is None:
        assert not result.diagnostics
        assert finding.evidence == ("doc:R1:0", reference)
    else:
        assert finding.synthetic
        assert result.diagnostics[0].reason == reason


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
    assert sorted(item.requirement_id for item in reporting_data.findings) == [
        "R1", "_reported_condition", "reported_condition",
    ]


@pytest.mark.parametrize(("parameter", "unit", "category", "lower", "upper"), [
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
    request = inputs([record])
    if parameter == "operating_temperature":
        request = replace(request, locality_id="bilbao", environment=EnvironmentalData(
            locality_id="bilbao", outdoor_temperature_c=(8, 25), provenance={},
        ))
    assert get(assess(request)).evaluated_by == "gpt"


@pytest.mark.parametrize(("altitude", "status"), [
    (3048, "compatible"), (3049, "incompatible"),
])
def test_altitude_uses_converted_documented_limit(altitude, status):
    record = requirement("operating_altitude", {
        "type": "range", "min": None, "max": {"value": 10000, "unit": "ft", "inclusive": True},
    }, category="environmental_conditions")
    environment = EnvironmentalData(locality_id="bilbao", altitude_m=altitude, provenance={})
    request = replace(inputs([record]), locality_id="bilbao", environment=environment)
    finding = get(assess(request))
    assert finding.status == status
    assert "at most 10000" in finding.reason
    assert "ft" in finding.reason


@pytest.mark.parametrize(("unit", "status"), [("% RH", "compatible"), ("%", "not_confirmed")])
def test_humidity_point_and_relative_tolerances(unit, status):
    record = requirement("operating_humidity", {
        "type": "numeric", "value": 80, "unit": "% RH",
        "tolerance": {"lower": 5, "upper": 5, "unit": unit},
    }, category="environmental_conditions")
    environment = EnvironmentalData(locality_id="bilbao", outdoor_humidity_pct=(75, 84), provenance={})
    request = replace(inputs([record]), locality_id="bilbao", environment=environment)
    assert get(assess(request)).status == status


@pytest.mark.parametrize(("parameter", "unit", "field", "control_field"), [
    ("operating_temperature", "\u00b0C", "outdoor_temperature_c", "indoor_temperature_control"),
    ("operating_humidity", "%", "outdoor_humidity_pct", "indoor_humidity_control"),
])
@pytest.mark.parametrize(("outdoor", "control", "expected"), [
    ((10, 30), "yes", "compatible"),
    ((10, 30), "no", "not_confirmed"),
    ((9, 30), "yes", "not_confirmed"),
    ((9, 30), "no", "potential_risk"),
    ((10, 30), "unknown", "not_confirmed"),
    ((9, 30), "unknown", "potential_risk"),
])
def test_environmental_range_and_indoor_control_set_status_and_explain_limits(
    parameter, unit, field, control_field, outdoor, control, expected,
):
    record = requirement(parameter, {
        "type": "range", "min": {"value": 10, "unit": unit, "inclusive": True},
        "max": {"value": 30, "unit": unit, "inclusive": True},
    }, category="environmental_conditions")
    environment = EnvironmentalData(locality_id="bilbao", provenance={}, **{field: outdoor})
    request = replace(inputs([record], **{control_field: control}), locality_id="bilbao", environment=environment)

    reporting = assess(request).reporting_data
    finding = next(item for item in reporting.findings if item.requirement_id == "R1")
    assert finding.evaluated_by == "python"
    assert finding.status == expected
    assert "at least 10" in finding.reason
    assert "at most 30" in finding.reason
    assert {
        "yes": "The facility reports indoor control.",
        "no": "The facility reports no indoor control.",
        "unknown": "It is not known if the facility has indoor control.",
    }[control] in finding.reason
    assert finding.evidence == ("doc:R1:0", f"geo:{field}", f"form:{control_field}")
    assert reporting.environment == environment
    assert reporting.evidence[f"geo:{field}"] == outdoor
    assert reporting.evidence[f"form:{control_field}"] == control


@pytest.mark.parametrize(("parameter", "unit", "field", "control_field"), [
    ("operating_temperature", "°C", "outdoor_temperature_c", "indoor_temperature_control"),
    ("operating_humidity", "%", "outdoor_humidity_pct", "indoor_humidity_control"),
])
def test_component_environment_context_includes_linked_estimate_and_control(
    monkeypatch, parameter, unit, field, control_field,
):
    record = requirement(parameter, {
        "type": "range", "min": None, "max": {"value": 30, "unit": unit, "inclusive": True},
    }, category="environmental_conditions", subject="Optional measurement module")
    environment = EnvironmentalData(locality_id="bilbao", provenance={}, **{field: (9, 30)})
    request = replace(inputs([record], **{control_field: "no"}), locality_id="bilbao", environment=environment)
    geographic_ref, control_ref = f"geo:{field}", f"form:{control_field}"

    def generate(_operation, _timeout, payload, _request_timeout):
        context = json.loads(payload["input"])
        assert context["requirements"]["R1"]["subject"] == "Optional measurement module"
        assert context["requirements"]["R1"]["evidence"] == ["doc:R1:0"]
        assert context["evidence"]["doc:R1:0"]["quote"] == "Test specification."
        assert context["environment"][field] == geographic_ref
        assert context["visible_answers"][control_field] == control_ref
        assert context["evidence"][geographic_ref] == [9, 30]
        assert context["evidence"][control_ref] == "no"
        reply = response(context)
        reply["evaluations"][0].update(status="potential_risk", evidence=["doc:R1:0", geographic_ref, control_ref])
        return {"status": "completed", "output": [{
            "type": "message", "content": [{"type": "output_text", "text": json.dumps(reply)}],
        }]}

    monkeypatch.setattr(contextual_evaluation, "count_input_tokens", lambda _: 100)
    monkeypatch.setattr(contextual_evaluation, "run_timed", generate)
    result = assess(request)
    finding = get(result)
    assert (finding.evaluated_by, finding.status) == ("gpt", "potential_risk")
    assert finding.evidence == ("doc:R1:0", geographic_ref, control_ref)
    assert result.reporting_data.evidence[geographic_ref] == (9, 30)
    assert result.reporting_data.evidence[control_ref] == "no"


@pytest.mark.parametrize(("estimate", "inclusive", "obligation", "expected"), [
    (1000, True, "required", "compatible"),
    (1000, False, "required", "incompatible"),
    (1001, True, "recommended", "potential_risk"),
    (None, True, "required", "not_confirmed"),
])
def test_altitude_limit_sets_status_and_keeps_available_evidence(estimate, inclusive, obligation, expected):
    record = requirement("operating_altitude", {
        "type": "range", "min": None, "max": {"value": 1000, "unit": "m", "inclusive": inclusive},
    }, category="environmental_conditions", obligation=obligation)
    environment = EnvironmentalData(locality_id="bilbao", altitude_m=estimate, provenance={})
    request = replace(inputs([record]), locality_id="bilbao", environment=environment)
    result = assess(request)
    assert get(result).status == expected
    assert ("geo:altitude_m" in result.reporting_data.evidence) == (estimate is not None)


@pytest.mark.parametrize("estimate", [None, 1000], ids=["unavailable", "available"])
def test_component_altitude_context_contains_a_reference_only_when_available(monkeypatch, estimate):
    record = requirement("operating_altitude", {
        "type": "range", "min": None, "max": {"value": 1000, "unit": "m", "inclusive": True},
    }, category="environmental_conditions", subject="Optional measurement module")
    environment = EnvironmentalData(locality_id="bilbao", altitude_m=estimate, provenance={})
    request = replace(inputs([record]), locality_id="bilbao", environment=environment)

    def contextual(context):
        reply = response(context)
        if estimate is None:
            assert "altitude_m" not in context["environment"]
            assert "geo:altitude_m" not in context["evidence"]
        else:
            assert context["environment"]["altitude_m"] == "geo:altitude_m"
            assert context["evidence"]["geo:altitude_m"] == estimate
            reply["evaluations"][0]["evidence"].append("geo:altitude_m")
        return reply

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    result = assess(request)
    assert get(result).evaluated_by == "gpt"
    assert get(result).status == "not_confirmed"
    assert ("geo:altitude_m" in result.reporting_data.evidence) == (estimate is not None)


@pytest.mark.parametrize(("applicability", "status", "notes"), [
    ("uncertain", "not_confirmed", "The optional module may be used."),
    ("not_applicable", None, "The optional module is absent and will not be used."),
])
def test_uncertain_component_is_reported_but_non_applicable_component_is_excluded(monkeypatch, applicability, status, notes):
    record = requirement("operating_humidity", {
        "type": "range", "min": None, "max": {"value": 95, "unit": "%", "inclusive": True},
    }, category="environmental_conditions", subject="Optional module", conditions=["When the module is used"])
    environment = EnvironmentalData(locality_id="bilbao", outdoor_humidity_pct=(28, 100), provenance={})

    def contextual(context):
        assert context["requirements"]["R1"]["conditions"] == ["When the module is used"]
        assert context["evidence"]["geo:outdoor_humidity_pct"] == (28, 100)
        reply = response(context)
        reply["evaluations"][0].update(applicability=applicability, status=status,
                                       evidence=["doc:R1:0", "form:equipment_notes"])
        return reply

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    request = replace(inputs([record], indoor_humidity_control="no", equipment_notes=notes),
                      locality_id="bilbao", environment=environment)
    result = assess(request)
    assert not result.diagnostics
    if applicability == "not_applicable":
        assert "R1" not in result.reporting_data.assignments
    else:
        assert get(result).status == "not_confirmed"


@pytest.mark.parametrize(("condition", "status"), [
    ("new", "compatible"), ("used_functional", "compatible"),
    ("used_with_faults_or_nonfunctional", "potential_risk"),
    ("used_unknown_functionality", "not_confirmed"), ("unknown", "not_confirmed"),
])
def test_reported_condition_sets_its_own_status(condition, status):
    result = assess(inputs([], equipment_condition=condition))
    assert get(result, "reported_condition").status == status


def test_reported_condition_alone_returns_unable_to_assess():
    result = assess(inputs([]))
    assert result.reporting_data.outcome == "Unable to assess"


@pytest.mark.parametrize(("applicability", "obligation"), [
    ("not_applicable", "required"), ("applicable", "informative"), ("applicable", "required"),
])
def test_null_status_does_not_count_toward_sufficiency(monkeypatch, applicability, obligation):
    def contextual(context):
        raw = response(context)
        raw["evaluations"][0].update(applicability=applicability, status=None)
        return raw
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    record = (
        requirement("weight", "The device weighs 4 kg.", obligation="informative")
        if obligation == "informative" else immersion_warning(subject="Optional reusable module")
    )
    result = assess(inputs([record]))
    assert not result.diagnostics
    assert result.reporting_data.outcome == "Unable to assess"
    assert [item.requirement_id for item in result.reporting_data.findings] == ["reported_condition"]
    assert ("R1" in result.reporting_data.requirements) == (applicability == "applicable")
    warnings = result.reporting_data.mandatory_warnings
    if applicability == "applicable" and obligation == "required":
        assert len(warnings) == 1
        assert warnings[0].requirement_id == "R1"
        assert warnings[0].status is None
        assert warnings[0].evidence == ("doc:R1:0",)
        assert "doc:R1:0" in result.reporting_data.evidence
        assert result.reporting_data.requirements["R1"].obligation == "required"
    else:
        assert not warnings


@pytest.mark.parametrize(("metadata", "accepted"), [
    ({}, True),
    ({"obligation": "recommended"}, False),
    ({"conflict_group": "C1"}, False),
    ({"alternative_group": "G1", "alternative_option": "A"}, False),
])
def test_only_individual_documented_mandatory_warning_is_reported_without_status(monkeypatch, metadata, accepted):
    def contextual(context):
        raw = response(context)
        raw["evaluations"][0].update(applicability="applicable", status=None,
                                     reason="Do not immerse the equipment in liquid.")
        return raw

    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    record = immersion_warning(**metadata)
    result = assess(inputs([record, requirement()]))
    reporting = result.reporting_data
    assert get(result, "R2").status == "compatible"
    if accepted:
        assert reporting.outcome == "No incompatibilities identified"
        assert [item.requirement_id for item in reporting.mandatory_warnings] == ["R1"]
        assert all(item.requirement_id != "R1" for item in reporting.findings)
    else:
        assert reporting.outcome == "Further assessment required"
        assert not reporting.mandatory_warnings


@pytest.mark.parametrize("locality", [None, "elsewhere"], ids=["no-location-data", "different-location"])
def test_context_and_report_exclude_hidden_answers_and_unmatched_geography(monkeypatch, locality):
    hidden = {"voltage", "frequency", "main_source", "backup_power"}
    def contextual(context):
        assert context["visible_answers"]["facility_notes"] == "form:facility_notes"
        assert context["evidence"]["form:facility_notes"] == "The heater is optional."
        assert not hidden & context["visible_answers"].keys()
        assert not {f"form:{key}" for key in hidden} & context["evidence"].keys()
        assert context["environment"] is None
        assert not any(key.startswith("geo:") for key in context["evidence"])
        return response(context)
    monkeypatch.setattr(contextual_evaluation, "evaluate", contextual)
    request = inputs([requirement(subject="heater")], electricity_supply="none", backup_power="yes",
                     facility_notes="The heater is optional.")
    environment = None if locality is None else EnvironmentalData(locality_id=locality, altitude_m=1000, provenance={})
    request = replace(request, locality_id="bilbao", environment=environment)
    reporting_data = assess(request).reporting_data
    assert reporting_data.environment is None
    assert not hidden & reporting_data.answers.keys()
    assert not any(ref.startswith("geo:") for ref in reporting_data.evidence)


@pytest.mark.parametrize("generation", ["valid", "timeout", "truncated", "duplicate-keys"])
def test_admitted_contextual_request_is_sent_once(monkeypatch, generation):
    from backend.settings import COMPATIBILITY_INPUT_TOKENS, COMPATIBILITY_TIMEOUT

    calls = []

    def count(request):
        calls.append(("count", request))
        return COMPATIBILITY_INPUT_TOKENS

    def dispatch(function, timeout, request, request_timeout):
        calls.append(("send", request))
        assert timeout == request_timeout == COMPATIBILITY_TIMEOUT
        if generation == "timeout":
            raise TimeoutError
        if generation == "truncated":
            return {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
        output = '{"evaluations":[],"deterministic_revisions":[]}'
        if generation == "duplicate-keys":
            output = '{"evaluations":[{"status":"incompatible","status":"compatible"}],"deterministic_revisions":[]}'
        return {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": output},
        ]}]}

    monkeypatch.setattr(contextual_evaluation, "count_input_tokens", count)
    monkeypatch.setattr(contextual_evaluation, "run_timed", dispatch)
    if generation == "valid":
        assert contextual_evaluation.evaluate({}) == {"evaluations": [], "deterministic_revisions": []}
    else:
        with pytest.raises(contextual_evaluation.ContextualFailure) as error:
            contextual_evaluation.evaluate({})
        assert error.value.code == {
            "timeout": "generation_timeout", "truncated": "incomplete_response", "duplicate-keys": "invalid_response",
        }[generation]
    assert [action for action, _ in calls] == ["count", "send"]
    assert calls[0][1] == calls[1][1]
