"""
Manages the assessment state, model clarifications, cancellation
and cleanup of temporary resources.
"""

import logging
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from shutil import rmtree
from tempfile import gettempdir
from threading import Condition, Event, Thread, current_thread
from time import monotonic
from typing import BinaryIO, Literal
from uuid import uuid4

from backend.compatibility.schema import Outcome
from backend.environmental_data.location import Location
from backend.integrations.firestore import StoreUnavailable
from backend.integrations.processing_interruption import OperationCancelled, cancellation_scope, check_cancelled
from backend.integrations.usage import AssessmentLimit, new_reservation, usage_scope
from backend.reporting.report import AssessmentReport
from backend.settings import MAX_CONCURRENT_ASSESSMENTS
from backend.workflow.inputs import FormValue, InitialAssessmentInput
from backend.workflow.run import AssessmentWorkflow, ProcessingStage


EvaluationState = Literal[
    "running", "awaiting_clarification", "completed", "unable_to_assess", "failed", "cancelled", "abandoned", "paused",
]
ClarificationChoice = Literal["detected", "other", "unknown"]
_EXPIRY_SECONDS = {
    "paused": 1800,
    "awaiting_clarification": 1800, "failed": 1800, "unable_to_assess": 1800, "cancelled": 1800, "completed": 3600,
}
_WORKSPACE_NAME = re.compile(r"assessment-[0-9a-f]{32}")
_LOGGER = logging.getLogger(__name__)


class StartConflict(RuntimeError):
    """The requested start conflicts with the current evaluation."""


class StartKeyConflict(ValueError):
    """The start key was already used for a different request."""


class StaleAttempt(StartConflict):
    """The requested attempt no longer matches the current one."""


class CancellationPending(StartConflict):
    """The previous worker has not finished stopping."""


class EvaluationNotFound(KeyError):
    """No current evaluation matches the supplied identifiers."""


class ClarificationConflict(RuntimeError):
    """The requested clarification is not pending."""


class ConcurrentAssessmentLimit(RuntimeError):
    """The maximum number of simultaneous assessments has been reached."""


@dataclass(frozen=True)
class EvaluationSnapshot:
    """Represent the current state and available results of an evaluation."""
    id: str
    state: EvaluationState
    stage: ProcessingStage
    clarification_id: str | None
    model_options: tuple[str, ...]
    outcome: Outcome | None
    report: AssessmentReport | None
    attempt_id: str
    cancellation_pending: bool = False
    usage_error: str | None = None


@dataclass
class _Evaluation:
    """Store the internal state and temporary resources of an evaluation."""
    id: str
    session_id: str
    workspace: Path
    form: Mapping[str, FormValue] | None
    last_activity: float
    form_fingerprint: bytes
    location: Location | None = None
    state: EvaluationState = "running"
    stage: ProcessingStage = "collection"
    clarification_id: str | None = None
    model_options: tuple[str, ...] = ()
    outcome: Outcome | None = None
    report: AssessmentReport | None = None
    workflow: AssessmentWorkflow | None = None
    worker: Thread | None = None
    stop: Event = field(default_factory=Event)
    attempt_id: str = ""
    usage_error: str | None = None
    unsettled_replies: dict = field(default_factory=dict)
    retry_pending: bool = False

    @property
    def cancellation_pending(self) -> bool:
        return self.state == "cancelled" and self.worker is not None

    def snapshot(self) -> EvaluationSnapshot:
        """Return a snapshot of the current evaluation state."""
        return EvaluationSnapshot(
            self.id, self.state, self.stage, self.clarification_id, self.model_options, self.outcome, self.report,
            self.attempt_id, self.cancellation_pending, self.usage_error,
        )


class EvaluationLifecycle:
    def __init__(
        self, root: Path | None = None, *, clock: Callable[[], float] = monotonic,
        running_timeout: float | None = None, usage=None,
    ):
        self._root = root if root is not None else Path(gettempdir()) / "donapt-assessments"
        self._root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self._root.is_symlink() or self._root.is_junction():
            raise ValueError("The evaluation temporary root cannot be a link.")
        self._root = self._root.resolve()
        self._root_lock = _lock_workspace_root(self._root)
        self._clock = clock
        self._running_timeout = running_timeout
        self.usage = usage
        self._lock = Condition()
        self._workers: set[Thread] = set()
        self._sessions: dict[str, _Evaluation] = {}
        self._start_requests: dict[str, dict[str, tuple[bytes, str | None, str | None, int | None, str]]] = {}
        self._pending_admissions: dict[tuple[str, str], tuple[bytes, str]] = {}
        self._released_workspaces: set[Path] = set()
        self._pending_cleanup: set[Path] = set()
        self._cleaning = 0
        self._closed = Event()
        try:
            for path in self._root.iterdir():
                if _WORKSPACE_NAME.fullmatch(path.name):
                    if not self._remove_workspace(path):
                        self._pending_cleanup.add(path)
            self._janitor = Thread(target=self._sweep, name="donapt-expiry", daemon=True)
            self._janitor.start()
        except (OSError, RuntimeError):
            self._root_lock.close()
            raise

    def start(
        self, session_id: str, initial: InitialAssessmentInput, *, attempt_id: str | None = None,
        start_key: str | None = None,
        evaluation_id: str | None = None, require_new: bool = False,
        utc_offset_minutes: int | None = None, visitor: str | None = None,
    ) -> EvaluationSnapshot:
        """Start once for each request key or resume an evaluation from review."""
        if not session_id:
            raise ValueError("A session identifier is required.")
        if start_key is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", start_key):
            raise ValueError("Invalid start request key.")
        with self._update():
            if self._closed.is_set():
                raise RuntimeError("The evaluation lifecycle has closed.")
            fingerprint = initial.form_fingerprint()
            requests = self._start_requests.get(session_id, {})
            receipt = requests.get(start_key) if start_key is not None else None
            if receipt is not None:
                saved_form, saved_attempt, saved_target, saved_offset, result_id = receipt
                if (saved_form, saved_attempt, saved_target, saved_offset) != (
                    fingerprint, attempt_id, evaluation_id, utc_offset_minutes,
                ):
                    raise StartKeyConflict("This start request key was used with different data.")
                return self._get(session_id, result_id).snapshot()
            previous = self._sessions.get(session_id)
            if previous is not None:
                self._expire(previous, self._clock())
                previous = self._sessions.get(session_id)
            if require_new and previous is not None:
                raise StartConflict("The session already has an evaluation.")
            if attempt_id is not None:
                if (previous is None or previous.state == "abandoned"
                        or (evaluation_id is not None and previous.id != evaluation_id)):
                    raise EvaluationNotFound("Evaluation not found.")
                if previous.attempt_id != attempt_id:
                    if evaluation_id is not None:
                        raise StaleAttempt()
                    return previous.snapshot()
                if evaluation_id is not None and previous.state == "cancelled" and previous.worker is not None:
                    raise CancellationPending()
                snapshot = self._retry_current(previous, initial, fingerprint, visitor=visitor, start_key=start_key)
            else:
                if previous is not None and (previous.worker is not None
                                             or previous.state in ("running", "awaiting_clarification")):
                    raise StartConflict("The session already has an active evaluation.")
                snapshot = self._start_new(session_id, initial, fingerprint, previous, visitor, start_key)
            if start_key is not None:
                self._start_requests.setdefault(session_id, {})[start_key] = (
                    fingerprint, attempt_id, evaluation_id, utc_offset_minutes, snapshot.id,
                )
            return snapshot

    def retry(
        self, session_id: str, evaluation_id: str, initial: InitialAssessmentInput | None = None, *,
        attempt_id: str | None = None,
    ) -> EvaluationSnapshot:
        """Retry the current failed attempt. Return its state if the attempt ID is missing or outdated."""
        with self._update():
            entry = self._get(session_id, evaluation_id)
            if attempt_id != entry.attempt_id:
                return entry.snapshot()
            fingerprint = initial.form_fingerprint() if initial is not None else None
            return self._retry_current(entry, initial, fingerprint)

    def _retry_current(
        self, entry: _Evaluation, initial: InitialAssessmentInput | None, fingerprint: bytes | None,
        *, visitor: str | None = None, start_key: str | None = None,
    ) -> EvaluationSnapshot:
        """Apply the same rules to a retry or a submission from review."""
        if entry.state == "abandoned":
            raise EvaluationNotFound("Evaluation not found.")
        changed = fingerprint is not None and fingerprint != entry.form_fingerprint
        if (changed and entry.state == "awaiting_clarification" and entry.worker is None
                and initial is not None and fingerprint is not None and start_key is not None):
            return self._start_new(entry.session_id, initial, fingerprint, entry, visitor, start_key)
        if entry.worker is not None or entry.state in ("running", "awaiting_clarification"):
            if changed:
                raise StartConflict("The session already has an active evaluation.")
            return entry.snapshot()
        if initial is not None and fingerprint is not None and (changed or entry.state == "cancelled"):
            return self._start_new(entry.session_id, initial, fingerprint, entry, visitor, start_key)
        if entry.state == "paused":
            self._check_processing_capacity()
            entry.state = "running"
            entry.usage_error = None
            entry.last_activity = self._clock()
            entry.attempt_id = ""
            self._launch(entry)
            return entry.snapshot()
        if entry.state == "failed":
            return self._resume(entry)
        return entry.snapshot()

    def _start_new(
        self, session_id: str, initial: InitialAssessmentInput, fingerprint: bytes, previous: _Evaluation | None,
        visitor: str | None, start_key: str | None,
    ) -> EvaluationSnapshot:
        """Start a new assessment and discard the previous one, if it exists."""
        self._check_processing_capacity()
        identifier = uuid4().hex
        workspace = self._root / f"assessment-{identifier}"
        workspace.mkdir(mode=0o700)
        entry = _Evaluation(
            identifier, session_id, workspace, initial.original_form, self._clock(), fingerprint,
            location=initial.location,
        )
        try:
            entry.workflow = AssessmentWorkflow(
                initial, workspace=workspace, on_stage=lambda stage: self._set_stage(entry, stage),
            )
            lease = None
            if self.usage is not None:
                if visitor is None or start_key is None:
                    raise StoreUnavailable()
                pending_key = (session_id, start_key)
                saved_form, lease = self._pending_admissions.setdefault(pending_key, (fingerprint, new_reservation()))
                if saved_form != fingerprint:
                    raise StartKeyConflict("This start request key was used with different data.")
                try:
                    self.usage.admit(visitor, start_key, lease)
                except AssessmentLimit:
                    del self._pending_admissions[pending_key]
                    raise
                del self._pending_admissions[pending_key]
        except Exception:
            self._released_workspaces.add(workspace)
            raise
        if previous is not None:
            self._stop(previous, "abandoned")
        self._sessions[session_id] = entry
        self._launch(entry, lease=lease)
        return entry.snapshot()

    def _resume(self, entry: _Evaluation) -> EvaluationSnapshot:
        """Launch one new attempt from the saved failure point."""
        self._check_processing_capacity()
        entry.state = "running"
        entry.outcome = None
        entry.last_activity = self._clock()
        entry.retry_pending = True
        self._launch(entry, retry=True)
        return entry.snapshot()

    def snapshot(self, session_id: str, evaluation_id: str) -> EvaluationSnapshot:
        """Return the evaluation snapshot without updating its last activity."""
        with self._update():
            return self._get(session_id, evaluation_id).snapshot()

    def touch(
        self, session_id: str, evaluation_id: str, *,
        states: tuple[EvaluationState, ...] | None = None,
        include_pending_cancellation: bool = False,
    ) -> EvaluationSnapshot:
        """Update the last activity time and return the evaluation snapshot."""
        with self._update():
            entry = self._get(session_id, evaluation_id)
            if states is None or entry.state in states or (include_pending_cancellation and entry.cancellation_pending):
                entry.last_activity = self._clock()
            return entry.snapshot()

    def review(self, session_id: str, evaluation_id: str) -> Mapping[str, FormValue]:
        """Retrieve the original form answers and update the last activity time."""
        return self.review_details(session_id, evaluation_id)[0]

    def review_details(
        self, session_id: str, evaluation_id: str,
    ) -> tuple[Mapping[str, FormValue], Location | None]:
        """Return the original form and its confirmed location together."""
        with self._update():
            entry = self._get(session_id, evaluation_id)
            if entry.state in ("completed", "abandoned") or entry.form is None:
                raise RuntimeError("This evaluation is not available for review.")
            entry.last_activity = self._clock()
            return entry.form, entry.location

    def answer(
        self, session_id: str, evaluation_id: str, clarification_id: str, choice: ClarificationChoice,
        model: str | None = None, *, attempt_id: str | None = None,
    ) -> EvaluationSnapshot:
        """Accept a valid answer to the current model clarification only once."""
        with self._update():
            entry = self._get(session_id, evaluation_id)
            if attempt_id is not None and attempt_id != entry.attempt_id:
                return entry.snapshot()
            if (entry.state != "awaiting_clarification" or entry.clarification_id != clarification_id
                    or entry.worker is not None or entry.workflow is None):
                raise ClarificationConflict("This clarification is no longer pending.")
            self._check_processing_capacity()
            entry.workflow.apply_clarification(choice, model)
            entry.clarification_id = None
            entry.model_options = ()
            entry.state = "running"
            entry.last_activity = self._clock()
            self._launch(entry)
            return entry.snapshot()

    def cancel(
        self, session_id: str, evaluation_id: str, *, attempt_id: str, return_finished: bool = False,
    ) -> EvaluationSnapshot:
        """Cancel only the attempt the user saw."""
        with self._update():
            entry = self._get(session_id, evaluation_id)
            if attempt_id != entry.attempt_id:
                return entry.snapshot()
            if entry.state not in ("running", "awaiting_clarification", "cancelled"):
                if return_finished:
                    return entry.snapshot()
                raise RuntimeError("This evaluation is no longer running.")
            if entry.state != "cancelled":
                entry.last_activity = self._clock()
                self._stop(entry, "cancelled")
            return entry.snapshot()

    def abandon(self, session_id: str, evaluation_id: str) -> EvaluationSnapshot:
        """Discard the assessment, including its form and saved results."""
        with self._update():
            entry = self._get(session_id, evaluation_id)
            self._stop(entry, "abandoned")
            return entry.snapshot()

    def end_session(self, session_id: str) -> None:
        """Drop all state after the server ends the session."""
        with self._update():
            entry = self._sessions.get(session_id)
            if entry is not None:
                self._stop(entry, "abandoned")
            self._start_requests.pop(session_id, None)
            for key in tuple(self._pending_admissions):
                if key[0] == session_id:
                    del self._pending_admissions[key]

    def expire(self) -> None:
        with self._update():
            now = self._clock()
            for entry in tuple(self._sessions.values()):
                self._expire(entry, now)
            self._released_workspaces.update(self._pending_cleanup)
            self._pending_cleanup.clear()

    def close(self) -> None:
        """Stop active assessments, wait for workers to finish, and clean up temporary files."""
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            workers = tuple(self._workers)
            for entry in tuple(self._sessions.values()):
                self._stop(entry, "abandoned")
            self._start_requests.clear()
            self._pending_admissions.clear()
        self._janitor.join()
        for worker in workers:
            worker.join()
        with self._lock:
            self._lock.wait_for(lambda: self._cleaning == 0)
            released = self._released_workspaces
            pending = self._pending_cleanup
            self._released_workspaces = set()
            self._pending_cleanup = set()
        try:
            pending.update(self._cleanup_workspaces(released))
            self._cleanup_workspaces(pending)
        finally:
            self._root_lock.close()

    @contextmanager
    def _update(self) -> Iterator[None]:
        """Claim released paths under the lock, then clean them outside it."""
        paths = set()
        try:
            with self._lock:
                try:
                    yield
                finally:
                    if self._released_workspaces and not self._closed.is_set():
                        paths = self._released_workspaces
                        self._released_workspaces = set()
                        self._cleaning += 1
        finally:
            if paths:
                failed = set()
                try:
                    failed = self._cleanup_workspaces(paths)
                finally:
                    with self._lock:
                        self._pending_cleanup.update(failed)
                        self._cleaning -= 1
                        self._lock.notify_all()

    def _get(self, session_id: str, evaluation_id: str) -> _Evaluation:
        """Retrieve a non-expired evaluation belonging to the specified session."""
        entry = self._sessions.get(session_id)
        if entry is None or entry.id != evaluation_id or self._expire(entry, self._clock()):
            raise EvaluationNotFound("Evaluation not found.")
        return entry

    def _expire(self, entry: _Evaluation, now: float) -> bool:
        if entry.state == "running" or entry.cancellation_pending:
            lifetime = self._running_timeout
        else:
            lifetime = _EXPIRY_SECONDS.get(entry.state)
        if lifetime is None or now - entry.last_activity < lifetime:
            return False
        self._stop(entry, "abandoned")
        return True

    def _check_processing_capacity(self) -> None:
        if len(self._workers) >= MAX_CONCURRENT_ASSESSMENTS:
            raise ConcurrentAssessmentLimit()

    def _launch(self, entry: _Evaluation, *, retry: bool = False, lease: str | None = None) -> None:
        """Start the worker thread responsible for processing the evaluation."""
        workflow = entry.workflow
        if workflow is None:
            raise RuntimeError("The evaluation workflow is not available.")
        if retry or not entry.attempt_id:
            entry.attempt_id = uuid4().hex
        worker = Thread(target=self._run, args=(entry, workflow, lease), name=f"donapt-{entry.id}", daemon=True)
        entry.worker = worker
        self._workers.add(worker)
        try:
            worker.start()
        except RuntimeError as error:
            self._workers.remove(worker)
            entry.worker = None
            entry.state = "failed"
            entry.outcome = "Something went wrong"
            entry.last_activity = self._clock()
            if lease is not None:
                self.usage.close(lease)
            _LOGGER.warning("Could not start evaluation worker: %s", type(error).__name__)

    def _set_stage(self, entry: _Evaluation, stage: ProcessingStage) -> None:
        """Update the processing stage after checking for cancellation."""
        with self._lock:
            check_cancelled()
            entry.stage = stage

    def _run(self, entry: _Evaluation, workflow: AssessmentWorkflow, lease: str | None) -> None:
        options = ()
        failed = False
        usage_error = None
        try:
            with cancellation_scope(entry.stop.is_set):
                check_cancelled()
                if self.usage is not None and lease is None:
                    lease = new_reservation()
                    self.usage.open(lease)
                with usage_scope(self.usage, lease, entry.unsettled_replies):
                    resume_failed_stage = entry.retry_pending
                    entry.retry_pending = False
                    options = workflow.retry(entry.stage) if resume_failed_stage else workflow.advance()
        except AssessmentLimit:
            usage_error = "assessment_limit"
        except StoreUnavailable:
            usage_error = "assessment_unavailable"
        except OperationCancelled:
            failed = True
        except Exception as error:
            _LOGGER.warning("Evaluation worker failed in %s: %s", entry.stage, type(error).__name__)
            failed = True
        finally:
            try:
                if lease is not None:
                    self.usage.close(lease, entry.unsettled_replies.values())
            except Exception as error:
                _LOGGER.warning("Could not close evaluation reservation: %s", type(error).__name__)
            with self._update():
                self._workers.discard(current_thread())
                entry.worker = None
                if entry.stop.is_set():
                    if entry.state == "cancelled":
                        entry.last_activity = self._clock()
                    self._release(entry)
                elif usage_error:
                    entry.usage_error = usage_error
                    self._finish(entry, "paused", None)
                elif failed:
                    self._finish(entry, "failed", "Something went wrong")
                elif options:
                    entry.state = "awaiting_clarification"
                    entry.clarification_id = uuid4().hex
                    entry.model_options = tuple(option.name for option in options)
                    entry.last_activity = self._clock()
                elif workflow.report is not None:
                    entry.report = workflow.report
                    entry.form = None
                    entry.location = None
                    self._finish(entry, "completed", workflow.outcome)
                    self._release(entry)
                elif workflow.outcome == "Unable to assess":
                    self._finish(entry, "unable_to_assess", workflow.outcome)
                    self._release(entry)
                else:
                    self._finish(entry, "failed", "Something went wrong")

    def _finish(self, entry: _Evaluation, state: EvaluationState, outcome: Outcome | None) -> None:
        entry.state = state
        entry.outcome = outcome
        entry.last_activity = self._clock()

    def _stop(self, entry: _Evaluation, state: Literal["cancelled", "abandoned"]) -> None:
        entry.stop.set()
        entry.state = state
        entry.clarification_id = None
        entry.model_options = ()
        entry.outcome = None
        entry.report = None
        if state == "abandoned":
            entry.form = None
            entry.location = None
        if entry.worker is None:
            self._release(entry)

    def _release(self, entry: _Evaluation) -> None:
        entry.unsettled_replies.clear()
        if entry.workflow is not None:
            entry.workflow = None
            self._released_workspaces.add(entry.workspace)
        if entry.state == "abandoned" and self._sessions.get(entry.session_id) is entry:
            del self._sessions[entry.session_id]

    def _cleanup_workspaces(self, paths: set[Path]) -> set[Path]:
        """Remove released workspaces and return the paths that need another try."""
        return {path for path in paths if not self._remove_workspace(path)}

    def _remove_workspace(self, path: Path) -> bool:
        try:
            if path.is_symlink():
                path.unlink()
            elif path.is_junction():
                path.rmdir()
            else:
                rmtree(path)
        except FileNotFoundError:
            pass
        except OSError:
            _LOGGER.warning("Evaluation temporary files could not be removed yet.")
            return False
        return True

    def _sweep(self) -> None:
        while not self._closed.wait(60):
            self.expire()


def _lock_workspace_root(root: Path) -> BinaryIO:
    """Prevent multiple evaluation managers from using the same temporary directory."""
    path = root / ".owner.lock"
    if path.is_symlink() or path.is_junction():
        raise ValueError("The evaluation lock cannot be a link.")
    handle = path.open("a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        handle.close()
        raise RuntimeError("The evaluation temporary root is already in use or cannot be locked.") from error
    return handle
