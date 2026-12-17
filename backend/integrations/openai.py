"""
Handles communication with the OpenAI API, including
sending requests and receiving model responses.
"""

import json
import logging
import os
from contextlib import closing
from functools import partial
from hashlib import sha256
from time import monotonic

import requests

from backend.integrations.processing_interruption import check_cancelled
from backend.integrations.usage import DispatchExpired, billable, budget_enabled, check_send_deadline

from backend.integrations.temporary_process import SafeWorkerError, WorkerError, run_timed
from backend.settings import (
    OPENAI_CONNECT_TIMEOUT,
    OPENAI_LONG_CONTEXT_TOKENS,
    OPENAI_MAX_RESPONSE_BYTES,
    OPENAI_REQUEST_TIMEOUT,
    OPENAI_RATES,
    OPENAI_TOKEN_COUNT_TIMEOUT,
)

OPENAI_URL = "https://api.openai.com/v1/responses"
OPENAI_TOKEN_COUNT_URL = f"{OPENAI_URL}/input_tokens"
_TOKEN_COUNT_FIELDS = frozenset({
    "access_programs", "conversation", "input", "instructions", "model",
    "parallel_tool_calls", "personality", "previous_response_id", "reasoning",
    "text", "tool_choice", "tools", "truncation",
})
_LOGGER = logging.getLogger(__name__)


class OpenAIRequestError(SafeWorkerError):
    def __init__(self, message: str, code: str, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


def create_response(payload: dict, timeout: float = OPENAI_REQUEST_TIMEOUT, *, send_before=None) -> dict:
    """Send a request to OpenAI without automatic retries.

    Disable response storage and limit the response size to
    prevent unexpected memory usage. Return the parsed JSON.
    """
    body = {**payload, "store": False, "stream": False}
    if send_before is None:
        return _post(OPENAI_URL, body, timeout)
    return _post(OPENAI_URL, body, timeout, send_before=send_before)


def metered_response(payload, send, input_tokens=None, *, timed=None):
    def dispatch(body, deadline=None):
        if timed is None:
            return send(body) if deadline is None else send(body, send_before=deadline)
        if deadline is None:
            return timed(send, body)
        response = timed(partial(_guarded_response, send, deadline), body)
        if response is None:
            raise DispatchExpired()
        return response

    if not budget_enabled():
        return dispatch(payload)
    if not os.environ.get("OPENAI_API_KEY", "").strip():
        raise ValueError("OPENAI_API_KEY is not configured.")
    if input_tokens is None:
        input_tokens = count_input_tokens(payload)
    output_limit = payload["max_output_tokens"]
    model = payload["model"]
    maximum = _cost(model, input_tokens, output_limit, 0, input_tokens)

    def measure(response):
        usage = response.get("usage")
        if not isinstance(usage, dict):
            return None
        entered, generated = usage.get("input_tokens"), usage.get("output_tokens")
        details = usage.get("input_tokens_details")
        details = details if isinstance(details, dict) else {}
        cached = details.get("cached_tokens", 0)
        if any(type(n) is not int or n < 0 for n in (entered, generated, cached)) or cached > entered:
            return None
        written = details.get("cache_write_tokens", entered - cached)
        if type(written) is not int or not 0 <= written <= entered - cached:
            return None
        return _cost(model, entered, generated, cached, written)

    key = sha256(json.dumps(payload, sort_keys=True).encode()).digest()
    return billable(lambda deadline: dispatch({**payload, "service_tier": "default"}, deadline),
                    maximum, measure, ("openai", key))


def _guarded_response(send, deadline, *args):
    try:
        return send(*args, send_before=deadline)
    except DispatchExpired:
        return None


def _cost(model, entered, generated, cached, written):
    ordinary_rate, cache_rate, write_rate, output_rate = OPENAI_RATES[model]
    if entered > OPENAI_LONG_CONTEXT_TOKENS:
        ordinary_rate *= 2
        cache_rate *= 2
        write_rate *= 2
        output_rate = output_rate * 3 // 2
    total = ((entered - cached - written) * ordinary_rate + cached * cache_rate
             + written * write_rate + generated * output_rate)
    return (total + 999_999) // 1_000_000


def count_input_tokens(payload: dict) -> int:
    """Count input tokens using the parameters accepted by the token counting API."""
    body = {key: value for key, value in payload.items() if key in _TOKEN_COUNT_FIELDS}
    started = monotonic()
    verified = None
    try:
        response = run_timed(_post, OPENAI_TOKEN_COUNT_TIMEOUT, OPENAI_TOKEN_COUNT_URL, body, OPENAI_TOKEN_COUNT_TIMEOUT)
        tokens = response.get("input_tokens")
        if type(tokens) is not int or tokens < 0:
            raise SafeWorkerError("OpenAI returned an invalid input token count.")
        verified = tokens
    except TimeoutError:
        raise SafeWorkerError("OpenAI input token count timed out.") from None
    except (WorkerError, OSError) as error:
        raise SafeWorkerError("OpenAI input token count failed: " +
                              (str(error) if isinstance(error, WorkerError) else "worker unavailable")) from None
    finally:
        _LOGGER.info("OpenAI input token count took %.3f s; input tokens=%s",
                     monotonic() - started, verified)
    return tokens


def _post(url: str, payload: dict, timeout: float, *, send_before=None) -> dict:
    """Send data to the OpenAI API and validate the response."""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise ValueError("OPENAI_API_KEY is not configured.")

    try:
        request = requests.Request(
            "POST",
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
            json=payload,
        ).prepare()

        deadline = monotonic() + timeout
        # Prevent automatic redirects and cookie handling.
        with closing(requests.adapters.HTTPAdapter(max_retries=0)) as adapter:
            check_cancelled()
            check_send_deadline(send_before)
            with adapter.send(
                request,
                stream=True,
                timeout=(min(OPENAI_CONNECT_TIMEOUT, timeout), timeout),
                verify=True,
                proxies={},
            ) as response:
                check_cancelled()
                if monotonic() >= deadline:
                    raise OpenAIRequestError("OpenAI request timed out.", "provider_timeout")
                if not 200 <= response.status_code < 300:
                    raise OpenAIRequestError(
                        f"OpenAI API returned HTTP {response.status_code}.", "provider_http_error",
                        response.status_code,
                    )
                media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if media_type != "application/json":
                    raise SafeWorkerError("OpenAI returned an unexpected content type.")
                if response.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
                    raise SafeWorkerError("OpenAI returned compressed content.")
                length = response.headers.get("Content-Length")
                if length is not None:
                    length = length.strip()
                    if not length.isascii() or not length.isdecimal():
                        raise SafeWorkerError("OpenAI returned an invalid content length.")
                    if int(length) > OPENAI_MAX_RESPONSE_BYTES:
                        raise SafeWorkerError("OpenAI response is too large.")

                body = bytearray()
                for chunk in response.iter_content(chunk_size=16_384):
                    check_cancelled()
                    if monotonic() >= deadline:
                        raise OpenAIRequestError("OpenAI request timed out.", "provider_timeout")
                    if len(body) + len(chunk) > OPENAI_MAX_RESPONSE_BYTES:
                        raise SafeWorkerError("OpenAI response is too large.")
                    body.extend(chunk)
                check_cancelled()
                if monotonic() >= deadline:
                    raise OpenAIRequestError("OpenAI request timed out.", "provider_timeout")

        data = json.loads(body)
    except requests.Timeout:
        raise OpenAIRequestError("OpenAI request timed out.", "provider_timeout") from None
    except (requests.RequestException, OSError):
        raise OpenAIRequestError("OpenAI request failed.", "provider_request_failed") from None
    except (ValueError, RecursionError):
        raise SafeWorkerError("OpenAI returned an invalid response or request.") from None

    if not isinstance(data, dict):
        raise SafeWorkerError("OpenAI returned an invalid response.")
    return data


def strict_object(properties: dict) -> dict:
    """Define an exact object for a Structured Outputs schema."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def completed_output(response: dict) -> list[dict]:
    """Validate response completion and output item types."""
    output = response.get("output")
    if response.get("status") != "completed" or not isinstance(output, list) or not output:
        raise ValueError("OpenAI did not complete the response.")
    if any(
        not isinstance(item, dict) or item.get("type") not in ("reasoning", "message", "function_call")
        for item in output
    ):
        raise ValueError("Unexpected item in the OpenAI response.")
    return output


def read_output_json(output: list[dict], *, reject_duplicate_keys: bool = False) -> object:
    """Extract and parse the structured JSON response."""
    parts = []
    for item in output:
        if item["type"] != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            raise ValueError("Invalid OpenAI message.")
        for part in content:
            if (
                not isinstance(part, dict)
                or part.get("type") != "output_text"
                or not isinstance(part.get("text"), str)
            ):
                raise ValueError("OpenAI did not return structured text.")
            parts.append(part["text"])
    try:
        return json.loads("".join(parts), object_pairs_hook=_unique_object if reject_duplicate_keys else None)
    except (ValueError, RecursionError):
        raise ValueError("Invalid OpenAI structured JSON.") from None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate fields before constructing a JSON object."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field.")
        result[key] = value
    return result
