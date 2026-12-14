"""
Manages the assessment state, model clarifications, cancellation
and cleanup of temporary resources.
"""

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from shutil import rmtree
from tempfile import gettempdir
from threading import Event, Lock, Thread
from time import monotonic
from typing import Literal
from uuid import uuid4

from backend.compatibility.schema import Outcome
from backend.integrations.processing_interruption import OperationCancelled, cancellation_scope, check_cancelled
from backend.reporting.report import AssessmentReport
from backend.workflow.inputs import FormValue, InitialAssessmentInput
from backend.workflow.run import AssessmentWorkflow, ProcessingStage


EvaluationState = Literal[
    "running", "awaiting_clarification", "completed", "unable_to_assess", "failed", "cancelled", "abandoned",
]
ClarificationChoice = Literal["detected", "other", "unknown"]
_EXPIRY_SECONDS = {"awaiting_clarification": 1800, "failed": 1800, "unable_to_assess": 1800, "completed": 3600}
_WORKSPACE_NAME = re.compile(r"assessment-[0-9a-f]{32}")
_LOGGER = logging.getLogger(__name__)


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


@dataclass
class _Evaluation:
    """Store the internal state and temporary resources of an evaluation."""
    id: str
    session_id: str
    workspace: Path
    form: Mapping[str, FormValue] | None
    last_activity: float
    form_fingerprint: bytes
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

    def snapshot(self) -> EvaluationSnapshot:
        """Return a snapshot of the current evaluation state."""
        return EvaluationSnapshot(
            self.id, self.state, self.stage, self.clarification_id, self.model_options, self.outcome, self.report,
            self.attempt_id,
        )


class EvaluationLifecycle:
    def __init__(self, root: Path | None = None, *, clock: Callable[[], float] = monotonic):
        self._root = root if root is not None else Path(gettempdir()) / "donapt-assessments"
        self._root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self._root.is_symlink() or self._root.is_junction():
            raise ValueError("The evaluation temporary root cannot be a link.")
        self._root = self._root.resolve()
        self._clock = clock
        self._lock = Lock()
        self._sessions: dict[str, _Evaluation] = {}
        self._pending_cleanup: set[Path] = set()
        self._closed = Event()
        for path in self._root.iterdir():
            if _WORKSPACE_NAME.fullmatch(path.name):
                self._remove_workspace(path)
        self._janitor = Thread(target=self._sweep, name="donapt-expiry", daemon=True)
        self._janitor.start()

    def start(
        self, session_id: str, initial: InitialAssessmentInput, *, attempt_id: str | None = None,
    ) -> EvaluationSnapshot:
        if not session_id:
            raise ValueError("A session identifier is required.")
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("The evaluation lifecycle has closed.")
            previous = self._sessions.get(session_id)
            if previous is not None and self._expire(previous, self._clock()):
                previous = None
            if previous is not None and attempt_id is not None and previous.attempt_id != attempt_id:
                return previous.snapshot()
            unchanged = previous is not None and previous.form_fingerprint == initial.form_fingerprint()
            if previous is not None:
                if previous.worker is not None or previous.state in ("running", "awaiting_clarification"):
                    if attempt_id is not None and unchanged and previous.state in ("running", "awaiting_clarification"):
                        return previous.snapshot()
                    raise RuntimeError("The session already has an active evaluation.")
                if unchanged and previous.state == "failed":
                    return self._resume(previous)
                if unchanged and attempt_id is not None and previous.state == "completed":
                    return previous.snapshot()
            return self._start_new(session_id, initial, previous)

    def retry(
        self, session_id: str, evaluation_id: str, initial: InitialAssessmentInput | None = None, *,
        attempt_id: str | None = None,
    ) -> EvaluationSnapshot:
        """Recover the current attempt or restart it after a user action."""
        with self._lock:
            entry = self._get(session_id, evaluation_id)
            if attempt_id is not None and attempt_id != entry.attempt_id:
                return entry.snapshot()
            changed = initial is not None and initial.form_fingerprint() != entry.form_fingerprint
            if entry.worker is not None or entry.state in ("running", "awaiting_clarification"):
                if changed:
                    raise RuntimeError("The session already has an active evaluation.")
                return entry.snapshot()
            if initial is not None and (changed or entry.state == "cancelled"):
                return self._start_new(session_id, initial, entry)
            if entry.state == "failed":
                return self._resume(entry)
            return entry.snapshot()

    def _start_new(
        self, session_id: str, initial: InitialAssessmentInput, previous: _Evaluation | None,
    ) -> EvaluationSnapshot:
        """Start a new assessment and discard the previous one, if it exists."""
        identifier = uuid4().hex
        workspace = self._root / f"assessment-{identifier}"
        workspace.mkdir(mode=0o700)
        entry = _Evaluation(
            identifier, session_id, workspace, initial.original_form, self._clock(), initial.form_fingerprint(),
        )
        try:
            entry.workflow = AssessmentWorkflow(
                initial, workspace=workspace, on_stage=lambda stage: self._set_stage(entry, stage),
            )
        except Exception:
            self._remove_workspace(workspace)
            raise
        if previous is not None:
            self._stop(previous, "abandoned")
        self._sessions[session_id] = entry
        self._launch(entry)
        return entry.snapshot()

    def _resume(self, entry: _Evaluation) -> EvaluationSnapshot:
        """Launch one new attempt from the saved failure point."""
        entry.state = "running"
        entry.outcome = None
        entry.last_activity = self._clock()
        self._launch(entry, retry=True)
        return entry.snapshot()

    def snapshot(self, session_id: str, evaluation_id: str) -> EvaluationSnapshot:
        """Return the evaluation snapshot without updating its last activity."""
        with self._lock:
            return self._get(session_id, evaluation_id).snapshot()

    def touch(self, session_id: str, evaluation_id: str) -> EvaluationSnapshot:
        """Update the last activity time and return the evaluation snapshot."""
        with self._lock:
            entry = self._get(session_id, evaluation_id)
            entry.last_activity = self._clock()
            return entry.snapshot()

    def review(self, session_id: str, evaluation_id: str) -> Mapping[str, FormValue]:
        """Retrieve the original form answers and update the last activity time."""
        with self._lock:
            entry = self._get(session_id, evaluation_id)
            if entry.state in ("completed", "abandoned") or entry.form is None:
                raise RuntimeError("This evaluation is not available for review.")
            entry.last_activity = self._clock()
            return entry.form

    def answer(
        self, session_id: str, evaluation_id: str, clarification_id: str, choice: ClarificationChoice,
        model: str | None = None,
    ) -> EvaluationSnapshot:
        with self._lock:
            entry = self._get(session_id, evaluation_id)
            if (entry.state != "awaiting_clarification" or entry.clarification_id != clarification_id
                    or entry.worker is not None or entry.workflow is None):
                raise RuntimeError("This clarification is no longer pending.")
            entry.workflow.apply_clarification(choice, model)
            entry.clarification_id = None
            entry.model_options = ()
            entry.state = "running"
            entry.last_activity = self._clock()
            self._launch(entry)
            return entry.snapshot()

    def cancel(self, session_id: str, evaluation_id: str) -> EvaluationSnapshot:
        with self._lock:
            entry = self._get(session_id, evaluation_id)
            if entry.state not in ("running", "awaiting_clarification", "cancelled"):
                raise RuntimeError("This evaluation is no longer running.")
            self._stop(entry, "cancelled")
            return entry.snapshot()

    def abandon(self, session_id: str, evaluation_id: str) -> EvaluationSnapshot:
        with self._lock:
            entry = self._get(session_id, evaluation_id)
            self._stop(entry, "abandoned")
            return entry.snapshot()

    def expire(self) -> None:
        with self._lock:
            now = self._clock()
            for entry in tuple(self._sessions.values()):
                self._expire(entry, now)
            for path in tuple(self._pending_cleanup):
                self._remove_workspace(path)

    def close(self) -> None:
        with self._lock:
            self._closed.set()
            for entry in tuple(self._sessions.values()):
                self._stop(entry, "abandoned")
        self._janitor.join()

    def _get(self, session_id: str, evaluation_id: str) -> _Evaluation:
        """Retrieve a non-expired evaluation belonging to the specified session."""
        entry = self._sessions.get(session_id)
        if entry is None or entry.id != evaluation_id or self._expire(entry, self._clock()):
            raise KeyError("Evaluation not found.")
        return entry

    def _expire(self, entry: _Evaluation, now: float) -> bool:
        lifetime = _EXPIRY_SECONDS.get(entry.state)
        if lifetime is None or now - entry.last_activity < lifetime:
            return False
        self._stop(entry, "abandoned")
        return True

    def _launch(self, entry: _Evaluation, *, retry: bool = False) -> None:
        """Start the worker thread responsible for processing the evaluation."""
        workflow = entry.workflow
        if workflow is None:
            raise RuntimeError("The evaluation workflow is not available.")
        if retry or not entry.attempt_id:
            entry.attempt_id = uuid4().hex
        worker = Thread(target=self._run, args=(entry, workflow, retry), name=f"donapt-{entry.id}", daemon=True)
        entry.worker = worker
        try:
            worker.start()
        except RuntimeError as error:
            entry.worker = None
            entry.state = "failed"
            entry.outcome = "Something went wrong"
            entry.last_activity = self._clock()
            _LOGGER.warning("Could not start evaluation worker: %s", type(error).__name__)

    def _set_stage(self, entry: _Evaluation, stage: ProcessingStage) -> None:
        """Update the processing stage after checking for cancellation."""
        with self._lock:
            check_cancelled()
            entry.stage = stage

    def _run(self, entry: _Evaluation, workflow: AssessmentWorkflow, retry: bool) -> None:
        options = ()
        failed = False
        try:
            with cancellation_scope(entry.stop.is_set):
                check_cancelled()
                options = workflow.retry(entry.stage) if retry else workflow.advance()
        except OperationCancelled:
            failed = True
        except Exception as error:
            _LOGGER.warning("Evaluation worker failed in %s: %s", entry.stage, type(error).__name__)
            failed = True
        finally:
            with self._lock:
                entry.worker = None
                if entry.stop.is_set():
                    self._release(entry)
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
        if entry.worker is None:
            self._release(entry)

    def _release(self, entry: _Evaluation) -> None:
        entry.workflow = None
        self._remove_workspace(entry.workspace)
        if entry.state == "abandoned" and self._sessions.get(entry.session_id) is entry:
            del self._sessions[entry.session_id]

    def _remove_workspace(self, path: Path) -> None:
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
            self._pending_cleanup.add(path)
            _LOGGER.warning("Evaluation temporary files could not be removed yet.")
            return
        self._pending_cleanup.discard(path)

    def _sweep(self) -> None:
        while not self._closed.wait(60):
            self.expire()
