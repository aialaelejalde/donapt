"""
Handles communication with the Open-Meteo APIs to obtain
geographical and historical climate data.
"""

import json
from contextlib import closing
from datetime import date
from time import monotonic

import requests

from backend.integrations.processing_interruption import check_cancelled

from backend.settings import (
    OPEN_METEO_ARCHIVE_MAX_RESPONSE_BYTES,
    OPEN_METEO_GEOCODING_MAX_RESPONSE_BYTES,
    OPEN_METEO_GEOCODING_NUM_RESULTS,
    WEB_REQUEST_TIMEOUT,
)

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"


class OpenMeteoError(RuntimeError):
    """Open-Meteo did not return usable data."""


def search_geocoding(query: str, country_code: str) -> dict:
    """Request English locality suggestions within the selected country."""
    return _get_json(GEOCODING_URL, {
        "name": query, "countryCode": country_code, "count": OPEN_METEO_GEOCODING_NUM_RESULTS,
        "language": "en", "format": "json",
    }, OPEN_METEO_GEOCODING_MAX_RESPONSE_BYTES)


def fetch_archive(latitude: float, longitude: float, start: date, end: date) -> dict:
    """Request hourly outdoor temperature and relative humidity in UTC."""
    return _get_json(ARCHIVE_URL, {
        "latitude": latitude, "longitude": longitude,
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "hourly": "temperature_2m,relative_humidity_2m",
        "models": "era5_land", "timezone": "GMT",
        "temperature_unit": "celsius", "timeformat": "iso8601",
    }, OPEN_METEO_ARCHIVE_MAX_RESPONSE_BYTES)


def _get_json(url: str, params: dict, max_bytes: int) -> dict:
    """Read one bounded response without following redirects or retrying."""
    request = requests.Request("GET", url, params=params, headers={"Accept": "application/json"}).prepare()
    deadline = monotonic() + WEB_REQUEST_TIMEOUT
    try:
        with closing(requests.adapters.HTTPAdapter(max_retries=0)) as adapter:
            check_cancelled()
            with adapter.send(request, stream=True, timeout=WEB_REQUEST_TIMEOUT, verify=True, proxies={}) as response:
                check_cancelled()
                if monotonic() >= deadline:
                    raise OpenMeteoError("Open-Meteo response timed out.")
                if not 200 <= response.status_code < 300:
                    raise OpenMeteoError(f"Open-Meteo returned HTTP {response.status_code}.")
                body = bytearray()
                for chunk in response.iter_content(chunk_size=16_384):
                    check_cancelled()
                    if monotonic() >= deadline:
                        raise OpenMeteoError("Open-Meteo response timed out.")
                    if len(body) + len(chunk) > max_bytes:
                        raise OpenMeteoError("Open-Meteo response is too large.")
                    body.extend(chunk)
                check_cancelled()
                if monotonic() >= deadline:
                    raise OpenMeteoError("Open-Meteo response timed out.")
        data = json.loads(body)
    except (requests.RequestException, OSError):
        raise OpenMeteoError("Open-Meteo request failed.") from None
    except (ValueError, RecursionError):
        raise OpenMeteoError("Open-Meteo returned invalid JSON.") from None
    if not isinstance(data, dict) or data.get("error") is True:
        raise OpenMeteoError("Open-Meteo returned an error or invalid response.")
    return data
