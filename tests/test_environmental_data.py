"""Tests location identification and environmental data processing."""

import json
from datetime import date, datetime, timedelta
from itertools import permutations
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from backend.environmental_data.climate import historical_window, load_environment
from backend.environmental_data.location import search_locations, select_location
from backend.integrations import open_meteo
from backend.settings import OPEN_METEO_GEOCODING_NUM_RESULTS


DAY = date(2026, 3, 10)
PLACE = {"id": 3128026, "name": "Bilbao", "admin1": "Basque Country", "country": "Spain",
         "country_code": "ES", "latitude": 43.26, "longitude": -2.93, "elevation": 19}


def reply(payload, status=200):
    """Provide an HTTP response without opening a connection."""
    response = Mock(status_code=status)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.iter_content.return_value = [json.dumps(payload).encode()]
    return response


@pytest.fixture
def send(monkeypatch):
    transport = Mock()
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", transport)
    return transport


@pytest.fixture
def location(send):
    send.return_value = reply({"results": [PLACE]})
    return select_location(search_locations("Bilbao", "ES"), PLACE["id"])


def archive(hours, temperatures, humidities, **changes):
    return {
        "timezone": "GMT", "utc_offset_seconds": 0, "elevation": 999,
        "hourly_units": {"temperature_2m": "°C", "relative_humidity_2m": "%"},
        "hourly": {"time": hours, "temperature_2m": temperatures, "relative_humidity_2m": humidities},
    } | changes


def test_search_returns_homonyms_and_validates_selected_id(send):
    send.return_value = reply({"results": [
        PLACE, PLACE, PLACE | {"id": 5, "admin1": "Other region", "elevation": "bad"},
        PLACE | {"id": 6, "country_code": "FR"}, PLACE | {"id": 7, "latitude": True},
    ]})
    candidates = search_locations(" Bilbao ", "es")
    assert [candidate.id for candidate in candidates] == [PLACE["id"], 5]
    assert candidates[0].admin1 == "Basque Country"
    assert select_location(candidates, 5).elevation is None
    with pytest.raises(ValueError):
        select_location(candidates, 6)
    url = urlsplit(send.call_args.args[0].url)
    assert f"{url.scheme}://{url.netloc}{url.path}" == open_meteo.GEOCODING_URL
    assert parse_qs(url.query) == {
        "name": ["Bilbao"], "countryCode": ["ES"], "count": [str(OPEN_METEO_GEOCODING_NUM_RESULTS)],
        "language": ["en"], "format": ["json"],
    }


@pytest.mark.parametrize(("query", "country"), [("Bi", "ES"), ("Bilbao", "Spain"), ("Bilbao", "ß"), ("Bilbao", " zz ")])
def test_invalid_search_does_not_send_request(send, query, country):
    with pytest.raises(ValueError):
        search_locations(query, country)
    send.assert_not_called()


@pytest.mark.parametrize(("duplicates", "expected"), [
    (({}, {"elevation": None, "admin1": None}, {}), PLACE),
    (({}, {"elevation": 20}, {"elevation": None}), PLACE | {"elevation": None}),
    (({}, {"latitude": 43.27}, {}), None),
    (({}, {"longitude": -2.94}, {}), None),
])
def test_duplicate_candidates_are_reconciled_independently_of_row_order(send, duplicates, expected):
    other_place = PLACE | {"id": 5, "admin1": "Other region"}
    for rows in permutations(duplicates):
        send.return_value = reply({"results": [*(PLACE | row for row in rows), other_place]})
        candidates = search_locations("Bilbao", "ES")
        expected_rows = [other_place] if expected is None else [expected, other_place]
        assert [candidate.model_dump(exclude_none=True) | {"elevation": candidate.elevation}
                for candidate in candidates] == expected_rows


def test_no_results_and_unconfirmed_locality_do_not_request_weather(send):
    send.return_value = reply({})
    assert search_locations("Bilbao", "ES") == ()
    assert load_environment(None, DAY) is None
    assert send.call_count == 1


@pytest.mark.parametrize(("day", "start", "end"), [
    (date(2026, 12, 12), date(2021, 12, 1), date(2026, 11, 30)),
    (date(2026, 1, 1), date(2021, 1, 1), date(2025, 12, 31)),
    (date(2024, 3, 1), date(2019, 3, 1), date(2024, 2, 29)),
])
def test_fixed_window(day, start, end):
    assert historical_window(day) == (start, end)


def test_partial_history_discards_conflicting_duplicate_hours_independently(send, location):
    send.return_value = reply(archive([
        "2021-03-01T00:00", "2021-03-01T00:00", "2021-03-01T00:00",
        "2024-02-29T03:00", "2024-02-29T04:00", "2026-02-28T23:00",
        "2021-02-28T23:00", "2026-03-01T00:00", "2024-02-29", "2024-02-29T04:30",
    ], [90, 91, 90, -2, 27, True, 99, 99, 99, 99],
       [30, 30, 30, -1, 101, 80, 99, 99, 99, 99]))

    data = load_environment(location, DAY)
    assert data.locality_id == location.locality_id
    assert data.altitude_m == 19
    assert data.outdoor_temperature_c == (-2, 27)
    assert data.outdoor_humidity_pct == (30, 80)
    assert data.period == ("2021-03-01", "2026-02-28")
    assert data.provenance["temperature_2m_available_start"] == "2024-02-29"
    assert data.provenance["temperature_2m_valid_hours"] == data.provenance["relative_humidity_2m_valid_hours"] == "2"
    assert len(data.limitations) == 2
    assert all("incomplete" in limitation for limitation in data.limitations)
    request = urlsplit(send.call_args.args[0].url)
    assert f"{request.scheme}://{request.netloc}{request.path}" == open_meteo.ARCHIVE_URL
    assert parse_qs(request.query) == {
        "latitude": ["43.26"], "longitude": ["-2.93"], "start_date": ["2021-03-01"],
        "end_date": ["2026-02-28"], "hourly": ["temperature_2m,relative_humidity_2m"],
        "models": ["era5_land"], "timezone": ["GMT"], "temperature_unit": ["celsius"], "timeformat": ["iso8601"],
    }


def test_complete_hourly_history_has_no_coverage_warning(send, location):
    start, end = historical_window(DAY)
    expected = 43_824
    first_hour = datetime.combine(start, datetime.min.time())
    hours = [(first_hour + timedelta(hours=index)).isoformat(timespec="minutes") for index in range(expected)]
    send.return_value = reply(archive(hours, [24] * expected, [80] * expected))
    data = load_environment(location, DAY)
    assert data.period == (start.isoformat(), end.isoformat())
    assert not data.limitations
    assert data.provenance["expected_hours"] == str(expected)


@pytest.mark.parametrize("temperature_problem", ["unit", "length", "values"])
def test_bad_variable_and_missing_altitude_do_not_hide_valid_humidity(send, location, temperature_problem):
    data = archive(["2024-02-29T01:00", "2024-02-29T02:00"], [10, 20], [0, 100])
    if temperature_problem == "unit":
        data["hourly_units"]["temperature_2m"] = "°F"
    elif temperature_problem == "length":
        data["hourly"]["temperature_2m"] = [20]
    else:
        data["hourly"]["temperature_2m"] = [float("inf"), 10 ** 400]
    send.return_value = reply(data)
    result = load_environment(location.model_copy(update={"elevation": None}), DAY)
    assert result.altitude_m is result.outdoor_temperature_c is None
    assert result.outdoor_humidity_pct == (0, 100)
    assert result.provenance["temperature_2m_valid_hours"] == "0"
    assert len(result.limitations) == 3


@pytest.mark.parametrize("failure", ["timeout", "http", "size", "json", "api", "timezone", "structure"])
def test_unusable_archive_preserves_altitude(send, location, monkeypatch, failure):
    data = archive([], [], [])
    if failure == "timeout":
        send.side_effect = requests.Timeout
    elif failure == "http":
        send.return_value = reply(data, status=429)
    elif failure == "size":
        monkeypatch.setattr(open_meteo, "OPEN_METEO_ARCHIVE_MAX_RESPONSE_BYTES", 1)
        send.return_value = reply(data)
    elif failure == "json":
        send.return_value = reply(data)
        send.return_value.iter_content.return_value = [b"invalid"]
    else:
        changes = {"api": {"error": True}, "timezone": {"timezone": "Europe/Madrid"}, "structure": {"hourly": []}}
        send.return_value = reply(data | changes[failure])
    result = load_environment(location, DAY)
    assert result.altitude_m == 19
    assert result.period is result.outdoor_temperature_c is result.outdoor_humidity_pct is None
    assert result.provenance["archive_error"]
    assert len(result.limitations) == 2


@pytest.mark.parametrize("failure", ["redirect", "size", "shape"])
def test_failed_geocoding_is_distinct_from_no_matches(send, monkeypatch, failure):
    if failure == "size":
        monkeypatch.setattr(open_meteo, "OPEN_METEO_GEOCODING_MAX_RESPONSE_BYTES", 1)
    send.return_value = reply({"results": {}}, status=302 if failure == "redirect" else 200)
    with pytest.raises(open_meteo.OpenMeteoError):
        search_locations("Bilbao", "ES")
    assert send.call_count == 1
    if failure == "redirect":
        send.return_value.iter_content.assert_not_called()
