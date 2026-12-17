"""
Initializes the donapt web application and connects its backend
components with the web interface.
"""

import asyncio
import logging
import os
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from backend.integrations.pdf_isolation import OWNER_ENV, close_supervisor
from backend.integrations.firestore import Firestore, StoreUnavailable
from backend.integrations.usage import AssessmentLimit, Usage
from backend.settings import RESERVATION_RENEWAL
from backend.web.forms import APIError, validation_error
from backend.web.routes import router
from backend.web.sessions import COOKIE, COOKIE_DURATION, BrowserSessions, IDLE_TIMEOUT
from backend.workflow.lifecycle import ConcurrentAssessmentLimit, EvaluationLifecycle, EvaluationNotFound

_LOGGER = logging.getLogger(__name__)
_FRONTEND = Path(__file__).resolve().parent.parent / "frontend"


def start_backend(temporary_root: Path | None = None) -> EvaluationLifecycle:
    return EvaluationLifecycle(temporary_root)


def create_app(
    *, origin: str | None = None, temporary_root: Path | None = None, clock: Callable[[], float] = monotonic,
    usage_factory=Firestore,
) -> FastAPI:
    """Create the same-origin HTTP application for a single server process."""
    origin = origin if origin is not None else os.environ.get("DONAPT_ORIGIN", "")
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or origin != f"https://{parsed.netloc}" or parsed.username:
        raise ValueError("Configure DONAPT_ORIGIN as an HTTPS origin without a trailing slash.")
    try:
        cookie_key = bytes.fromhex(os.environ.get("DONAPT_COOKIE_KEY", ""))
    except ValueError:
        cookie_key = b""
    if len(cookie_key) != 32:
        raise ValueError("Configure DONAPT_COOKIE_KEY as a secret with 64 hexadecimal characters.")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if fd := os.environ.get(OWNER_ENV):
            os.set_inheritable(int(fd), False)
        usage = Usage(usage_factory())
        manager = EvaluationLifecycle(temporary_root, clock=clock, running_timeout=IDLE_TIMEOUT, usage=usage)
        sessions = BrowserSessions(manager, clock, cookie_key)
        app.state.sessions = sessions
        sweeper = asyncio.create_task(_sweep_sessions(sessions))
        try:
            yield
        finally:
            sweeper.cancel()
            with suppress(asyncio.CancelledError):
                await sweeper
            try:
                await run_in_threadpool(manager.close)
            finally:
                await run_in_threadpool(close_supervisor)
                del app.state.sessions

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False)
    app.include_router(router)
    app.mount("/static", StaticFiles(directory=_FRONTEND / "static"), name="static")
    app.mount("/assets", StaticFiles(directory=Path(__file__).resolve().parent / "assets"), name="assets")
    welcome_html = _welcome_html()

    @app.get("/", include_in_schema=False)
    def welcome(request: Request):
        if request.headers.get("X-Donapt-Bootstrap") != "1":
            return HTMLResponse(welcome_html)
        sessions = request.app.state.sessions
        response = Response(status_code=204)
        cookie = request.cookies.get(COOKIE)
        if not sessions.valid_cookie(cookie):
            cookie = sessions.issue_cookie()
        response.set_cookie(COOKIE, cookie, max_age=COOKIE_DURATION, secure=True, httponly=True,
                            samesite="lax", path="/")
        return response

    @app.middleware("http")
    async def protect(request: Request, call_next):
        request_id = uuid4().hex
        request.state.request_id = request_id
        try:
            supplied = request.headers.getlist("Origin")
            if (supplied and supplied != [origin]) or (request.method == "POST" and supplied != [origin]):
                raise APIError(403, "invalid_origin")
            response = await call_next(request)
        except APIError as error:
            response = _error(request, error)
        except EvaluationNotFound:
            response = _error(request, APIError(404, "not_found"))
        except AssessmentLimit:
            response = _error(request, APIError(429, "assessment_limit"))
        except ConcurrentAssessmentLimit:
            response = _error(request, APIError(503, "processing_capacity"))
        except StoreUnavailable:
            response = _error(request, APIError(503, "assessment_unavailable"))
        except Exception as error:
            _LOGGER.error("API request failed: request_id=%s error=%s", request_id, type(error).__name__)
            response = _error(request, APIError(500, "internal_error"))
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Request-Id"] = request_id
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError):
        return _error(request, validation_error(error.errors()))

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException):
        code = {404: "not_found", 405: "method_not_allowed", 429: "rate_limited",
                503: "temporarily_unavailable"}.get(error.status_code, "http_error")
        response = _error(request, APIError(error.status_code, code))
        if error.headers:
            response.headers.update(error.headers)
        return response

    return app


def _welcome_html() -> str:
    """Assemble local HTML fragments without a runtime template dependency."""
    templates = _FRONTEND / "templates"
    base = (templates / "base.html").read_text(encoding="utf-8")
    landing = (templates / "landing.html").read_text(encoding="utf-8")
    views = ("equipment", "facility", "review", "processing", "clarification", "error", "report", "report_content")
    fragments = "\n".join((templates / f"{view}.html").read_text(encoding="utf-8") for view in views)
    return base.replace("<!-- landing -->", landing).replace("<!-- views -->", fragments)


async def _sweep_sessions(sessions: BrowserSessions) -> None:
    """Remove expired sessions every 60 seconds."""
    next_sweep = monotonic() + RESERVATION_RENEWAL
    while True:
        await asyncio.sleep(max(0, next_sweep - monotonic()))
        next_sweep = monotonic() + RESERVATION_RENEWAL
        await asyncio.gather(run_in_threadpool(sessions.expire), run_in_threadpool(sessions.lifecycle.usage.sweep))


def _error(request: Request, error: APIError) -> JSONResponse:
    data = {"code": error.code, "request_id": request.state.request_id}
    if error.fields:
        data["field_errors"] = error.fields
    return JSONResponse({"error": data}, status_code=error.status)
