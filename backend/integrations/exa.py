"""
Handles communication with the Exa API for technical
document searches.
"""

import json
import os
from contextlib import closing
from time import monotonic

import requests

from backend.integrations.processing_interruption import check_cancelled

from backend.settings import EXA_MAX_RESPONSE_BYTES, EXA_NUM_RESULTS, WEB_REQUEST_TIMEOUT

EXA_URL = "https://api.exa.ai/search"


def search_exa(query: str) -> list[dict]:
    """Return one Lite search's results in provider order, or raise on failure."""
    api_key = os.environ.get("EXA_API_KEY", "").strip()
    if not api_key:
        raise ValueError("EXA_API_KEY is not configured.")

    try:
        request = requests.Request(
            "POST",
            EXA_URL,
            headers={"x-api-key": api_key, "Accept": "application/json"},
            json={"query": query, "type": "lite", "numResults": EXA_NUM_RESULTS},
        ).prepare()

        # Send directly through the adapter so redirects are not followed.
        with closing(requests.adapters.HTTPAdapter(max_retries=0)) as adapter:
            check_cancelled()
            with adapter.send(
                request, stream=True, timeout=WEB_REQUEST_TIMEOUT, verify=True, proxies={}
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise RuntimeError(f"Exa API returned HTTP {response.status_code}.")
                data = _read_response(response)
    except (ValueError, RecursionError):
        raise RuntimeError("Exa returned an invalid response or request.") from None
    except (requests.RequestException, OSError):
        raise RuntimeError("Exa request failed.") from None

    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise RuntimeError("Exa returned invalid search results.")
    results = results[:EXA_NUM_RESULTS]
    if any(
        not isinstance(result, dict)
        or not isinstance(result.get("url"), str)
        or not result["url"].strip()
        for result in results
    ):
        raise RuntimeError("Exa returned invalid search results.")
    return results


def _read_response(response: requests.Response) -> object:
    """Read and parse the Exa response within the configured size and time limits."""
    deadline = monotonic() + WEB_REQUEST_TIMEOUT
    body = bytearray()
    for chunk in response.iter_content(chunk_size=16_384):
        if monotonic() >= deadline:
            raise RuntimeError("Exa response timed out.")
        if len(body) + len(chunk) > EXA_MAX_RESPONSE_BYTES:
            raise RuntimeError("Exa response is too large.")
        body.extend(chunk)
    if monotonic() >= deadline:
        raise RuntimeError("Exa response timed out.")
    return json.loads(body)
