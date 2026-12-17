"""Own temporary browser sessions and their location selections."""

import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from hmac import compare_digest, digest
from secrets import token_bytes, token_hex, token_urlsafe
from threading import Lock
from uuid import uuid4

from backend.environmental_data.location import Location
from backend.web.forms import APIError
from backend.workflow.lifecycle import EvaluationNotFound

COOKIE = "__Host-donapt"
IDLE_TIMEOUT = 30 * 60
COOKIE_DURATION = 30 * 24 * 60 * 60
MAX_STORED_SEARCHES = 5


@dataclass
class BrowserSession:
    cookie: str
    tab: str
    last_activity: float
    id: str = field(default_factory=lambda: uuid4().hex)
    csrf_token: str = field(default_factory=token_urlsafe)
    evaluation_id: str | None = None
    searches: dict[str, tuple[Location, ...]] = field(default_factory=dict)
    locations: dict[str, Location] = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)
    closed: bool = False


class BrowserSessions:
    def __init__(self, lifecycle, clock, cookie_key=None):
        self.lifecycle = lifecycle
        self.clock = clock
        self._lock = Lock()
        self._cookie_key = cookie_key if cookie_key is not None else token_bytes(32)
        self._sessions: dict[str, BrowserSession] = {}

    def issue_cookie(self) -> str:
        identity = token_hex(32)
        signature = digest(self._cookie_key, identity.encode("ascii"), "sha256").hex()
        return f"{identity}.{signature}"

    def valid_cookie(self, cookie: str | None) -> bool:
        if cookie is None or not re.fullmatch(r"[a-f0-9]{64}\.[a-f0-9]{64}", cookie):
            return False
        identity, signature = cookie.split(".")
        expected = digest(self._cookie_key, identity.encode("ascii"), "sha256").hex()
        return compare_digest(expected, signature)

    def open(self, cookie: str | None, tab: str) -> tuple[BrowserSession, bool]:
        if cookie is None or not self.valid_cookie(cookie):
            raise APIError(403, "invalid_browser_cookie")
        while True:
            with self._lock:
                existing = self._sessions.get(cookie)
                if existing is None:
                    session = BrowserSession(cookie, tab, self.clock())
                    self._sessions[cookie] = session
                    return session, True
            with existing.lock:
                if self._live(existing):
                    if existing.tab != tab:
                        raise APIError(409, "session_in_use")
                    if existing.evaluation_id is None:
                        existing.last_activity = self.clock()
                    return existing, False

    def visitor(self, cookie: str | None) -> str:
        if cookie is None or not self.valid_cookie(cookie):
            raise APIError(403, "invalid_browser_cookie")
        return cookie.split(".", 1)[0]

    def find(self, cookie: str | None) -> BrowserSession | None:
        with self._lock:
            return self._sessions.get(cookie) if cookie is not None else None

    @contextmanager
    def active(self, session: BrowserSession):
        with session.lock:
            if not self._live(session):
                raise APIError(404, "not_found")
            yield session

    def abandon(self, session: BrowserSession, interaction_id: str) -> None:
        with session.lock:
            if session.id == interaction_id:
                self._end(session)

    def expire(self) -> None:
        with self._lock:
            sessions = tuple(self._sessions.values())
        for session in sessions:
            with session.lock:
                self._live(session)

    def _live(self, session: BrowserSession) -> bool:
        if session.closed:
            return False
        if session.evaluation_id is None:
            if self.clock() - session.last_activity >= IDLE_TIMEOUT:
                self._end(session)
                return False
        else:
            try:
                snapshot = self.lifecycle.snapshot(session.id, session.evaluation_id)
            except EvaluationNotFound:
                self._end(session)
                return False
            if snapshot.state == "abandoned":
                self._end(session)
                return False
        return True

    def _end(self, session: BrowserSession) -> None:
        if session.closed:
            return
        session.closed = True
        with self._lock:
            if self._sessions.get(session.cookie) is session:
                del self._sessions[session.cookie]
        session.searches.clear()
        session.locations.clear()
        self.lifecycle.end_session(session.id)
