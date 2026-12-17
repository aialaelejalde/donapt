"""
Manage the contextual evaluation of technical
compatibility requirements.
"""


import json
from pathlib import Path

from backend.compatibility.schema import ContextualResponse
from backend.integrations.openai import completed_output, count_input_tokens, create_response, metered_response, read_output_json
from backend.integrations.temporary_process import SafeWorkerError, WorkerError, run_timed
from backend.settings import (
    COMPATIBILITY_INPUT_TOKENS, COMPATIBILITY_MODEL, COMPATIBILITY_OUTPUT_TOKENS,
    COMPATIBILITY_REASONING_EFFORT, COMPATIBILITY_TIMEOUT,
)

_PROMPT = Path(__file__).with_name("prompts") / "contextual_evaluation.txt"


class ContextualFailure(ValueError):
    """Identify the failed request step without storing response content."""

    def __init__(self, code: str, cause: str | None = None):
        super().__init__(code)
        self.code = code
        self.cause = cause


def evaluate(context):
    """Prepare the evaluation request, check token limits and return the structured response."""
    try:
        instructions = _PROMPT.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ContextualFailure("prompt_read_failed", type(error).__name__) from None
    request = {
        "model": COMPATIBILITY_MODEL,
        "reasoning": {"effort": COMPATIBILITY_REASONING_EFFORT},
        "instructions": instructions,
        "text": {"format": {
            "type": "json_schema", "name": "compatibility_evaluation", "strict": True,
            "schema": ContextualResponse.model_json_schema(),
        }},
        "input": json.dumps(context, ensure_ascii=False),
        "truncation": "disabled",
        "store": False,
        "max_output_tokens": COMPATIBILITY_OUTPUT_TOKENS,
    }
    try:
        count = count_input_tokens(request)
    except (ValueError, RuntimeError, OSError) as error:
        raise ContextualFailure("token_count_failed", _safe_cause(error)) from None
    if type(count) is not int or not 0 <= count <= COMPATIBILITY_INPUT_TOKENS:
        cause = "Input limit exceeded" if type(count) is int and count > COMPATIBILITY_INPUT_TOKENS else "Invalid count"
        raise ContextualFailure("input_budget_not_verified_or_exceeded", cause)
    try:
        response = metered_response(
            request, create_response, count,
            timed=lambda send, payload: run_timed(send, COMPATIBILITY_TIMEOUT, payload, COMPATIBILITY_TIMEOUT),
        )
    except TimeoutError:
        raise ContextualFailure("generation_timeout") from None
    except (ValueError, RuntimeError, OSError) as error:
        raise ContextualFailure("generation_failed", _safe_cause(error)) from None
    usage = response.get("usage")
    output_tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
    if response.get("incomplete_details") or (
        type(output_tokens) is int and output_tokens >= COMPATIBILITY_OUTPUT_TOKENS
    ):
        cause = "Output limit reached" if type(output_tokens) is int and output_tokens >= COMPATIBILITY_OUTPUT_TOKENS else "Incomplete output"
        raise ContextualFailure("incomplete_response", cause)
    try:
        output = completed_output(response)
    except ValueError as error:
        raise ContextualFailure("invalid_response", str(error)) from None
    if any(item.get("type") == "function_call" for item in output):
        raise ContextualFailure("invalid_response", "Unexpected tool call")
    try:
        return read_output_json(output, reject_duplicate_keys=True)
    except ValueError as error:
        raise ContextualFailure("invalid_response", str(error)) from None


def _safe_cause(error):
    """Return a sanitized error description for internal diagnostics."""
    if isinstance(error, (SafeWorkerError, WorkerError)):
        return str(error)
    return type(error).__name__
