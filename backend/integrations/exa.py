"""
Handles communication with the Exa API for technical
document searches.
"""

import json
import os
from contextlib import closing
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from time import monotonic

import requests

from backend.integrations.processing_interruption import check_cancelled
from backend.integrations.usage import billable, check_send_deadline

from backend.settings import EXA_LITE_COST, EXA_MAX_RESPONSE_BYTES, EXA_NUM_RESULTS, WEB_REQUEST_TIMEOUT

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

        data = billable(lambda deadline: _send_search(request, deadline), EXA_LITE_COST, _search_cost, ("exa", query))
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


def _send_search(request, send_before):
    with closing(requests.adapters.HTTPAdapter(max_retries=0)) as adapter:
        check_cancelled()
        check_send_deadline(send_before)
        deadline = monotonic() + WEB_REQUEST_TIMEOUT
        with adapter.send(
            request, stream=True, timeout=WEB_REQUEST_TIMEOUT, verify=True, proxies={}
        ) as response:
            check_cancelled()
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"Exa API returned HTTP {response.status_code}.")
            return _read_response(response, deadline)


def _search_cost(data):
    prices = data.get("costDollars") if isinstance(data, dict) else None
    total = prices.get("total") if isinstance(prices, dict) else None
    if type(total) not in (int, Decimal):
        return None
    try:
        total = Decimal(total)
        if total.is_finite() and total >= 0:
            return int((total * 1_000_000).to_integral_value(rounding=ROUND_CEILING))
    except (InvalidOperation, OverflowError):
        pass
    return None


def _read_response(response: requests.Response, deadline: float) -> object:
    """Read and parse the response while checking size and time limits."""
    if monotonic() >= deadline:
        raise RuntimeError("Exa response timed out.")
    body = bytearray()
    for chunk in response.iter_content(chunk_size=16_384):
        check_cancelled()
        if monotonic() >= deadline:
            raise RuntimeError("Exa response timed out.")
        if len(body) + len(chunk) > EXA_MAX_RESPONSE_BYTES:
            raise RuntimeError("Exa response is too large.")
        body.extend(chunk)
    check_cancelled()
    if monotonic() >= deadline:
        raise RuntimeError("Exa response timed out.")
    return json.loads(body, parse_float=Decimal)
