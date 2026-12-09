"""Test whether documents correspond to the requested equipment model."""

import json
from unittest.mock import Mock

import pytest

from backend.document_identity import identity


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
def test_model_matching_selects_original_page_and_neighbors(text, matches):
    records = pages(["Other text"] * 17)
    records[8]["text"] = text
    expected = records[:5] + (records[7:10] if matches else []) + records[-5:]

    assert identity.select_identity_content(records, "525 / Ks", fits=lambda _: True) == expected


def test_short_document_is_not_duplicated():
    records = pages(["First", "", "Last"])

    assert identity.select_identity_content(records, "525KS", fits=lambda _: True) == records


@pytest.mark.parametrize(("budget", "edge_count"), [(100, 5), (90, 4), (70, 3), (49, 2), (25, 1)])
def test_edges_shrink_symmetrically_without_truncation(budget, edge_count):
    records = pages(["x" * 10] * 16)

    assert identity.select_identity_content(
        records, "525KS", fits=lambda block: sum(len(record["text"]) for record in block) <= budget,
    ) == (
        records[:edge_count] + records[-edge_count:]
    )


def test_contiguous_pages_become_merged_original_text_windows_if_full_pages_do_not_fit():
    records = pages(["."] * 17)
    prefix = "A" * 1_000 + " "
    match = "525/KS" + " " * 20 + "525ks"
    records[8]["text"] = prefix + match + " " + "B" * 1_000
    contents = identity.select_identity_content(
        records, "525KS", fits=lambda block: sum(len(record["text"]) for record in block) <= 600,
    )
    fragment = records[8]["text"][len(prefix)-250:len(prefix)+len(match)+250]

    assert contents == records[:5] + [{"page": 9, "text": fragment}] + records[-5:]


def test_sampling_is_distributed_and_deduplicates_identical_windows_within_page():
    records = pages(["."] * 17)
    for index in range(5, 12):
        context = str(index) * 249 + " 525KS " + str(index) * 249
        records[index]["text"] = context + " " * 600 + context

    selected = identity.select_identity_content(
        records, "525KS", fits=lambda block: sum(len(record["text"]) for record in block) <= 1_525,
    )

    assert [record["page"] for record in selected[5:-5]] == [6, 9, 12]
    assert sum(len(record["text"]) for record in selected) == 1_525


def test_identity_request_and_response_validation(monkeypatch, counted):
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
    counted.assert_called_once_with(payload)
    assert payload["max_output_tokens"] == 8_000
    assert json.loads(payload["input"]) == {
        "manufacturer": " ACME ", "model": "525 / KS", "pages": records,
    }
    assert payload["model"] == "gpt-6-luna"
    assert payload["reasoning"] == {"effort": "medium"}
    assert payload["truncation"] == "disabled"
    assert "tools" not in payload
    assert payload["text"]["format"]["strict"] is True
    assert "variants" in payload["text"]["format"]["schema"]["required"]


@pytest.mark.parametrize("status", ["mismatch", "not_confirmed"])
def test_valid_nonmatching_statuses(monkeypatch, status):
    evidence = [{"page": 1, "quote": "C200 only"}] if status == "mismatch" else []
    review = {"status": status, "reason": "Other equipment.", "evidence": evidence}
    monkeypatch.setattr(identity, "create_response", Mock(return_value=response(review)))

    assert identity.identify_document("Acme", "X100", pages(["C200 only"])).status == status


@pytest.mark.parametrize("change", [
    {"unsupported": True}, {"status": "unknown"}, {"reason": "  "}, {"evidence": []},
    {"evidence": [{"page": True, "quote": "Cover"}]},
    {"evidence": [{"page": 2, "quote": "Cover"}]},
    {"evidence": [{"page": 1, "quote": "cover"}]},
    {"variants": None},
])
def test_invalid_response_schema_or_evidence_is_an_error(monkeypatch, change):
    review = {"status": "match", "reason": "Model covered.",
              "evidence": [{"page": 1, "quote": "Cover"}], **change}
    monkeypatch.setattr(identity, "create_response", Mock(return_value=response(review)))

    with pytest.raises(ValueError):
        identity.identify_document("Acme", "X100", pages(["Cover"]))


@pytest.mark.parametrize(("page", "quote"), [(8, "Hidden"), (9, "unsent"), (9, "end start")])
def test_citation_cannot_use_unsent_pages_or_join_separate_fragments(monkeypatch, page, quote):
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
def test_bad_provider_reply_fails_without_retry(monkeypatch, reply):
    create = Mock(return_value=reply)
    monkeypatch.setattr(identity, "create_response", create)

    with pytest.raises(ValueError):
        identity.identify_document("Acme", "X100", pages(["Manual"]))
    create.assert_called_once()


def test_identity_uses_tokens(monkeypatch, counted):
    records = pages(["A" * 40_000, "X100 Middle", "B" * 40_000])
    counted.return_value = 24_000
    create = Mock(return_value=response({"status": "not_confirmed", "reason": "Unclear.", "evidence": []}))
    monkeypatch.setattr(identity, "create_response", create)

    assert identity.identify_document("Acme", "X100", records).status == "not_confirmed"
    counted.assert_called_once_with(create.call_args.args[0])
    assert json.loads(create.call_args.args[0]["input"])["pages"] == records


def test_identity_verifies_adjusted_whole_request_and_preserves_complete_edges(monkeypatch, counted):
    records = pages(["Acme X100", "Middle", "End"])
    counted.side_effect = [24_001, 24_000]
    create = Mock(return_value=response({"status": "not_confirmed", "reason": "Unclear.", "evidence": []}))
    monkeypatch.setattr(identity, "create_response", create)

    identity.identify_document("Acme", "X100", records)

    first, final = [call.args[0] for call in counted.call_args_list]
    assert json.loads(first["input"])["pages"] == records
    assert json.loads(final["input"])["pages"] == [records[0], records[-1]]
    create.assert_called_once_with(final)


@pytest.mark.parametrize("tokens", [24_001, None, True, RuntimeError("Counter unavailable.")])
def test_identity_does_not_generate_without_verified_budget(monkeypatch, counted, tokens):
    if isinstance(tokens, Exception):
        counted.side_effect = tokens
    else:
        counted.return_value = tokens
    create = Mock()
    monkeypatch.setattr(identity, "create_response", create)

    with pytest.raises(RuntimeError):
        identity.identify_document("Acme", "X100", pages(["Manual"]))

    counted.assert_called_once()
    create.assert_not_called()


def test_variant_evidence_is_validated_independently(monkeypatch, caplog):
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
    assert caplog.text.count("Discarded document variant") == 4
    create.assert_called_once()


def test_valid_variant_cannot_rescue_invalid_identity(monkeypatch):
    citation = {"page": 1, "quote": "X100-A"}
    assessment = {"status": "match", "reason": "Applicable.", "evidence": [],
                  "variants": [{"name": "X100-A", "evidence": [citation]}]}
    monkeypatch.setattr(identity, "create_response", Mock(return_value=response(assessment)))

    with pytest.raises(ValueError, match="identity evidence"):
        identity.identify_document("Acme", "X100", pages(["X100-A"]))
