"""Test whether documents correspond to the requested equipment model."""

import json
from unittest.mock import Mock

import pytest

from backend.document_identity import identity
from backend.integrations.processing_interruption import OperationCancelled, cancellation_scope


@pytest.fixture(autouse=True)
def counted(monkeypatch):
    counter = Mock(return_value=100)
    monkeypatch.setattr(identity, "count_input_tokens", counter)
    return counter


def pages(texts):
    return [{"page": number, "text": text} for number, text in enumerate(texts, 1)]


def response(assessment):
    assessment = {"variants": [], **assessment}
    return {"status": "completed", "output": [
        {"type": "reasoning"},
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps(assessment)}]},
    ]}


@pytest.mark.parametrize(("text", "matches"), [
    ("525KS", True), ("525ks", True), ("525-KS", True), ("525‐KS", True), ("525/KS", True),
    ("525 KS", True), ("525KS2", True), ("525KS-A", True),
    ("1525KS", False), ("X525-KS", False), ("525DS", False),
])
def test_includes_middle_page_and_neighbors_only_for_a_model_match(text, matches):
    records = pages(["Other text"] * 17)
    records[8]["text"] = text
    expected = records[:5] + (records[7:10] if matches else []) + records[-5:]

    assert identity.select_identity_content(records, "525 / Ks", fits=lambda _: True) == expected


def test_keeps_short_document_once_when_it_fits():
    records = pages(["First", "", "Last"])

    assert identity.select_identity_content(records, "525KS", fits=lambda _: True) == records


@pytest.mark.parametrize(("budget", "edge_count"), [(100, 5), (70, 3), (25, 1)])
def test_keeps_equal_numbers_of_complete_edge_pages_within_budget(budget, edge_count):
    records = pages(["x" * 10] * 16)

    assert identity.select_identity_content(
        records, "525KS", fits=lambda block: sum(len(record["text"]) for record in block) <= budget,
    ) == records[:edge_count] + records[-edge_count:]


def test_merges_overlapping_match_windows_when_full_pages_do_not_fit():
    records = pages(["."] * 17)
    prefix = "A" * 1_000 + " "
    match = "525/KS" + " " * 20 + "525ks"
    records[8]["text"] = prefix + match + " " + "B" * 1_000
    contents = identity.select_identity_content(
        records, "525KS", fits=lambda block: sum(len(record["text"]) for record in block) <= 600,
    )
    fragment = records[8]["text"][len(prefix)-250:len(prefix)+len(match)+250]

    assert contents == records[:5] + [{"page": 9, "text": fragment}] + records[-5:]


def test_samples_across_pages_without_repeating_identical_windows():
    records = pages(["."] * 17)
    for index in range(5, 12):
        context = str(index) * 249 + " 525KS " + str(index) * 249
        records[index]["text"] = context + " " * 600 + context

    selected = identity.select_identity_content(
        records, "525KS", fits=lambda block: sum(len(record["text"]) for record in block) <= 1_525,
    )

    assert [record["page"] for record in selected[5:-5]] == [6, 9, 12]
    assert sum(len(record["text"]) for record in selected) == 1_525


def test_stops_scanning_pages_when_cancelled_after_the_first_page():
    records = pages(["Other text"] * 12)
    stop_requested = Mock(side_effect=[False, True])

    with cancellation_scope(stop_requested), pytest.raises(OperationCancelled):
        identity.select_identity_content(records, "X100", fits=lambda _: True)


def test_sends_original_input_and_accepts_quotes_across_line_breaks(monkeypatch):
    review = {"status": "match", "reason": "Specific manual.", "evidence": [
        {"page": 2, "quote": "525KS service specifications"},
    ]}
    create = Mock(return_value=response(review))
    monkeypatch.setattr(identity, "create_response", create)
    records = pages(["Cover", "525KS service\nspecifications", "Appendix"])

    result = identity.identify_document(" ACME ", "525 / KS", records)

    assert result == identity.DocumentIdentity(**review)
    create.assert_called_once()
    payload = create.call_args.args[0]
    assert payload["max_output_tokens"] == identity.DOCUMENT_IDENTITY_OUTPUT_TOKENS
    assert json.loads(payload["input"]) == {
        "manufacturer": " ACME ", "model": "525 / KS", "pages": records,
    }
    assert payload["model"] == identity.DOCUMENT_IDENTITY_MODEL
    assert payload["reasoning"] == {"effort": identity.DOCUMENT_IDENTITY_REASONING_EFFORT}
    assert payload["truncation"] == "disabled"
    assert "tools" not in payload
    assert payload["text"]["format"]["strict"] is True
    assert "variants" in payload["text"]["format"]["schema"]["required"]


@pytest.mark.parametrize(("status", "reason", "evidence"), [
    ("mismatch", "Other equipment.", [{"page": 1, "quote": "C200 only"}]),
    ("not_confirmed", "Not enough evidence.", []),
])
def test_returns_nonmatching_status_when_evidence_meets_its_rules(monkeypatch, status, reason, evidence):
    review = {"status": status, "reason": reason, "evidence": evidence}
    monkeypatch.setattr(identity, "create_response", Mock(return_value=response(review)))

    assert identity.identify_document("Acme", "X100", pages(["C200 only"])).status == status


@pytest.mark.parametrize("change", [
    {"unsupported": True}, {"status": "unknown"}, {"reason": "  "}, {"evidence": []},
    {"evidence": [{"page": True, "quote": "Cover"}]},
    {"evidence": [{"page": 2, "quote": "Cover"}]},
    {"evidence": [{"page": 1, "quote": "cover"}]},
    {"variants": None},
])
def test_rejects_identity_with_invalid_fields_or_evidence(monkeypatch, change):
    review = {"status": "match", "reason": "Model covered.",
              "evidence": [{"page": 1, "quote": "Cover"}], **change}
    monkeypatch.setattr(identity, "create_response", Mock(return_value=response(review)))

    with pytest.raises(ValueError):
        identity.identify_document("Acme", "X100", pages(["Cover"]))


@pytest.mark.parametrize(("page", "quote"), [(8, "Hidden"), (9, "unsent"), (9, "end start")])
def test_rejects_quotes_not_contained_in_one_sent_fragment(monkeypatch, page, quote):
    selected = [{"page": 9, "text": "first end"}, {"page": 9, "text": "start last"}]
    monkeypatch.setattr(identity, "select_identity_content", lambda pages, model, *, fits: (
        selected if fits(selected) else []
    ))
    reply = {"status": "match", "reason": "Model covered.",
             "evidence": [{"page": page, "quote": quote}]}
    monkeypatch.setattr(identity, "create_response", Mock(return_value=response(reply)))

    with pytest.raises(ValueError, match="does not match the cited content"):
        identity.identify_document("Acme", "X100", pages([""] * 7 + ["Hidden", "unsent"]))


@pytest.mark.parametrize("reply", [
    {"status": "incomplete", "output": []},
    {"status": "completed", "output": [{"type": "function_call"}]},
    {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal"}]}]},
    {"status": "completed", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": "not JSON"},
    ]}]},
])
def test_rejects_unusable_replies_without_retry(monkeypatch, reply):
    create = Mock(return_value=reply)
    monkeypatch.setattr(identity, "create_response", create)

    with pytest.raises(ValueError):
        identity.identify_document("Acme", "X100", pages(["Manual"]))
    create.assert_called_once()


def test_rejects_identity_json_with_repeated_fields(monkeypatch):
    reply = response({"status": "not_confirmed", "reason": "Unclear.", "evidence": []})
    part = reply["output"][-1]["content"][0]
    part["text"] = '{"status": "match", ' + part["text"][1:]
    monkeypatch.setattr(identity, "create_response", Mock(return_value=reply))

    with pytest.raises(ValueError, match="structured JSON"):
        identity.identify_document("Acme", "X100", pages(["Manual"]))


def test_sends_long_text_unchanged_when_the_counted_request_fits(monkeypatch, counted):
    records = pages(["A" * 40_000, "X100 Middle", "B" * 40_000])
    counted.return_value = 24_000
    create = Mock(return_value=response({"status": "not_confirmed", "reason": "Unclear.", "evidence": []}))
    monkeypatch.setattr(identity, "create_response", create)

    identity.identify_document("Acme", "X100", records)
    counted.assert_called_once_with(create.call_args.args[0])
    assert json.loads(create.call_args.args[0]["input"])["pages"] == records


def test_sends_only_the_counted_request_after_reducing_edge_pages(monkeypatch, counted):
    records = pages(["Acme X100", "Middle", "End"])
    counted.side_effect = [24_001, 24_000]
    create = Mock(return_value=response({"status": "not_confirmed", "reason": "Unclear.", "evidence": []}))
    monkeypatch.setattr(identity, "create_response", create)

    identity.identify_document("Acme", "X100", records)

    first, final = [call.args[0] for call in counted.call_args_list]
    assert json.loads(first["input"])["pages"] == records
    assert json.loads(final["input"])["pages"] == [records[0], records[-1]]
    create.assert_called_once_with(final)


@pytest.mark.parametrize("edge_count", [5, 3], ids=["full-readable-edges", "reduced-readable-edges"])
def test_sends_readable_edge_pages_within_budget_when_the_selection_is_blank(monkeypatch, counted, edge_count):
    records = pages([None, " ", None, "", " "] + ["Manual"] * 12 + ["", None, " ", "", None])
    readable = records[5:-5]
    limit = identity.DOCUMENT_IDENTITY_INPUT_TOKENS

    def count_request(payload):
        selected = json.loads(payload["input"])["pages"]
        return limit + (sum(bool(record["text"].strip()) for record in selected) > 2 * edge_count)

    counted.side_effect = count_request
    review = {"status": "match", "reason": "Specific manual.",
              "evidence": [{"page": 6, "quote": "Manual"}]}
    create = Mock(return_value=response(review))
    monkeypatch.setattr(identity, "create_response", create)

    assert identity.identify_document("Acme", "X100", records) == identity.DocumentIdentity(**review)
    create.assert_called_once()
    payload = create.call_args.args[0]
    assert payload is counted.call_args.args[0]
    assert json.loads(payload["input"])["pages"] == readable[:edge_count] + readable[-edge_count:]


@pytest.mark.parametrize(("counts", "error"), [
    pytest.param([24_001], "exceed the input token budget", id="over-budget"),
    pytest.param([RuntimeError("Counter unavailable.")], "Counter unavailable", id="count-failed"),
])
def test_does_not_generate_when_the_budget_cannot_be_verified(monkeypatch, counted, counts, error):
    counted.side_effect = counts
    create = Mock()
    monkeypatch.setattr(identity, "create_response", create)

    with pytest.raises(RuntimeError, match=error):
        identity.identify_document("Acme", "X100", pages(["Manual"]))

    counted.assert_called_once()
    create.assert_not_called()


def test_keeps_valid_variants_and_discards_invalid_ones_without_changing_identity(monkeypatch, caplog):
    records = pages(["Acme X100\nManual", "X100-A: configuration A", "X100-B: configuration B"])
    citation = {"page": 1, "quote": "Acme X100 Manual"}
    first = {"page": 2, "quote": "X100-A: configuration A"}
    second = {"page": 3, "quote": "X100-B: configuration B"}
    assessment = {"status": "match", "reason": "Shared manual.", "evidence": [citation],
                  "variants": [
                      {"name": "X100-A", "evidence": [first]},
                      {"name": " ", "evidence": [first]},
                      {"name": "X100-Z", "evidence": []},
                      {"name": "X100-C", "evidence": [first, {"page": 3, "quote": "configuration C"}]},
                      {"name": "X100-D", "evidence": [{"page": 4, "quote": "X100-D"}]},
                      {"name": "X100-B", "evidence": [second]},
                  ]}
    create = Mock(return_value=response(assessment))
    monkeypatch.setattr(identity, "create_response", create)

    result = identity.identify_document("Acme", "X100", records)

    assert result.status == "match"
    assert result.evidence == [citation]
    assert result.variants == (
        identity.DocumentVariant("X100-A", [first]), identity.DocumentVariant("X100-B", [second]),
    )
    assert "Discarded document variant" in caplog.text
    create.assert_called_once()


def test_rejects_match_without_identity_evidence_even_with_a_valid_variant(monkeypatch):
    citation = {"page": 1, "quote": "X100-A"}
    assessment = {"status": "match", "reason": "Applicable.", "evidence": [],
                  "variants": [{"name": "X100-A", "evidence": [citation]}]}
    monkeypatch.setattr(identity, "create_response", Mock(return_value=response(assessment)))

    with pytest.raises(ValueError, match="identity evidence"):
        identity.identify_document("Acme", "X100", pages(["X100-A"]))
