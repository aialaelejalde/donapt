"""
Handles web requests and connects the user interface
with the backend components.
"""

import logging
import re
from secrets import compare_digest
from threading import Lock
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from backend.environmental_data.location import COUNTRY_NAMES, normalize_country_code, search_locations, select_location
from backend.integrations.open_meteo import OpenMeteoError
from backend.reporting.pdf import generate_pdf
from backend.reporting.report import AssessmentReport
from backend.web.forms import (
    APIError, Abandonment, Attempt, Clarification, Confirmation, Identifier,
    Resubmission, Submission, assessment_input, read_payload,
)
from backend.web.sessions import COOKIE, MAX_STORED_SEARCHES, BrowserSession
from backend.workflow.lifecycle import (
    CancellationPending, ClarificationConflict, EvaluationSnapshot, StaleAttempt, StartConflict, StartKeyConflict,
)

router = APIRouter(prefix="/api/v1")
_LOGGER = logging.getLogger(__name__)
_PDF_LOCK = Lock()


@router.get("/availability", status_code=204)
def availability(request: Request):
    sessions = request.app.state.sessions
    sessions.lifecycle.usage.available(sessions.visitor(request.cookies.get(COOKIE)))
    return Response(status_code=204)


@router.post("/session")
def open_session(request: Request, response: Response):
    sessions = request.app.state.sessions
    session, created = sessions.open(request.cookies.get(COOKIE), _tab(request))
    response.status_code = 201 if created else 200
    return {"interaction_id": session.id, "csrf_token": session.csrf_token}


@router.post("/session/heartbeat", status_code=204)
def heartbeat(request: Request, activity: Literal["automatic", "explicit"] = "automatic"):
    """Update session activity for an open form, report or explicit user action."""
    sessions, session = _session(request)
    with sessions.active(session):
        if session.evaluation_id is None:
            session.last_activity = sessions.clock()
        else:
            states = ("completed", "cancelled", "failed", "unable_to_assess", "paused") if activity == "explicit" else ("completed",)
            sessions.lifecycle.touch(session.id, session.evaluation_id, states=states)
    return Response(status_code=204)


@router.post("/session/abandon", status_code=204)
def abandon(request: Request, payload: Annotated[Abandonment, Depends(read_payload(Abandonment))]):
    """Discard the matching session without affecting a newer one."""
    sessions = request.app.state.sessions
    session = sessions.find(request.cookies.get(COOKIE))
    if session is not None and session.id == payload.interaction_id:
        _, session = _session(request)
        sessions.abandon(session, payload.interaction_id)
    return Response(status_code=204)


@router.get("/countries")
def countries():
    return {"countries": [{"code": code, "name": name} for code, name in
                          sorted(COUNTRY_NAMES.items(), key=lambda item: item[1].casefold())]}


@router.get("/locations")
def locations(request: Request, country: str, q: str):
    """Search for locations and keep the original candidates in the session."""
    sessions, session = _session(request)
    try:
        country = normalize_country_code(country)
    except ValueError:
        raise APIError(422, "invalid_input", {"country": "invalid_value"}) from None
    with sessions.active(session):
        if session.evaluation_id is None:
            session.last_activity = sessions.clock()
    try:
        candidates = search_locations(q, country)
    except ValueError:
        raise APIError(422, "invalid_input", {"q": "invalid_value"}) from None
    except OpenMeteoError:
        raise APIError(503, "location_unavailable") from None
    search_id = uuid4().hex
    with sessions.active(session):
        if candidates:
            session.searches[search_id] = candidates
            if len(session.searches) > MAX_STORED_SEARCHES:
                del session.searches[next(iter(session.searches))]
    return {"search_id": search_id, "candidates": [_display(candidate) for candidate in candidates]}


@router.post("/locations/confirm")
def confirm_location(request: Request, payload: Annotated[Confirmation, Depends(read_payload(Confirmation))]):
    """Validate the selected location against the stored search results."""
    sessions, session = _session(request)
    with sessions.active(session):
        candidates = session.searches.get(payload.search_id)
        if candidates is None:
            raise APIError(409, "location_search_unavailable")
        try:
            location = select_location(candidates, payload.candidate_id)
        except ValueError:
            raise APIError(422, "invalid_input", {"candidate_id": "invalid_value"}) from None
        reference = next((key for key, value in session.locations.items() if value == location), None)
        if reference is None:
            reference = uuid4().hex
            session.locations[reference] = location
        if session.evaluation_id is None:
            session.last_activity = sessions.clock()
    return {"location_ref": reference, "display": _display(location)}


@router.post("/evaluations")
def start(request: Request, payload: Annotated[Submission, Depends(read_payload(Submission))]):
    return _submit(request, payload)


@router.get("/evaluations/{id}")
def status(request: Request, id: Identifier):
    sessions, session = _session(request)
    with sessions.active(session):
        snapshot = sessions.lifecycle.touch(session.id, id, states=("running",), include_pending_cancellation=True)
    return _public(snapshot)


@router.post("/evaluations/{id}/clarifications/{clarification_id}/answer")
def answer(request: Request, id: Identifier, clarification_id: Identifier,
           payload: Annotated[Clarification, Depends(read_payload(Clarification))]):
    sessions, session = _session(request)
    model = payload.model
    if payload.choice == "unknown":
        if model is not None:
            raise APIError(422, "invalid_input", {"model": "unexpected_field"})
    elif not model or not model.strip():
        raise APIError(422, "invalid_input", {"model": "required"})
    elif any(0xD800 <= ord(char) <= 0xDFFF for char in model):
        raise APIError(422, "invalid_input", {"model": "invalid_value"})
    elif payload.choice == "other":
        model = model.strip()
    with sessions.active(session):
        _check_attempt(sessions.lifecycle, session, id, payload.attempt_id)
        try:
            snapshot = sessions.lifecycle.answer(session.id, id, clarification_id, payload.choice,
                                                 model, attempt_id=payload.attempt_id)
        except ClarificationConflict:
            raise APIError(409, "clarification_not_pending") from None
        except ValueError as error:
            # The workflow owns the equivalence checks for previously supplied models.
            code = "repeated_model" if str(error).startswith("Please enter a more specific model") else "invalid_value"
            raise APIError(422, "invalid_input", {"model": code}) from None
    return _processing_response(snapshot)


@router.post("/evaluations/{id}/retry")
def retry(request: Request, id: Identifier, payload: Annotated[Attempt, Depends(read_payload(Attempt))]):
    """Retry the assessment or return its current state."""
    sessions, session = _session(request)
    with sessions.active(session):
        _check_attempt(sessions.lifecycle, session, id, payload.attempt_id)
        snapshot = sessions.lifecycle.retry(session.id, id, attempt_id=payload.attempt_id)
        snapshot = _refresh_after_action(sessions.lifecycle, session, snapshot)
    return _processing_response(snapshot)


@router.post("/evaluations/{id}/resubmit")
def resubmit(request: Request, id: Identifier, payload: Annotated[Resubmission, Depends(read_payload(Resubmission))]):
    """Submit the reviewed form and apply the existing retry rules."""
    return _submit(request, payload, evaluation_id=id, attempt_id=payload.attempt_id)


@router.post("/evaluations/{id}/cancel")
def cancel(request: Request, id: Identifier, payload: Annotated[Attempt, Depends(read_payload(Attempt))]):
    """Request cancellation or return the result if processing has finished."""
    sessions, session = _session(request)
    with sessions.active(session):
        _check_attempt(sessions.lifecycle, session, id, payload.attempt_id)
        snapshot = sessions.lifecycle.cancel(session.id, id, attempt_id=payload.attempt_id, return_finished=True)
    return _public(snapshot)


@router.get("/evaluations/{id}/report")
def report(request: Request, id: Identifier):
    return _public_report(_report(request, id))


@router.get("/evaluations/{id}/report.pdf")
def report_pdf(request: Request, id: Identifier):
    current_report = _report(request, id)
    try:
        # PyMuPDF render calls must not overlap. Never wait here with a session lock.
        with _PDF_LOCK:
            filename, content = generate_pdf(current_report)
    except Exception as error:
        _LOGGER.warning("PDF render failed: %s", type(error).__name__)
        raise APIError(500, "pdf_unavailable") from None
    _report(request, id)
    return Response(content, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _session(request: Request):
    """Find the session and check its tab and CSRF token for POST requests."""
    sessions = request.app.state.sessions
    session = sessions.find(request.cookies.get(COOKIE))
    if session is None or session.tab != _tab(request):
        raise APIError(404, "not_found")
    if request.method == "POST":
        token = request.headers.get("X-CSRF-Token", "")
        if not compare_digest(session.csrf_token.encode("ascii"), token.encode("latin-1")):
            raise APIError(403, "invalid_csrf")
    return sessions, session


def _tab(request: Request) -> str:
    """Read and validate the tab identifier."""
    tab = request.headers.get("X-Tab-Id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", tab):
        raise APIError(400, "invalid_tab_id")
    return tab


def _submit(request: Request, payload: Submission, *, evaluation_id=None, attempt_id=None):
    """Validate the submitted form and start or resume the assessment."""
    sessions, session = _session(request)
    key = request.headers.get("Idempotency-Key", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key):
        raise APIError(400, "invalid_idempotency_key")
    with sessions.active(session):
        location = None
        if payload.location_ref is not None:
            location = session.locations.get(payload.location_ref)
            country, locality = payload.form.get("country"), payload.form.get("locality")
            if (location is None or not isinstance(country, str) or not isinstance(locality, str)
                    or location.country_code != country.strip().upper() or location.name != locality.strip()):
                raise APIError(409, "location_reference_invalid")
        initial = assessment_input(payload, location)
        try:
            snapshot = sessions.lifecycle.start(
                session.id, initial, start_key=key, attempt_id=attempt_id, evaluation_id=evaluation_id,
                require_new=evaluation_id is None, utc_offset_minutes=payload.utc_offset_minutes,
                visitor=sessions.visitor(session.cookie),
            )
        except StartKeyConflict:
            raise APIError(409, "idempotency_conflict") from None
        except StaleAttempt:
            raise APIError(409, "stale_attempt") from None
        except CancellationPending:
            raise APIError(409, "assessment_stopping") from None
        except StartConflict:
            raise APIError(409, "evaluation_conflict") from None
        session.evaluation_id = snapshot.id
        if evaluation_id is not None:
            snapshot = _refresh_after_action(sessions.lifecycle, session, snapshot)
    return _processing_response(snapshot)


def _check_attempt(lifecycle, session: BrowserSession, evaluation_id: str, attempt_id: str) -> None:
    """Reject requests for abandoned assessments or outdated attempts."""
    snapshot = lifecycle.snapshot(session.id, evaluation_id)
    if snapshot.state == "abandoned":
        raise APIError(404, "not_found")
    if snapshot.attempt_id != attempt_id:
        raise APIError(409, "stale_attempt")


def _refresh_after_action(lifecycle, session: BrowserSession, snapshot: EvaluationSnapshot) -> EvaluationSnapshot:
    """Update assessment activity after a user action in the allowed states."""
    return lifecycle.touch(session.id, snapshot.id, states=("running", "cancelled", "unable_to_assess", "completed"))


def _report(request: Request, evaluation_id: str) -> AssessmentReport:
    """Get the current report and update its retention time."""
    sessions, session = _session(request)
    with sessions.active(session):
        snapshot = sessions.lifecycle.touch(session.id, evaluation_id, states=("completed",))
        if snapshot.state == "abandoned":
            raise APIError(404, "not_found")
        if snapshot.state != "completed" or snapshot.report is None:
            raise APIError(409, "report_unavailable")
        return snapshot.report


def _display(location):
    """Return only the location details shown to the user."""
    return location.model_dump(include={"id", "name", "country_code", "country", "admin1", "admin2"})


def _processing_response(snapshot: EvaluationSnapshot) -> JSONResponse:
    """Return the public assessment state with the appropriate HTTP status."""
    return JSONResponse(_public(snapshot), status_code=202 if snapshot.state == "running" else 200,
                        headers={"Location": f"/api/v1/evaluations/{snapshot.id}"})


def _public(snapshot: EvaluationSnapshot) -> dict:
    """Return the assessment state and its public details."""
    if snapshot.state == "abandoned":
        raise APIError(404, "not_found")
    data = {"id": snapshot.id, "attempt_id": snapshot.attempt_id, "state": snapshot.state}
    if snapshot.usage_error is not None:
        data["usage_error"] = snapshot.usage_error
    if snapshot.state == "awaiting_clarification":
        data["clarification"] = {
            "id": snapshot.clarification_id, "options": [{"model": model} for model in snapshot.model_options],
        }
    if snapshot.state == "cancelled":
        data["cancellation_pending"] = snapshot.cancellation_pending
    if snapshot.state == "running" or snapshot.cancellation_pending:
        data["poll_after_ms"] = 2000
    if snapshot.state == "completed":
        data["report_url"] = f"/api/v1/evaluations/{snapshot.id}/report"
    return data


def _public_report(report: AssessmentReport) -> dict:
    """Return the report fields displayed in the web interface."""
    return {
        "manufacturer": report.manufacturer,
        "model": report.model,
        "equipment_type": report.equipment_type,
        "reported_condition": report.reported_condition,
        "equipment_description": report.equipment_description,
        "location": report.location,
        "outcome": report.outcome,
        "assessment_summary": report.assessment_summary,
        "notice": report.notice,
        "categories": [
            {"name": category.name, "findings": [
                {"name": finding.name, "status": finding.status, "equipment_requirements": finding.equipment_requirements,
                 "assessment": finding.assessment} for finding in category.findings
            ]} for category in report.categories
        ],
        "recommended_actions": list(report.recommended_actions),
        "sources": [{"title": source.title, "url": source.url} for source in report.sources],
    }
