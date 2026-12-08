"""
Checks the content of authorized technical documents to verify
that they correspond to the requested equipment.
"""

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from backend.integrations.openai import completed_output, create_response, read_output_json, strict_object
from backend.settings import (
    DOCUMENT_IDENTITY_EDGE_PAGES,
    DOCUMENT_IDENTITY_MAX_CHARS,
    DOCUMENT_IDENTITY_RADIUS,
    LEGAL_MAX_OUTPUT_TOKENS,
    LEGAL_MODEL,
    LEGAL_REASONING_EFFORT,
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
    """Keep a model refinement and its independently validated citations."""

    name: str
    evidence: list[dict]


@dataclass(frozen=True)
class DocumentIdentity:
    """Keep the validated identity decision and its supporting citations."""

    status: Literal["match", "mismatch", "not_confirmed"]
    reason: str
    evidence: list[dict]
    variants: tuple[DocumentVariant, ...] = ()


def identify_document(manufacturer: str, model: str, pages: list[dict]) -> DocumentIdentity:
    """Interpret a single authorized PDF, raising on technical or validation errors."""
    selected = select_identity_content(pages, model)
    if not any(record["text"].strip() for record in selected):
        raise ValueError("No readable document identity content.")
    response = create_response({
        "model": LEGAL_MODEL,
        "reasoning": {"effort": LEGAL_REASONING_EFFORT},
        "instructions": _PROMPT.read_text(encoding="utf-8"),
        "input": json.dumps({
            "manufacturer": manufacturer,
            "model": model,
            "pages": selected,
        }, ensure_ascii=False),
        "max_output_tokens": LEGAL_MAX_OUTPUT_TOKENS,
        "truncation": "disabled",
        "text": {"format": _FORMAT},
    })
    output = completed_output(response)
    if any(item["type"] == "function_call" for item in output):
        raise ValueError("Document identification does not allow tool calls.")
    return _validate_identity(read_output_json(output), selected)


def model_comparison_key(model: str) -> str:
    """Compare model spellings without modifying the original name."""
    return re.sub(_MODEL_SEPARATORS, "", model).casefold()


def select_identity_content(
    pages: list[dict], model: str, *, max_chars: int = DOCUMENT_IDENTITY_MAX_CHARS
) -> list[dict]:
    """Keep complete edge pages and fit model-related evidence in the remaining budget."""
    if not pages:
        return []
    records = [{"page": page["page"], "text": page["text"]} for page in pages]
    indices = range(len(records))
    for edge_count in range(DOCUMENT_IDENTITY_EDGE_PAGES, 0, -1):
        edges = sorted(set(indices[:edge_count]) | set(indices[-edge_count:]))
        remaining = max_chars - sum(len(records[index]["text"]) for index in edges)
        if remaining >= 0:
            break
    edge_records = [records[index] for index in edges]
    if remaining <= 0 or len(edges) == len(records):
        return edge_records

    model_pattern = _model_pattern(model)
    if model_pattern is None:
        return edge_records
    matches = {
        index: hits
        for index, record in enumerate(records)
        if (hits := list(model_pattern.finditer(record["text"])))
    }
    intermediate = sorted({
        neighbor
        for index in matches
        for neighbor in range(max(0, index - 1), min(len(records), index + 2))
    } - set(edges))
    if sum(len(records[index]["text"]) for index in intermediate) <= remaining:
        extra = [records[index] for index in intermediate]
    else:
        fragments = [
            {"page": records[index]["page"], "text": fragment}
            for index in intermediate if index in matches
            for fragment in _match_fragments(records[index]["text"], matches[index])
        ]
        extra = _sample_fragments(fragments, remaining)
    return sorted([*edge_records, *extra], key=lambda record: record["page"])


def _model_pattern(model: str) -> re.Pattern | None:
    """Match the model as a prefix without swallowing a preceding identifier character."""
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


def _sample_fragments(fragments: list[dict], remaining: int) -> list[dict]:
    """Sample evenly spaced positions without cutting fragments to fit."""
    if sum(len(fragment["text"]) for fragment in fragments) <= remaining:
        return fragments
    eligible = [fragment for fragment in fragments if len(fragment["text"]) <= remaining]
    if not eligible:
        return []
    eligible_size = sum(len(fragment["text"]) for fragment in eligible)
    if eligible_size <= remaining:
        return eligible
    count = max(1, remaining * len(eligible) // eligible_size)
    while count > 1:
        sample = [
            eligible[index * (len(eligible) - 1) // (count - 1)]
            for index in range(count)
        ]
        if sum(len(fragment["text"]) for fragment in sample) <= remaining:
            return sample
        count //= 2
    return [eligible[len(eligible) // 2]]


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
