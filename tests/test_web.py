"""Tests web routes and form data processing."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier, Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.environmental_data.location import Location
from backend.integrations.firestore import StoreUnavailable
from backend.integrations.open_meteo import OpenMeteoError
from backend.integrations.usage import AssessmentLimit
from backend.reporting.report import AssessmentReport, ReportCategory, ReportFinding, ReportSource
from backend.web import routes
from backend.workflow import lifecycle

ORIGIN = "https://donapt.example"
API = "/api/v1"
COOKIES = "__Host-donapt"
REPORT = AssessmentReport(
    "Acme", "X100", "Device", "New", None, "Bilbao, Spain", date(2026, 12, 16),
    "Further assessment required", "Additional checks are needed.",
    (ReportCategory("Power supply", (ReportFinding("Power", "Not confirmed", "230 V", "Check supply."),)),),
    ("Check the equipment label.",), (ReportSource("Manual", "https://example.org/manual.pdf"),),
)


@pytest.fixture
def web(tmp_path, monkeypatch, usage_store):
    state = SimpleNamespace(now=0, workflows=[], entered=Event(), release=Event(), mode="completed")

    class Workflow:
        def __init__(self, initial, *, workspace, on_stage):
            self.initial = initial
            self.workspace = workspace
            self.report = None
            self.outcome = None
            self.answers = []
            state.workflows.append(self)

        def advance(self):
            state.entered.set()
            if state.mode == "blocking":
                assert state.release.wait(10)
            if state.mode == "clarification" and not self.answers:
                return (SimpleNamespace(name="X100-A"),)
            if state.mode == "failed":
                raise RuntimeError("private upstream error")
            if state.mode == "paused":
                raise AssessmentLimit()
            if state.mode == "unable":
                self.outcome = "Unable to assess"
            else:
                self.report = REPORT
                self.outcome = REPORT.outcome
            return ()

        def retry(self, stage):
            return self.advance()

        def apply_clarification(self, choice, model):
            if model == "X100":
                raise ValueError("Please enter a more specific model or version")
            self.answers.append((choice, model))

    monkeypatch.setattr(lifecycle, "AssessmentWorkflow", Workflow)
    monkeypatch.setenv("DONAPT_COOKIE_KEY", "01" * 32)
    app = create_app(origin=ORIGIN, temporary_root=tmp_path, clock=lambda: state.now,
                     usage_factory=lambda: usage_store)
    with TestClient(app, base_url=ORIGIN) as client:
        state.sessions = app.state.sessions
        try:
            yield client, state
        finally:
            state.release.set()


@pytest.fixture
def submission():
    return {
        "utc_offset_minutes": 60,
        "location_ref": None,
        "form": {
            "manufacturer": "Acme", "model": "X100", "equipment_condition": "new",
            "country": "ES", "locality": "Bilbao", "electricity_supply": "none",
            "indoor_temperature_control": "unknown", "indoor_humidity_control": "no",
            "clean_water": "yes", "cleaning_disinfection": "yes", "sterilization": "no",
            "technical_maintenance": "yes", "trained_staff": "unknown",
            "equipment_notes": "", "facility_notes": "",
        },
    }


def _open(client):
    client.get("/", headers={"X-Donapt-Bootstrap": "1"})
    headers = {"Origin": ORIGIN, "X-Tab-Id": uuid4().hex}
    response = client.post(f"{API}/session", headers=headers)
    assert response.status_code == 201
    data = response.json()
    return headers | {"X-CSRF-Token": data["csrf_token"]}, data["interaction_id"]


def _start(client, headers, submission):
    response = client.post(f"{API}/evaluations", headers=headers | {"Idempotency-Key": "start"}, json=submission)
    assert response.status_code == 202
    assert response.json()["poll_after_ms"] == 2000
    return response.headers["Location"], response.json()["attempt_id"]


def _wait(client, path, headers, predicate):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        data = response.json()
        if predicate(data):
            return data
        sleep(0.01)
    pytest.fail("The evaluation did not reach the expected state.")


def test_session_checks_tab_origin_and_csrf_and_limits_abandonment_to_matching_interaction(web):
    client, state = web
    headers, interaction = _open(client)
    repeated = client.post(f"{API}/session", headers=headers)
    assert repeated.status_code == 200
    assert "set-cookie" not in repeated.headers
    assert repeated.json()["interaction_id"] == interaction
    cookie = client.cookies.get(COOKIES)
    other_tab = headers | {"X-Tab-Id": uuid4().hex}
    assert client.post(f"{API}/session", headers=other_tab).json()["error"]["code"] == "session_in_use"
    assert client.post(f"{API}/session/heartbeat", headers=other_tab).status_code == 404
    rejected = client.post(f"{API}/session/heartbeat", headers=headers | {"Origin": "https://other.example"})
    assert rejected.status_code == 403
    assert rejected.headers["Cache-Control"] == "no-store"
    assert rejected.json()["error"]["request_id"] == rejected.headers["X-Request-Id"]
    assert client.post(f"{API}/session/heartbeat", headers=headers | {"X-CSRF-Token": "wrong"}).status_code == 403
    path = f"{API}/session/abandon"
    assert client.post(path, headers=other_tab, json={"interaction_id": interaction}).status_code == 404
    assert client.post(path, headers=headers, json={"interaction_id": interaction}).status_code == 204
    assert state.sessions.find(cookie) is None
    new_headers, _ = _open(client)
    assert client.cookies.get(COOKIES) == cookie
    assert client.post(path, headers=headers, json={"interaction_id": interaction}).status_code == 204
    assert client.post(f"{API}/session/heartbeat", headers=new_headers).status_code == 204


def test_welcome_sets_secure_host_only_cookie_without_opening_session(web):
    client, state = web
    page = client.get("/")
    assert page.status_code == 200 and "set-cookie" not in page.headers
    assert "Medical equipment donation assessment" in page.text
    assert 'id="view-equipment"' in page.text and 'id="view-error"' in page.text
    assert client.get("/static/js/navigation.js").status_code == 200
    assert client.get("/assets/donapt-logo-dark.png").status_code == 200
    favicon_path = "/assets/donapt-favicon.png"
    assert f'rel="icon" type="image/png" href="{favicon_path}"' in page.text
    assert client.get(favicon_path).content.startswith(b"\x89PNG\r\n\x1a\n")
    response = client.get("/", headers={"X-Donapt-Bootstrap": "1"})
    assert response.status_code == 204
    cookie = response.headers["Set-Cookie"]
    assert cookie.startswith(COOKIES + "=")
    assert {"secure", "httponly", "samesite=lax", "path=/", "max-age=2592000"} <= {
        part.strip().lower() for part in cookie.split(";")[1:]
    }
    assert response.headers["Cache-Control"] == "no-store"
    assert state.sessions.find(client.cookies.get(COOKIES)) is None
    renewed = client.get("/", headers={"X-Donapt-Bootstrap": "1"})
    assert renewed.headers["set-cookie"] == cookie


def test_availability_and_review_reject_third_assessment_after_abandoning_sessions(web, submission, usage_store):
    client, _ = web
    assert client.get(f"{API}/availability").status_code == 403
    for key in ("first", "second"):
        headers, interaction = _open(client)
        assert client.get(f"{API}/availability").status_code == 204
        reply = client.post(f"{API}/evaluations", headers=headers | {"Idempotency-Key": key}, json=submission)
        assert reply.status_code == 202
        assert client.post(f"{API}/session/abandon", headers=headers, json={"interaction_id": interaction}).status_code == 204
    headers, _ = _open(client)
    assert client.get(f"{API}/availability").json()["error"]["code"] == "assessment_limit"
    denied = client.post(f"{API}/evaluations", headers=headers | {"Idempotency-Key": "third"}, json=submission)
    assert denied.status_code == 429 and denied.json()["error"]["code"] == "assessment_limit"
    assert sum(value["count"] for key, value in usage_store.records.items() if key.startswith("usage_days/")) == 2


def test_firestore_failure_blocks_availability_and_same_request_can_recover(web, submission, usage_store, monkeypatch):
    client, _ = web
    headers, _ = _open(client)
    headers |= {"Idempotency-Key": "start"}
    original = usage_store.transact

    def offline(_operation):
        raise StoreUnavailable()

    with monkeypatch.context() as patch:
        patch.setattr(usage_store, "transact", offline)
        assert client.get(f"{API}/availability").json()["error"]["code"] == "assessment_unavailable"
        denied = client.post(f"{API}/evaluations", headers=headers, json=submission)
        assert denied.status_code == 503 and denied.json()["error"]["code"] == "assessment_unavailable"

    def commit_without_answer(operation):
        original(operation)
        raise StoreUnavailable()

    with monkeypatch.context() as patch:
        patch.setattr(usage_store, "transact", commit_without_answer)
        assert client.post(f"{API}/evaluations", headers=headers, json=submission).status_code == 503
    assert client.post(f"{API}/evaluations", headers=headers, json=submission).status_code == 202
    assert sum(value["count"] for key, value in usage_store.records.items() if key.startswith("usage_days/")) == 1


def test_budget_pause_preserves_workflow_and_resubmission_does_not_consume_turn(web, submission, usage_store):
    client, state = web
    state.mode = "paused"
    headers, _ = _open(client)
    path, attempt = _start(client, headers, submission)
    result = _wait(client, path, headers, lambda data: data["state"] == "paused")
    assert result["usage_error"] == "assessment_limit"
    state.mode = "completed"
    reply = client.post(path + "/resubmit", headers=headers | {"Idempotency-Key": "resume"},
                        json=submission | {"attempt_id": attempt})
    assert reply.headers["Location"] == path and reply.json()["attempt_id"] != attempt
    _wait(client, path, headers, lambda data: data["state"] == "completed")
    assert len(state.workflows) == 1
    assert sum(value["count"] for key, value in usage_store.records.items() if key.startswith("usage_days/")) == 1


def test_clarification_answer_survives_budget_pause_without_another_turn(web, submission, usage_store):
    client, state = web
    state.mode = "clarification"
    headers, _ = _open(client)
    path, attempt = _start(client, headers, submission)
    waiting = _wait(client, path, headers, lambda data: data["state"] == "awaiting_clarification")
    state.mode = "paused"
    answer_url = f"{path}/clarifications/{waiting['clarification']['id']}/answer"
    answer = {"attempt_id": attempt, "choice": "detected", "model": "X100-A"}
    assert client.post(answer_url, headers=headers, json=answer).status_code == 202
    _wait(client, path, headers, lambda data: data["state"] == "paused")
    state.mode = "completed"
    reply = client.post(path + "/resubmit", headers=headers | {"Idempotency-Key": "continue"},
                        json=submission | {"attempt_id": attempt})
    assert reply.headers["Location"] == path
    _wait(client, path, headers, lambda data: data["state"] == "completed")
    assert len(state.workflows) == 1 and state.workflows[0].answers == [("detected", "X100-A")]
    assert sum(value["count"] for key, value in usage_store.records.items() if key.startswith("usage_days/")) == 1


def test_session_rejects_missing_or_tampered_browser_cookie(web):
    client, _ = web
    headers = {"Origin": ORIGIN, "X-Tab-Id": uuid4().hex}
    path = f"{API}/session"
    assert client.post(path, headers=headers).status_code == 403
    client.get("/", headers={"X-Donapt-Bootstrap": "1"})
    valid = client.cookies.get(COOKIES)
    tampered = valid[:-1] + ("0" if valid[-1] != "0" else "1")
    client.cookies.clear()
    rejected = client.post(path, headers=headers | {"Cookie": f"{COOKIES}={tampered}"})
    assert rejected.status_code == 403
    assert "set-cookie" not in rejected.headers


@pytest.mark.parametrize("same_tab", [True, False])
def test_session_admits_only_one_interaction_when_tabs_open_concurrently(web, same_tab):
    client, _ = web
    client.get("/", headers={"X-Donapt-Bootstrap": "1"})
    first_tab = uuid4().hex
    second_tab = first_tab if same_tab else uuid4().hex
    barrier = Barrier(2)

    def open_session(tab):
        barrier.wait(5)
        return client.post(f"{API}/session", headers={"Origin": ORIGIN, "X-Tab-Id": tab})

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(open_session, first_tab)
        second = pool.submit(open_session, second_tab)
        responses = sorted((first.result(5), second.result(5)), key=lambda response: response.status_code)
    assert [response.status_code for response in responses] == ([200, 201] if same_tab else [201, 409])
    assert all("set-cookie" not in response.headers for response in responses)
    if same_tab:
        assert responses[0].json() == responses[1].json()
    else:
        assert responses[1].json()["error"]["code"] == "session_in_use"


@pytest.mark.parametrize(("changes", "field", "code"), [
    ({"manufacturer": "X" * 201}, "manufacturer", "too_long"),
    ({"equipment_notes": "X" * 5001}, "equipment_notes", "too_long"),
    ({"locality": " "}, "locality", "required"),
    ({"voltage": 230}, "voltage", "hidden_field"),
    ({"latitude": 42}, "latitude", "unknown_field"),
    ({"electricity_supply": "reliable", "main_source": "grid", "backup_power": "yes", "frequency": 0},
     "frequency", "invalid_number"),
    ({"electricity_supply": "reliable", "main_source": "grid", "backup_power": "yes", "voltage": True},
     "voltage", "invalid_number"),
])
def test_evaluation_start_rejects_invalid_form_without_processing(web, submission, changes, field, code):
    client, state = web
    headers, _ = _open(client)
    submission["form"].update(changes)
    response = client.post(f"{API}/evaluations", headers=headers | {"Idempotency-Key": "start"}, json=submission)
    assert response.status_code == 422
    assert response.json()["error"]["field_errors"][field] == code
    assert not state.workflows


def test_api_rejects_invalid_json_requests_and_parameters(web):
    client, _ = web
    headers, _ = _open(client)
    path = f"{API}/evaluations"
    assert client.post(path, headers=headers, content="{}").status_code == 415
    headers["Content-Type"] = "application/json"
    assert client.post(path, headers=headers, content=b" " * 65537).status_code == 413
    assert client.post(path, headers=headers, content=b'{"form": {}, "form": {}}').status_code == 400
    assert client.post(path, headers=headers, content=b'{"form": {"voltage": NaN}}').status_code == 400
    assert client.post(path, headers=headers, content=b'{"form": {"\\ud800": 1}}').status_code == 400
    invalid_path = client.get(path + "/invalid-id", headers=headers)
    assert invalid_path.status_code == 422 and invalid_path.json()["error"]["code"] == "invalid_input"
    missing_query = client.get(f"{API}/locations", headers=headers)
    assert missing_query.status_code == 422
    assert missing_query.json()["error"]["field_errors"] == {"query.country": "required", "query.q": "required"}


def test_location_confirmation_validates_candidates_and_preserves_confirmed_location(web, submission, monkeypatch):
    client, state = web
    headers, _ = _open(client)
    country_data = client.get(f"{API}/countries").json()["countries"]
    assert [row["name"] for row in country_data] == sorted((row["name"] for row in country_data), key=str.casefold)
    location = Location(id=10, name="Bilbao", country_code="ES", country="Spain", latitude=43.26, longitude=-2.93)
    monkeypatch.setattr("backend.environmental_data.location.search_geocoding",
                        lambda q, country: {"results": [location.model_dump()]})
    result = client.get(f"{API}/locations", headers=headers, params={"country": "es", "q": "bil"}).json()
    candidate, = result["candidates"]
    assert "latitude" not in candidate and "longitude" not in candidate
    path = f"{API}/locations/confirm"
    assert client.post(path, headers=headers, json={"search_id": result["search_id"], "candidate_id": 11}).status_code == 422
    confirmed = client.post(path, headers=headers, json={"search_id": result["search_id"], "candidate_id": 10}).json()
    submission["location_ref"] = confirmed["location_ref"]
    start = f"{API}/evaluations"
    wrong = submission | {"form": submission["form"] | {"locality": "Madrid"}}
    assert client.post(start, headers=headers | {"Idempotency-Key": "wrong"}, json=wrong).status_code == 409
    state.now += 301
    _start(client, headers, submission)
    assert state.workflows[0].initial.location == location


def test_location_search_retains_only_five_latest_results_without_invalidating_confirmed_location(
    web, submission, monkeypatch,
):
    client, state = web
    headers, _ = _open(client)
    location = Location(id=10, name="Bilbao", country_code="ES", country="Spain", latitude=43.26, longitude=-2.93)
    monkeypatch.setattr(routes, "search_locations", lambda q, country: (location,))
    search_path = f"{API}/locations"
    confirm_path = f"{search_path}/confirm"
    first = client.get(search_path, headers=headers, params={"country": "ES", "q": "Bilbao"})
    first_selection = {"search_id": first.json()["search_id"], "candidate_id": location.id}
    confirmed = client.post(confirm_path, headers=headers, json=first_selection)
    assert confirmed.status_code == 200
    submission["location_ref"] = confirmed.json()["location_ref"]

    selections = [first_selection]
    for index in range(6):
        response = client.get(search_path, headers=headers, params={"country": "ES", "q": f"Bilbao {index}"})
        assert response.status_code == 200
        selections.append({"search_id": response.json()["search_id"], "candidate_id": location.id})

    for selection in selections[:2]:
        rejected = client.post(confirm_path, headers=headers, json=selection)
        assert rejected.status_code == 409
        assert rejected.json()["error"]["code"] == "location_search_unavailable"
    for selection in selections[2:]:
        assert client.post(confirm_path, headers=headers, json=selection).status_code == 200

    _start(client, headers, submission)
    assert state.workflows[0].initial.location == location


def test_location_confirmation_accepts_stored_candidate_after_five_minutes(web, monkeypatch):
    client, state = web
    headers, _ = _open(client)
    location = Location(id=10, name="Bilbao", country_code="ES", country="Spain", latitude=43.26, longitude=-2.93)
    monkeypatch.setattr(routes, "search_locations", lambda q, country: (location,))
    response = client.get(f"{API}/locations", headers=headers, params={"country": "ES", "q": "Bilbao"})
    state.now += 301
    confirmed = client.post(f"{API}/locations/confirm", headers=headers,
                            json={"search_id": response.json()["search_id"], "candidate_id": location.id})
    assert confirmed.status_code == 200
    assert confirmed.json()["display"]["name"] == "Bilbao"


def test_evaluation_start_accepts_text_only_location_when_geocoding_is_unavailable(web, submission, monkeypatch):
    client, state = web
    headers, _ = _open(client)

    def unavailable(*args):
        raise OpenMeteoError("provider detail")

    monkeypatch.setattr(routes, "search_locations", unavailable)
    response = client.get(f"{API}/locations", headers=headers, params={"country": "ES", "q": "Bilbao"})
    assert response.status_code == 503
    assert "provider detail" not in response.text
    _start(client, headers, submission)
    assert state.workflows[0].initial.location is None


def test_evaluation_deduplicates_concurrent_starts_and_blocks_resubmit_until_cancellation_finishes(web, submission):
    client, state = web
    state.mode = "blocking"
    headers, _ = _open(client)
    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(_start, client, headers, submission) for _ in range(2)]
        first, second = [call.result(5) for call in calls]
    assert first == second and len(state.workflows) == 1
    path, attempt = first
    assert state.entered.wait(5)
    rejected = client.post(f"{API}/evaluations", headers=headers | {"Idempotency-Key": "start"},
                           json=submission | {"utc_offset_minutes": 0})
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "idempotency_conflict"
    cancelled = client.post(path + "/cancel", headers=headers, json={"attempt_id": attempt}).json()
    assert cancelled["state"] == "cancelled" and cancelled["cancellation_pending"] is True
    resubmit_headers = headers | {"Idempotency-Key": "resubmit"}
    payload = submission | {"attempt_id": attempt}
    rejected = client.post(path + "/resubmit", headers=resubmit_headers, json=payload)
    assert rejected.json()["error"]["code"] == "assessment_stopping"
    state.release.set()
    _wait(client, path, headers, lambda data: not data["cancellation_pending"])
    restarted = client.post(path + "/resubmit", headers=resubmit_headers, json=payload)
    assert restarted.status_code in (200, 202) and restarted.headers["Location"] != path
    replay = client.post(path + "/resubmit", headers=resubmit_headers, json=payload)
    assert replay.headers["Location"] == restarted.headers["Location"]
    assert len(state.workflows) == 2
    assert client.get(path, headers=headers).status_code == 404


def test_clarification_accepts_valid_answer_only_once(web, submission):
    client, state = web
    state.mode = "clarification"
    headers, _ = _open(client)
    path, attempt = _start(client, headers, submission)
    waiting = _wait(client, path, headers, lambda data: data["state"] == "awaiting_clarification")
    clarification = waiting["clarification"]
    assert clarification["options"] == [{"model": "X100-A"}]
    answer_url = f"{path}/clarifications/{clarification['id']}/answer"
    payload = {"attempt_id": attempt, "choice": "other", "model": "X100"}
    rejected = client.post(answer_url, headers=headers, json=payload)
    assert rejected.json()["error"]["field_errors"] == {"model": "repeated_model"}
    payload.update(choice="detected", model="X100-A")
    assert client.post(answer_url, headers=headers, json=payload).status_code == 202
    assert client.post(answer_url, headers=headers, json=payload).status_code == 409
    _wait(client, path, headers, lambda data: data["state"] == "completed")
    assert state.workflows[0].answers == [("detected", "X100-A")]


def test_evaluation_retry_reuses_workflow_and_updates_attempt_after_failure(web, submission):
    client, state = web
    state.mode = "failed"
    headers, _ = _open(client)
    path, attempt = _start(client, headers, submission)
    failed = _wait(client, path, headers, lambda data: data["state"] == "failed")
    assert set(failed) == {"id", "attempt_id", "state"}
    state.mode = "completed"
    retried = client.post(path + "/retry", headers=headers, json={"attempt_id": attempt}).json()
    assert retried["attempt_id"] != attempt and len(state.workflows) == 1
    assert client.post(path + "/cancel", headers=headers, json={"attempt_id": attempt}).status_code == 409
    _wait(client, path, headers, lambda data: data["state"] == "completed")
    late_cancel = client.post(path + "/cancel", headers=headers, json={"attempt_id": retried["attempt_id"]})
    assert late_cancel.status_code == 200 and late_cancel.json()["state"] == "completed"


def test_report_exposes_public_fields_and_remains_available_after_pdf_failure(web, submission, monkeypatch):
    client, _ = web
    headers, _ = _open(client)
    path, _ = _start(client, headers, submission)
    complete = _wait(client, path, headers, lambda data: data["state"] == "completed")
    report = client.get(complete["report_url"], headers=headers).json()
    assert "assessment_date" not in report and report["sources"] == [{"title": "Manual", "url": REPORT.sources[0].url}]
    pdf = client.get(path + "/report.pdf", headers=headers)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert pdf.headers["Content-Disposition"] == 'attachment; filename="donapt_Acme_X100_2026-12-16.pdf"'

    def broken(report):
        raise RuntimeError("private renderer failure")

    monkeypatch.setattr(routes, "generate_pdf", broken)
    failed = client.get(path + "/report.pdf", headers=headers)
    assert failed.json()["error"]["code"] == "pdf_unavailable"
    assert "private renderer failure" not in failed.text
    assert client.get(complete["report_url"], headers=headers).json() == report


def test_pdf_download_rejects_delivery_when_session_is_abandoned_during_render(web, submission, monkeypatch):
    client, state = web
    headers, interaction = _open(client)
    path, _ = _start(client, headers, submission)
    _wait(client, path, headers, lambda data: data["state"] == "completed")
    rendering = Event()

    def wait_for_abandon(report):
        rendering.set()
        assert state.release.wait(5)
        return "test.pdf", b"%PDF"

    monkeypatch.setattr(routes, "generate_pdf", wait_for_abandon)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.get, path + "/report.pdf", headers=headers)
        try:
            assert rendering.wait(5)
            assert client.post(f"{API}/session/abandon", headers=headers,
                               json={"interaction_id": interaction}).status_code == 204
            new_headers, _ = _open(client)
            assert client.get(path, headers=new_headers).status_code == 404
        finally:
            state.release.set()
        assert future.result(5).status_code == 404


def test_evaluation_resubmit_reuses_workflow_only_for_exact_form(web, submission):
    client, state = web
    state.mode = "failed"
    headers, _ = _open(client)
    path, attempt = _start(client, headers, submission)
    _wait(client, path, headers, lambda data: data["state"] == "failed")
    same = client.post(path + "/resubmit", headers=headers | {"Idempotency-Key": "same"},
                       json=submission | {"attempt_id": attempt})
    assert same.headers["Location"] == path and len(state.workflows) == 1
    failed = _wait(client, path, headers, lambda data: data["state"] == "failed")
    changed = submission | {"form": submission["form"] | {"model": "X100 "}}
    new = client.post(path + "/resubmit", headers=headers | {"Idempotency-Key": "changed"},
                      json=changed | {"attempt_id": failed["attempt_id"]})
    assert new.headers["Location"] != path and len(state.workflows) == 2


@pytest.mark.parametrize(("mode", "target"), [
    ("blocking", "running"), ("clarification", "awaiting_clarification"),
    ("failed", "failed"), ("unable", "unable_to_assess"), ("completed", "completed"),
])
def test_session_renews_activity_only_for_running_and_completed_evaluations(web, submission, mode, target):
    client, state = web
    state.mode = mode
    headers, _ = _open(client)
    path, _ = _start(client, headers, submission)
    _wait(client, path, headers, lambda data: data["state"] == target)
    lifetime = 3600 if target == "completed" else 1800
    state.now = lifetime - 1
    assert client.post(f"{API}/session/heartbeat", headers=headers).status_code == 204
    assert client.get(path, headers=headers).status_code == 200
    if target in {"completed", "running"}:
        state.now = lifetime
        assert client.get(path, headers=headers).status_code == 200
        state.now += lifetime
    else:
        state.now = lifetime
    state.sessions.expire()
    assert state.sessions.find(client.cookies.get(COOKIES)) is None
    assert client.get(path, headers=headers).status_code == 404


@pytest.mark.parametrize(("mode", "target", "renewed"), [
    ("blocking", "cancelled", True),
    ("failed", "failed", True),
    ("unable", "unable_to_assess", True),
    ("clarification", "awaiting_clarification", False),
])
def test_explicit_heartbeat_renews_only_actionable_terminal_states(web, submission, mode, target, renewed):
    client, state = web
    state.mode = mode
    headers, _ = _open(client)
    path, attempt = _start(client, headers, submission)
    if target == "cancelled":
        client.post(path + "/cancel", headers=headers, json={"attempt_id": attempt})
        state.release.set()
    _wait(client, path, headers, lambda data: data["state"] == target and not data.get("cancellation_pending"))
    state.now = 1799
    response = client.post(f"{API}/session/heartbeat", headers=headers, params={"activity": "explicit"})
    assert response.status_code == 204
    state.now = 1800
    assert client.get(path, headers=headers).status_code == (200 if renewed else 404)
    if renewed:
        state.now = 3599
        assert client.get(path, headers=headers).status_code == 404


def test_cancellation_polling_renews_pending_session_but_not_finished_cancellation(web, submission):
    client, state = web
    state.mode = "blocking"
    headers, _ = _open(client)
    path, attempt = _start(client, headers, submission)
    assert state.entered.wait(5)
    cancelled = client.post(path + "/cancel", headers=headers, json={"attempt_id": attempt})
    assert cancelled.json()["cancellation_pending"]
    for now in (1799, 3598):
        state.now = now
        assert client.get(path, headers=headers).json()["cancellation_pending"]
    state.now = 4500
    state.release.set()
    _wait(client, path, headers, lambda data: not data["cancellation_pending"])
    state.now = 6299
    assert client.get(path, headers=headers).status_code == 200
    assert client.post(f"{API}/session/heartbeat", headers=headers).status_code == 204
    state.now = 6300
    assert client.get(path, headers=headers).status_code == 404


def test_cancellation_expires_when_pending_without_communication(web, submission):
    client, state = web
    state.mode = "blocking"
    headers, _ = _open(client)
    path, attempt = _start(client, headers, submission)
    assert state.entered.wait(5)
    cancelled = client.post(path + "/cancel", headers=headers, json={"attempt_id": attempt})
    assert cancelled.json()["cancellation_pending"]
    state.now = 1800
    assert client.get(path, headers=headers).status_code == 404


def test_heartbeat_renews_form_session_before_idle_timeout(web):
    client, state = web
    headers, _ = _open(client)
    state.now = 1799
    assert client.post(f"{API}/session/heartbeat", headers=headers).status_code == 204
    state.now = 3599
    state.sessions.expire()
    assert client.post(f"{API}/session/heartbeat", headers=headers).status_code == 404
    cookie = client.cookies.get(COOKIES)
    _, reopened = _open(client)
    assert state.sessions.find(cookie).id == reopened
    assert client.cookies.get(COOKIES) == cookie


def _separate_sessions(client, count):
    headers = []
    for _ in range(count):
        client.cookies.clear()
        session, _ = _open(client)
        headers.append(session | {"Cookie": f"{COOKIES}={client.cookies.get(COOKIES)}"})
    return headers


def test_processing_capacity_rejects_third_concurrent_start_without_charging_and_waits_for_cancellation(
    web, submission, usage_store,
):
    client, state = web
    state.mode = "blocking"
    sessions = _separate_sessions(client, 3)
    barrier = Barrier(3)

    def start(index):
        barrier.wait(5)
        headers = sessions[index] | {"Idempotency-Key": "capacity"}
        response = client.post(f"{API}/evaluations", headers=headers, json=submission)
        return headers, response

    with ThreadPoolExecutor(3) as pool:
        attempts = list(pool.map(start, range(3)))
    assert sorted(response.status_code for _, response in attempts) == [202, 202, 503]
    blocked_headers, blocked = next((headers, response) for headers, response in attempts
                                    if response.status_code == 503)
    assert blocked.json()["error"]["code"] == "processing_capacity"
    assert len(state.workflows) == 2
    assert sum(doc["count"] for key, doc in usage_store.records.items() if key.startswith("usage_days/")) == 2
    assert sum(doc["reserved"] for key, doc in usage_store.records.items() if key.startswith("usage_months/")) == 4_000_000
    assert client.get(f"{API}/availability", headers=blocked_headers).status_code == 204

    active_headers, active = next((headers, response) for headers, response in attempts
                                  if response.status_code == 202)
    replay = client.post(f"{API}/evaluations", headers=active_headers, json=submission)
    assert replay.headers["location"] == active.headers["location"]
    path = active.headers["location"]
    attempt = active.json()["attempt_id"]
    cancelled = client.post(path + "/cancel", headers=active_headers, json={"attempt_id": attempt})
    assert cancelled.json()["cancellation_pending"]
    assert client.post(f"{API}/evaluations", headers=blocked_headers, json=submission).status_code == 503

    state.release.set()
    _wait(client, path, active_headers, lambda data: not data["cancellation_pending"])
    accepted = client.post(f"{API}/evaluations", headers=blocked_headers, json=submission)
    assert accepted.status_code == 202
    assert sum(doc["count"] for key, doc in usage_store.records.items() if key.startswith("usage_days/")) == 3


@pytest.mark.parametrize(("mode", "terminal", "action"), [
    ("failed", "failed", "retry"),
    ("paused", "paused", "resubmit"),
    ("clarification", "awaiting_clarification", "answer"),
    ("clarification", "awaiting_clarification", "edit"),
])
def test_processing_capacity_is_rechecked_when_continuing_without_losing_review_state(
    web, submission, usage_store, mode, terminal, action,
):
    client, state = web
    original, first, second = _separate_sessions(client, 3)
    state.mode = mode
    path, attempt = _start(client, original, submission)
    before = _wait(client, path, original, lambda data: data["state"] == terminal)
    state.mode = "blocking"
    active = [_start(client, headers, submission) for headers in (first, second)]

    route = path + "/" + ("resubmit" if action in ("edit", "resubmit") else "retry")
    post = {"attempt_id": attempt}
    if action in ("resubmit", "edit"):
        post.update(submission)
        if action == "edit":
            post["form"] = submission["form"] | {"model": "X200"}
    elif action == "answer":
        route = f"{path}/clarifications/{before['clarification']['id']}/answer"
        post.update(choice="unknown")
    original |= {"Idempotency-Key": "continue"}
    blocked = client.post(route, headers=original, json=post)
    assert blocked.status_code == 503 and blocked.json()["error"]["code"] == "processing_capacity"
    assert client.get(path, headers=original).json() == before
    if action in ("answer", "edit"):
        assert state.workflows[0].answers == []
    assert sum(doc["count"] for key, doc in usage_store.records.items() if key.startswith("usage_days/")) == 3

    state.mode = "completed"
    state.release.set()
    _wait(client, active[0][0], first, lambda data: data["state"] == "completed")
    resumed = client.post(route, headers=original, json=post)
    assert resumed.status_code in (200, 202)
    target = resumed.headers["location"]
    assert (target != path) == (action == "edit")
    _wait(client, target, original, lambda data: data["state"] == "completed")
    assert sum(doc["count"] for key, doc in usage_store.records.items() if key.startswith("usage_days/")) == (
        4 if action == "edit" else 3
    )
