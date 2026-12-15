"""Tests location identification and environmental data processing."""

import json
from datetime import date, datetime, timedelta
from itertools import permutations
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from backend.environmental_data import climate
from backend.environmental_data.climate import historical_window, load_environment
from backend.environmental_data.location import Location, search_locations, select_location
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
def location():
    return Location.model_validate(PLACE)


def archive(hours, temperatures, humidities, **changes):
    return {
        "timezone": "GMT", "utc_offset_seconds": 0, "elevation": 999,
        "hourly_units": {"temperature_2m": "°C", "relative_humidity_2m": "%"},
        "hourly": {"time": hours, "temperature_2m": temperatures, "relative_humidity_2m": humidities},
    } | changes


def test_search_returns_valid_homonyms_in_provider_order(send):
    send.return_value = reply({"results": [
        PLACE, PLACE | {"id": 5, "admin1": "Other region", "elevation": "bad"},
        PLACE | {"id": 6, "country_code": "FR"}, PLACE | {"id": 7, "latitude": True},
    ]})
    candidates = search_locations(" Bilbao ", "es")
    assert [candidate.id for candidate in candidates] == [PLACE["id"], 5]
    assert candidates[0].admin1 == "Basque Country"
    assert candidates[1].elevation is None


def test_search_sends_normalized_locality_and_country_to_geocoding(send):
    send.return_value = reply({})
    search_locations(" Bilbao ", "es")
    url = urlsplit(send.call_args.args[0].url)
    assert f"{url.scheme}://{url.netloc}{url.path}" == open_meteo.GEOCODING_URL
    assert parse_qs(url.query) == {
        "name": ["Bilbao"], "countryCode": ["ES"], "count": [str(OPEN_METEO_GEOCODING_NUM_RESULTS)],
        "language": ["en"], "format": ["json"],
    }


def test_select_location_returns_the_requested_candidate(location):
    other_place = location.model_copy(update={"id": 1})
    assert select_location((location, other_place), 1) is other_place


@pytest.mark.parametrize("selected_id", [6, True])
def test_select_location_rejects_ids_not_in_candidates(location, selected_id):
    candidate = location.model_copy(update={"id": 1})
    with pytest.raises(ValueError, match="not in the current search results"):
        select_location((candidate,), selected_id)


@pytest.mark.parametrize(("query", "country"), [
    ("Bi", "ES"), ("x" * 201, "ES"), ("Bilbao", "Spain"), ("Bilbao", "ß"), ("Bilbao", " zz "),
])
def test_search_rejects_invalid_input_without_sending_request(send, query, country):
    with pytest.raises(ValueError):
        search_locations(query, country)
    send.assert_not_called()


@pytest.mark.parametrize(("duplicates", "expected"), [
    (({}, {"elevation": None, "admin1": None}, {"admin2": None}), PLACE),
    (({}, {"elevation": 20}, {"elevation": None}), PLACE | {"elevation": None}),
    (({}, {"latitude": 43.27}), None),
    (({}, {"longitude": -2.94}), None),
    (({}, {"admin1": "Another region"}), PLACE | {"admin1": "Another region"}),
])
def test_search_reconciles_duplicate_ids_regardless_of_row_order(send, duplicates, expected):
    other_place = PLACE | {"id": 5, "admin1": "Other region"}
    expected_rows = [other_place] if expected is None else [expected, other_place]
    for rows in permutations(duplicates):
        send.return_value = reply({"results": [*(PLACE | row for row in rows), other_place]})
        candidates = search_locations("Bilbao", "ES")
        assert [candidate.model_dump(exclude_none=True) | {"elevation": candidate.elevation}
                for candidate in candidates] == expected_rows


def test_search_returns_no_candidates_when_results_are_missing(send):
    send.return_value = reply({})
    assert search_locations("Bilbao", "ES") == ()


def test_load_environment_without_location_returns_none_without_request(send):
    assert load_environment(None, DAY) is None
    send.assert_not_called()


@pytest.mark.parametrize(("day", "start", "end"), [
    (date(2026, 12, 12), date(2021, 12, 1), date(2026, 11, 30)),
    (date(2026, 1, 1), date(2021, 1, 1), date(2025, 12, 31)),
    (date(2024, 3, 1), date(2019, 3, 1), date(2024, 2, 29)),
])
def test_historical_window_returns_the_previous_60_complete_months(day, start, end):
    assert historical_window(day) == (start, end)


def test_partial_history_excludes_conflicting_hours_per_variable(send, location):
    send.return_value = reply(archive([
        "2021-03-01T00:00", "2021-03-01T00:00", "2021-03-01T00:00",
        "2024-02-29T03:00", "2024-02-29T04:00", "2026-02-28T23:00",
    ], [90, 91, 90, -2, 27, True], [30, 30, 30, -1, 101, 80]))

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


@pytest.mark.parametrize("hour", ["2021-02-28T23:00", "2026-03-01T00:00", "2024-02-29", "2024-02-29T04:30"])
def test_history_ignores_invalid_and_out_of_window_hours(send, location, hour):
    send.return_value = reply(archive([hour, "2024-02-29T04:00"], [99, 20], [99, 55]))
    data = load_environment(location, DAY)
    assert data.outdoor_temperature_c == (20, 20)
    assert data.outdoor_humidity_pct == (55, 55)


def test_archive_request_uses_selected_coordinates_and_fixed_utc_window(send, location):
    send.return_value = reply(archive([], [], []))
    load_environment(location, DAY)
    request = urlsplit(send.call_args.args[0].url)
    assert f"{request.scheme}://{request.netloc}{request.path}" == open_meteo.ARCHIVE_URL
    assert parse_qs(request.query) == {
        "latitude": ["43.26"], "longitude": ["-2.93"], "start_date": ["2021-03-01"],
        "end_date": ["2026-02-28"], "hourly": ["temperature_2m,relative_humidity_2m"],
        "models": ["era5_land"], "timezone": ["GMT"], "temperature_unit": ["celsius"], "timeformat": ["iso8601"],
    }


def test_complete_hourly_history_has_no_coverage_warning(send, location):
    expected = 43_824
    first_hour = datetime(2021, 3, 1)
    hours = [(first_hour + timedelta(hours=index)).isoformat(timespec="minutes") for index in range(expected)]
    send.return_value = reply(archive(hours, [24] * expected, [80] * expected))
    data = load_environment(location, DAY)
    assert data.period == ("2021-03-01", "2026-02-28")
    assert not data.limitations
    assert data.provenance["expected_hours"] == str(expected)
    assert data.provenance["temperature_2m_valid_hours"] == str(expected)
    assert data.provenance["relative_humidity_2m_valid_hours"] == str(expected)


@pytest.mark.parametrize(("unit", "temperatures"), [
    pytest.param("°F", [10, 20], id="wrong-unit"),
    pytest.param("°C", [20], id="wrong-length"),
    pytest.param("°C", [float("inf"), None], id="infinite"),
    pytest.param("°C", [10 ** 400, None], id="overflow"),
])
def test_invalid_temperature_keeps_valid_humidity(send, location, unit, temperatures):
    data = archive(["2024-02-29T01:00", "2024-02-29T02:00"], temperatures, [0, 100])
    data["hourly_units"]["temperature_2m"] = unit
    send.return_value = reply(data)
    result = load_environment(location, DAY)
    assert result.outdoor_temperature_c is None
    assert result.outdoor_humidity_pct == (0, 100)
    assert result.provenance["temperature_2m_valid_hours"] == "0"
    assert len(result.limitations) == 2


def test_missing_altitude_does_not_prevent_climate_ranges(send, location):
    send.return_value = reply(archive(["2024-02-29T01:00"], [20], [55]))
    result = load_environment(location.model_copy(update={"elevation": None}), DAY)
    assert result.altitude_m is None
    assert result.outdoor_temperature_c == (20, 20)
    assert result.outdoor_humidity_pct == (55, 55)
    assert "Estimated altitude is unavailable for the selected locality." in result.limitations


def test_archive_error_preserves_altitude_and_marks_climate_unavailable(monkeypatch, location):
    fetch = Mock(side_effect=open_meteo.OpenMeteoError("Archive unavailable"))
    monkeypatch.setattr(climate, "fetch_archive", fetch)
    result = load_environment(location, DAY)
    assert result.altitude_m == 19
    assert result.period is result.outdoor_temperature_c is result.outdoor_humidity_pct is None
    assert result.provenance["archive_error"] == "Archive unavailable"
    assert len(result.limitations) == 2


@pytest.mark.parametrize(("changes", "message"), [
    pytest.param({"timezone": "Europe/Madrid"}, "does not confirm UTC", id="wrong-zone"),
    pytest.param({"utc_offset_seconds": 3600}, "does not confirm UTC", id="nonzero-offset"),
    pytest.param({"hourly": []}, "no usable hourly structure", id="invalid-hourly-structure"),
])
def test_invalid_archive_payload_preserves_altitude_and_rejects_ranges(send, location, changes, message):
    data = archive(["2024-02-29T01:00"], [20], [55])
    send.return_value = reply(data | changes)
    result = load_environment(location, DAY)
    assert result.altitude_m == 19
    assert result.period is result.outdoor_temperature_c is result.outdoor_humidity_pct is None
    assert message in result.provenance["archive_error"]
    assert len(result.limitations) == 2


def test_open_meteo_archive_raises_on_timeout_without_retry(send):
    send.side_effect = requests.Timeout
    with pytest.raises(open_meteo.OpenMeteoError, match="request failed"):
        open_meteo.fetch_archive(43.26, -2.93, DAY, DAY)
    send.assert_called_once()


@pytest.mark.parametrize(("status", "body", "message"), [
    pytest.param(429, b"{}", "HTTP 429", id="http-error"),
    pytest.param(200, b"invalid", "invalid JSON", id="invalid-json"),
    pytest.param(200, b'{"error": true}', "returned an error", id="api-error"),
])
def test_open_meteo_archive_raises_on_unusable_response(send, status, body, message):
    send.return_value = reply({}, status=status)
    send.return_value.iter_content.return_value = [body]
    with pytest.raises(open_meteo.OpenMeteoError, match=message):
        open_meteo.fetch_archive(43.26, -2.93, DAY, DAY)
    send.assert_called_once()


@pytest.mark.parametrize(("request_data", "limit", "payload"), [
    pytest.param(lambda: open_meteo.search_geocoding("Bilbao", "ES"),
                 "OPEN_METEO_GEOCODING_MAX_RESPONSE_BYTES", {"results": []}, id="geocoding"),
    pytest.param(lambda: open_meteo.fetch_archive(43.26, -2.93, DAY, DAY),
                 "OPEN_METEO_ARCHIVE_MAX_RESPONSE_BYTES", archive([], [], []), id="archive"),
])
def test_open_meteo_raises_when_response_exceeds_endpoint_limit(send, monkeypatch, request_data, limit, payload):
    monkeypatch.setattr(open_meteo, limit, 1)
    send.return_value = reply(payload)
    with pytest.raises(open_meteo.OpenMeteoError, match="response is too large"):
        request_data()
    send.assert_called_once()


def test_geocoding_rejects_redirect_without_reading_body(send):
    send.return_value = reply({"results": []}, status=302)
    with pytest.raises(open_meteo.OpenMeteoError, match="HTTP 302"):
        search_locations("Bilbao", "ES")
    send.assert_called_once()
    send.return_value.iter_content.assert_not_called()


def test_search_raises_when_geocoding_results_are_not_a_list(send):
    send.return_value = reply({"results": {}})
    with pytest.raises(open_meteo.OpenMeteoError, match="invalid geocoding results"):
        search_locations("Bilbao", "ES")
