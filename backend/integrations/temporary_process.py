"""Manage temporary processes and enforce execution time limits."""

import multiprocessing
from collections.abc import Callable
from multiprocessing.connection import Connection
from threading import Thread
from time import monotonic
from typing import TypeVar


_T = TypeVar("_T")


class WorkerError(RuntimeError):
    """Raised when a temporary process fails."""


def run_timed(operation: Callable[..., _T], timeout: float, *args) -> _T:
    """Execute a function in a temporary process with a strict time limit."""
    deadline = monotonic() + timeout
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_worker, args=(child, operation))
    reply: list[tuple] = []

    def exchange() -> None:
        try:
            parent.send(args)
            reply.append(parent.recv())
        except (EOFError, OSError):
            reply.append((False, "worker connection closed"))

    transfer = Thread(target=exchange)
    try:
        process.start()
        child.close()
        transfer.start()
        transfer.join(max(0, deadline - monotonic()))
        if transfer.is_alive() or monotonic() >= deadline:
            raise TimeoutError("deadline exceeded")
        process.join(max(0, deadline - monotonic()))
        if process.is_alive() or monotonic() >= deadline:
            raise TimeoutError("deadline exceeded")
        if not reply or process.exitcode:
            raise WorkerError("worker exited without a result")
        success, result = reply[0]
        if not success:
            raise WorkerError(result)
        return result
    finally:
        child.close()
        if process.pid is not None:
            if process.is_alive():
                process.kill()
            process.join()
        if transfer.ident is not None:
            transfer.join()
        parent.close()
        process.close()


def _worker(connection: Connection, operation: Callable) -> None:
    """Execute a function and return its result or error type."""
    with connection:
        try:
            result = operation(*connection.recv())
        except Exception as error:
            connection.send((False, type(error).__name__))
        else:
            connection.send((True, result))
