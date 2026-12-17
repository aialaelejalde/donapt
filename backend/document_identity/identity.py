"""
Checks the content of authorized technical documents to verify
that they correspond to the requested equipment.
"""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Literal

from backend.integrations.openai import (
    completed_output, count_input_tokens, create_response, metered_response, read_output_json, strict_object,
)
from backend.integrations.processing_interruption import check_cancelled
from backend.settings import (
    DOCUMENT_IDENTITY_EDGE_PAGES,
    DOCUMENT_IDENTITY_INPUT_TOKENS,
    DOCUMENT_IDENTITY_MODEL,
    DOCUMENT_IDENTITY_OUTPUT_TOKENS,
    DOCUMENT_IDENTITY_RADIUS,
    DOCUMENT_IDENTITY_REASONING_EFFORT,
)


_PROMPT = Path(__file__).with_name("prompts") / "document_identity.txt"
_STATUSES = ("match", "mismatch", "not_confirmed")
_MODEL_SEPARATORS = r"[\s/\-\u2010-\u2015]"
_STRING = {"type": "string"}
_LOGGER = logging.getLogger(__name__)
_CITATIONS = {"type": "array", "items": strict_object({
    "page": {"type": "integer"},
    "quote": _STRING,
})}
_FORMAT = {
    "type": "json_schema",
    "name": "document_identity",
    "strict": True,
    "schema": strict_object({
        "status": {"type": "string", "enum": list(_STATUSES)},
        "reason": _STRING,
        "evidence": _CITATIONS,
        "variants": {"type": "array", "items": strict_object({
            "name": _STRING,
            "evidence": _CITATIONS,
        })},
    }),
}


@dataclass(frozen=True)
class DocumentVariant:
    """Store a more specific model name and its supporting quotes."""

    name: str
    evidence: list[dict]


@dataclass(frozen=True)
class DocumentIdentity:
    """Store the identity result and its supporting quotes."""

    status: Literal["match", "mismatch", "not_confirmed"]
    reason: str
    evidence: list[dict]
    variants: tuple[DocumentVariant, ...] = ()


def identify_document(manufacturer: str, model: str, pages: list[dict]) -> DocumentIdentity:
    """Check whether the supplied pages describe the requested equipment."""
    if not any((record["text"] or "").strip() for record in pages):
        raise ValueError("No readable document identity content.")

    instructions = _PROMPT.read_text(encoding="utf-8")
    verified = None
    verified_tokens = None
    rejected: set[tuple[tuple[int, str], ...]] = set()

    def fits(selected: list[dict]) -> bool:
        nonlocal verified, verified_tokens
        key = tuple((record["page"], record["text"]) for record in selected)
        if key in rejected:
            return False
        payload = _build_identity_request(manufacturer, model, selected, instructions=instructions)
        tokens = count_input_tokens(payload)
        if tokens > DOCUMENT_IDENTITY_INPUT_TOKENS:
            rejected.add(key)
            return False
        verified = payload
        verified_tokens = tokens
        return True

    selected = select_identity_content(pages, model, fits=fits)
    if not any(record["text"].strip() for record in selected):
        readable = [record for record in pages if (record["text"] or "").strip()]
        selected = select_identity_content(readable, "", fits=fits)
    if verified is None or not any(record["text"].strip() for record in selected):
        raise ValueError("No readable, budget-verified document identity content.")
    started = monotonic()
    response = None
    try:
        response = metered_response(verified, create_response, verified_tokens)
    finally:
        _LOGGER.info("Document identity generation took %.3f s; counted input tokens=%s",
                     monotonic() - started, verified_tokens)
        if response is None:
            _LOGGER.info("Document identity generation reported usage: %s", None)
    usage = response.get("usage")
    if isinstance(usage, dict):
        usage = {key: usage[key] for key in ("input_tokens", "output_tokens") if type(usage.get(key)) is int}
    else:
        usage = None
    _LOGGER.info("Document identity generation reported usage: %s", usage)
    output = completed_output(response)
    if any(item["type"] == "function_call" for item in output):
        raise ValueError("Document identification does not allow tool calls.")
    return _validate_identity(read_output_json(output, reject_duplicate_keys=True), selected)


def _build_identity_request(
    manufacturer: str, model: str, selected: list[dict], *, instructions: str,
) -> dict:
    """Build the complete request for already selected identity evidence."""
    return {
        "model": DOCUMENT_IDENTITY_MODEL,
        "reasoning": {"effort": DOCUMENT_IDENTITY_REASONING_EFFORT},
        "instructions": instructions,
        "input": json.dumps({
            "manufacturer": manufacturer,
            "model": model,
            "pages": selected,
        }, ensure_ascii=False),
        "max_output_tokens": DOCUMENT_IDENTITY_OUTPUT_TOKENS,
        "truncation": "disabled",
        "text": {"format": _FORMAT},
    }


def model_comparison_key(model: str) -> str:
    """Normalize a model name for comparison."""
    return re.sub(_MODEL_SEPARATORS, "", model).casefold()


def select_identity_content(
    pages: list[dict], model: str, *, fits: Callable[[list[dict]], bool],
) -> list[dict]:
    """Keep complete edge pages and fit model-related evidence in the remaining budget."""
    if not pages:
        return []
    records = [{"page": page["page"], "text": page["text"] or ""} for page in pages]
    indices = range(len(records))
    previous_edges = []
    for edge_count in range(DOCUMENT_IDENTITY_EDGE_PAGES, 0, -1):
        edges = sorted(set(indices[:edge_count]) | set(indices[-edge_count:]))
        if edges == previous_edges:
            continue
        previous_edges = edges
        edge_records = [records[index] for index in edges]
        if fits(edge_records):
            break
    else:
        raise RuntimeError("Mandatory document identity pages exceed the input token budget.")
    if len(edges) == len(records):
        return edge_records

    model_pattern = _model_pattern(model)
    if model_pattern is None:
        return edge_records
    matches = {}
    for index, record in enumerate(records):
        check_cancelled()
        if hits := list(model_pattern.finditer(record["text"])):
            matches[index] = hits
    intermediate = sorted({
        neighbor
        for index in matches
        for neighbor in range(max(0, index - 1), min(len(records), index + 2))
    } - set(edges))
    if not intermediate:
        return edge_records

    def combined(extra: list[dict]) -> list[dict]:
        return sorted([*edge_records, *extra], key=lambda record: record["page"])

    full = combined([records[index] for index in intermediate])
    if fits(full):
        return full
    fragments = [
        {"page": records[index]["page"], "text": fragment}
        for index in intermediate if index in matches
        for fragment in _match_fragments(records[index]["text"], matches[index])
    ]
    size = len(fragments)
    while size:
        candidate = combined(_sample_fragments(fragments, size))
        if candidate != full and fits(candidate):
            return candidate
        size //= 2
    return edge_records


def _model_pattern(model: str) -> re.Pattern | None:
    """Build a pattern to find model names with optional separators and suffixes."""
    characters = re.sub(_MODEL_SEPARATORS, "", model)
    if not characters:
        return None
    spelling = (_MODEL_SEPARATORS + "*").join(map(re.escape, characters))
    return re.compile(r"(?<![^\W_])" + spelling, re.IGNORECASE)


def _match_fragments(text: str, matches: list[re.Match]) -> list[str]:
    """Merge overlapping windows and keep the first occurrence of identical text."""
    spans = []
    for match in matches:
        start = max(0, match.start() - DOCUMENT_IDENTITY_RADIUS)
        end = min(len(text), match.end() + DOCUMENT_IDENTITY_RADIUS)
        if spans and start < spans[-1][1]:
            spans[-1] = (spans[-1][0], max(end, spans[-1][1]))
        else:
            spans.append((start, end))
    return list(dict.fromkeys(text[start:end] for start, end in spans))


def _sample_fragments(fragments: list[dict], size: int) -> list[dict]:
    """Select evenly spaced fragments, including both ends when possible."""
    if size == 1:
        return [fragments[len(fragments) // 2]]
    return [fragments[index * (len(fragments) - 1) // (size - 1)] for index in range(size)]


def _validate_identity(assessment: object, selected: list[dict]) -> DocumentIdentity:
    """Validate shape and literal citations in individual transmitted fragments."""
    if not isinstance(assessment, dict) or assessment.keys() != {"status", "reason", "evidence", "variants"}:
        raise ValueError("Invalid document identity fields.")
    status, reason, evidence = assessment["status"], assessment["reason"], assessment["evidence"]
    if status not in _STATUSES or not isinstance(reason, str) or not reason.strip():
        raise ValueError("Invalid document identity status or reason.")
    if not isinstance(evidence, list) or (status != "not_confirmed" and not evidence):
        raise ValueError("Invalid or missing document identity evidence.")
    if not isinstance(assessment["variants"], list):
        raise ValueError("Invalid document identity variants list.")
    sent = {}
    for record in selected:
        sent.setdefault(record["page"], []).append(" ".join(record["text"].split()))
    _validate_citations(evidence, sent)
    variants = []
    for index, variant in enumerate(assessment["variants"], 1):
        try:
            if not isinstance(variant, dict) or variant.keys() != {"name", "evidence"}:
                raise ValueError("Invalid variant fields.")
            name, citations = variant["name"], variant["evidence"]
            if not isinstance(name, str) or not name.strip():
                raise ValueError("A variant requires a nonblank name.")
            if not isinstance(citations, list) or not citations:
                raise ValueError("A variant requires documentary evidence.")
            _validate_citations(citations, sent)
        except ValueError as error:
            _LOGGER.warning("Discarded document variant %d: %s", index, error)
        else:
            variants.append(DocumentVariant(name, citations))
    return DocumentIdentity(status, reason, evidence, tuple(variants))


def _validate_citations(evidence: list, sent: dict[int, list[str]]) -> None:
    """Verify that each quotation appears entirely within one fragment of its cited page."""
    for citation in evidence:
        if not isinstance(citation, dict) or citation.keys() != {"page", "quote"}:
            raise ValueError("Invalid document identity citation fields.")
        page, quote = citation["page"], citation["quote"]
        if type(page) is not int or page < 1 or not isinstance(quote, str):
            raise ValueError("Invalid document identity citation.")
        normalized = " ".join(quote.split())
        if not normalized or not any(normalized in fragment for fragment in sent.get(page, ())):
            raise ValueError("Document identity evidence does not match the cited content.")
