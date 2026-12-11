"""
Manage the contextual evaluation of technical
compatibility requirements.
"""


import json
from pathlib import Path

from backend.compatibility.schema import ContextualResponse
from backend.integrations.openai import completed_output, count_input_tokens, create_response, read_output_json
from backend.integrations.temporary_process import run_timed
from backend.settings import (
    COMPATIBILITY_INPUT_TOKENS, COMPATIBILITY_MODEL, COMPATIBILITY_OUTPUT_TOKENS,
    COMPATIBILITY_REASONING_EFFORT, COMPATIBILITY_TIMEOUT,
)

_PROMPT = Path(__file__).with_name("prompts") / "contextual_evaluation.txt"


class ContextualFailure(ValueError):
    """Identify the failed request step without storing response content."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def evaluate(context):
    """Prepare the evaluation request, check token limits and return the structured response."""
    request = {
        "model": COMPATIBILITY_MODEL,
        "reasoning": {"effort": COMPATIBILITY_REASONING_EFFORT},
        "instructions": _PROMPT.read_text(encoding="utf-8"),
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
    except (ValueError, RuntimeError, OSError):
        raise ContextualFailure("token_count_failed") from None
    if type(count) is not int or not 0 <= count <= COMPATIBILITY_INPUT_TOKENS:
        raise ContextualFailure("input_budget_not_verified_or_exceeded")
    try:
        response = run_timed(create_response, COMPATIBILITY_TIMEOUT, request, COMPATIBILITY_TIMEOUT)
    except TimeoutError:
        raise ContextualFailure("generation_timeout") from None
    except (ValueError, RuntimeError, OSError):
        raise ContextualFailure("generation_failed") from None
    usage = response.get("usage")
    output_tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
    if response.get("incomplete_details") or (
        type(output_tokens) is int and output_tokens >= COMPATIBILITY_OUTPUT_TOKENS
    ):
        raise ContextualFailure("incomplete_response")
    output = completed_output(response)
    if any(item.get("type") == "function_call" for item in output):
        raise ValueError("Compatibility does not allow tool calls.")
    return read_output_json(output)
