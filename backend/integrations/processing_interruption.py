"""Stop assessment processing when the user cancels or abandons the assessment."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar


class OperationCancelled(Exception):
    """Indicate that an operation must stop."""
    pass


_stop_requested: ContextVar[Callable[[], bool] | None] = ContextVar("stop_requested", default=None)


@contextmanager
def cancellation_scope(stop_requested: Callable[[], bool]) -> Iterator[None]:
    """Keep cancellation requests separate for each assessment."""
    token = _stop_requested.set(stop_requested)
    try:
        yield
    finally:
        _stop_requested.reset(token)


def check_cancelled() -> None:
    """Check if cancellation has been requested and stop processing if needed."""
    stop_requested = _stop_requested.get()
    if stop_requested is not None and stop_requested():
        raise OperationCancelled()
