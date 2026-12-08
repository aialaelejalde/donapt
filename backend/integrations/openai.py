"""
Handles communication with the OpenAI API, including
sending requests and receiving model responses.
"""

import json
import os
from contextlib import closing
from time import monotonic

import requests

from backend.settings import (
    OPENAI_CONNECT_TIMEOUT,
    OPENAI_MAX_RESPONSE_BYTES,
    OPENAI_REQUEST_TIMEOUT,
)

OPENAI_URL = "https://api.openai.com/v1/responses"


def create_response(payload: dict) -> dict:
    """Send a request to OpenAI without automatic retries.

    Disable response storage and limit the response size to
    prevent unexpected memory usage. Return the parsed JSON.
    """
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise ValueError("OPENAI_API_KEY is not configured.")

    try:
        request = requests.Request(
            "POST",
            OPENAI_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
            json={**payload, "store": False, "stream": False},
        ).prepare()

        deadline = monotonic() + OPENAI_REQUEST_TIMEOUT
        # Prevent automatic redirects and cookie handling.
        with closing(requests.adapters.HTTPAdapter(max_retries=0)) as adapter:
            with adapter.send(
                request,
                stream=True,
                timeout=(OPENAI_CONNECT_TIMEOUT, OPENAI_REQUEST_TIMEOUT),
                verify=True,
                proxies={},
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise RuntimeError(f"OpenAI API returned HTTP {response.status_code}.")
                media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if media_type != "application/json":
                    raise RuntimeError("OpenAI returned an unexpected content type.")
                if response.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
                    raise RuntimeError("OpenAI returned compressed content.")
                length = response.headers.get("Content-Length")
                if length is not None:
                    length = length.strip()
                    if not length.isascii() or not length.isdecimal():
                        raise RuntimeError("OpenAI returned an invalid content length.")
                    if int(length) > OPENAI_MAX_RESPONSE_BYTES:
                        raise RuntimeError("OpenAI response is too large.")

                body = bytearray()
                for chunk in response.iter_content(chunk_size=16_384):
                    if monotonic() >= deadline:
                        raise RuntimeError("OpenAI request timed out.")
                    if len(body) + len(chunk) > OPENAI_MAX_RESPONSE_BYTES:
                        raise RuntimeError("OpenAI response is too large.")
                    body.extend(chunk)
                if monotonic() >= deadline:
                    raise RuntimeError("OpenAI request timed out.")

        data = json.loads(body)
    except (requests.RequestException, OSError):
        raise RuntimeError("OpenAI request failed.") from None
    except (ValueError, RecursionError):
        raise RuntimeError("OpenAI returned an invalid response or request.") from None

    if not isinstance(data, dict):
        raise RuntimeError("OpenAI returned an invalid response.")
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


def read_output_json(output: list[dict]) -> object:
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
        return json.loads("".join(parts))
    except (ValueError, RecursionError):
        raise ValueError("Invalid OpenAI structured JSON.") from None
