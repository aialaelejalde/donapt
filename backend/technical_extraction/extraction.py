"""Prepare the technical extraction prompt and documentary context, request
structured specifications from the language model, and process its response.
"""

import json
import logging
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from time import monotonic

from backend.document_search.collection import AuthorizedDocument
from backend.integrations.openai import completed_output, count_input_tokens, create_response, metered_response, read_output_json
from backend.integrations.temporary_process import run_timed
from backend.settings import (
    TECHNICAL_EXTRACTION_MODEL, TECHNICAL_EXTRACTION_REASONING_EFFORT, TECHNICAL_EXTRACTION_TIMEOUT,
    TECHNICAL_INPUT_TOKENS, TECHNICAL_OUTPUT_TOKENS,
)
from backend.technical_extraction.catalogue import CATEGORIES, EXTRACTION_GUIDANCE, PARAMETERS
from backend.technical_extraction.retrieval import prepare_retrieval
from backend.technical_extraction.schema import structured_output_schema
from backend.technical_extraction.validation import ValidatedExtraction, validate_extraction


_PROMPT = Path(__file__).with_name("prompts") / "technical_extraction.txt"
_LOGGER = logging.getLogger(__name__)
_prepared_cache: ContextVar[dict | None] = ContextVar("prepared_extraction", default=None)


@contextmanager
def retain_prepared_extraction(cache: dict):
    """Keep preparation and token counts for retries with the same documents."""
    token = _prepared_cache.set(cache)
    try:
        yield
    finally:
        _prepared_cache.reset(token)


def extract_technical_requirements(
    manufacturer: str, model: str, variant_status: str, documents: Sequence[AuthorizedDocument],
) -> ValidatedExtraction | None:
    """Extract once from the final authorized collection, or skip an empty collection."""
    if not documents:
        return None

    base = {
        "model": TECHNICAL_EXTRACTION_MODEL,
        "reasoning": {"effort": TECHNICAL_EXTRACTION_REASONING_EFFORT},
        "instructions": _instructions(),
        "text": {"format": {
            "type": "json_schema", "name": "technical_extraction",
            "strict": True, "schema": structured_output_schema(),
        }},
        "store": False,
        "truncation": "disabled",
        "max_output_tokens": TECHNICAL_OUTPUT_TOKENS,
    }

    def request(content: list[dict]) -> dict:
        return {**base, "input": json.dumps({
            "manufacturer": manufacturer,
            "model": model,
            "variant_status": variant_status,
            "documents": content,
        }, ensure_ascii=False)}

    started = monotonic()
    cache = _prepared_cache.get()

    def count(content: list[dict]) -> int:
        payload = request(content)
        key = payload["input"]
        counts = cache.setdefault("counts", {}) if cache is not None else {}
        if key not in counts:
            result = count_input_tokens(payload)
            if type(result) is int and result >= 0:
                counts[key] = result
            return result
        return counts[key]

    try:
        prepared = cache.get("prepared") if cache is not None else None
        if prepared is None:
            if cache is None:
                prepared = prepare_retrieval(documents, model, count_tokens=count)
            else:
                prepared = prepare_retrieval(
                    documents, model, count_tokens=count, checkpoints=cache.setdefault("retrieval", {}),
                )
    finally:
        _LOGGER.info("Technical retrieval took %.3f s", monotonic() - started)
    if type(prepared.input_tokens) is not int or not 0 <= prepared.input_tokens <= TECHNICAL_INPUT_TOKENS:
        raise RuntimeError("The technical extraction input budget could not be verified.")
    if cache is not None:
        cache["prepared"] = prepared
        cache.pop("counts", None)
        cache.pop("retrieval", None)
    for diagnostic in prepared.diagnostics:
        _LOGGER.warning("Technical retrieval: %s", diagnostic)

    output = _generate_output(request(prepared.payload()), prepared.input_tokens)
    started = monotonic()
    result = None
    try:
        result = validate_extraction(read_output_json(output, reject_duplicate_keys=True), prepared.evidence, model=model)
    finally:
        _LOGGER.info("Technical validation took %.3f s; diagnostics=%s",
                     monotonic() - started, len(result.diagnostics) if result is not None else None)
    return replace(result, retrieval_diagnostics=prepared.diagnostics, document_urls=prepared.document_urls)


def _generate_output(payload: dict, input_tokens: int) -> list[dict]:
    """Return completed generation output without tool calls."""
    started = monotonic()
    response = None
    try:
        response = metered_response(
            payload, create_response, input_tokens, timed=lambda send, request: run_timed(
                send, TECHNICAL_EXTRACTION_TIMEOUT, request, TECHNICAL_EXTRACTION_TIMEOUT,
            ),
        )
    finally:
        _LOGGER.info("Technical generation took %.3f s; counted input tokens=%d",
                     monotonic() - started, input_tokens)
        if response is None:
            _LOGGER.info("Technical generation reported usage: %s", None)
    reported = response.get("usage")
    usage = {
        key: reported[key] for key in ("input_tokens", "output_tokens")
        if isinstance(reported, dict) and type(reported.get(key)) is int
    }
    _LOGGER.info("Technical generation reported usage: %s", usage or None)
    if usage.get("output_tokens", -1) >= TECHNICAL_OUTPUT_TOKENS or response.get("incomplete_details"):
        raise ValueError("OpenAI returned an incomplete or output-limited technical extraction.")
    output = completed_output(response)
    if any(item["type"] == "function_call" for item in output):
        raise ValueError("Technical extraction does not allow tool calls.")
    return output


def _instructions() -> str:
    """Build the extraction instructions using the technical catalogue."""
    catalogue = {
        category: {"essential": {}, "additional_guidance": EXTRACTION_GUIDANCE[category]}
        for category in CATEGORIES
    }
    for name, parameter in PARAMETERS.items():
        entry = {"description": parameter.description,
                 "formats": ["numeric", "range", "set"] if parameter.quantity else ["string"]}
        if parameter.choices:
            entry["allowed_values"] = [*parameter.choices, "unknown"]
        catalogue[parameter.category]["essential"][name] = entry
    return (
        _PROMPT.read_text(encoding="utf-8")
        .replace("{{technical_catalogue}}", json.dumps(catalogue, ensure_ascii=False))
    )
