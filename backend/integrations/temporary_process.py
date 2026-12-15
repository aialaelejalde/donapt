"""Manage temporary processes and enforce execution time limits."""

import logging
import multiprocessing
import pickle
import socket
import sys
from collections.abc import Callable
from contextlib import ExitStack
from multiprocessing.connection import Connection
from time import monotonic
from typing import TypeVar

from backend.integrations.processing_interruption import check_cancelled


_T = TypeVar("_T")
_LOGGER = logging.getLogger(__name__)
_LENGTH_BYTES = 8


class WorkerError(RuntimeError):
    """Raised when a temporary process fails."""


class SafeWorkerError(RuntimeError):
    """Error with a message that can safely be shared between processes."""


def run_timed(operation: Callable[..., _T], timeout: float, *args) -> _T:
    """Run an operation in a separate process with a time limit."""
    check_cancelled()
    deadline = monotonic() + timeout
    parent, child = socket.socketpair()
    with parent, child, ExitStack() as startup:
        context = multiprocessing.get_context("spawn")
        if sys.platform == "win32":
            reader, writer = context.Pipe(duplex=False)
            startup.enter_context(reader)
            startup.enter_context(writer)
            process = context.Process(target=_windows_worker, args=(reader, _worker, operation, deadline))
        else:
            process = context.Process(target=_worker, args=(child, operation, deadline))
        try:
            _remaining(deadline)
            process.start()
            check_cancelled()
            _remaining(deadline)
            if sys.platform == "win32":
                reader.close()
                handle = child.share(process.pid)
                _remaining(deadline)
                writer.send_bytes(handle)
                writer.close()
            child.close()
            phase = "send"
            try:
                _send(parent, args, deadline)
                phase = "receive"
                data = _receive(parent, deadline)
                check_cancelled()
                phase = "deserialize"
                reply = _decode(data, deadline)
            except TimeoutError:
                raise TimeoutError("deadline exceeded") from None
            except (EOFError, OSError, pickle.UnpicklingError) as error:
                _LOGGER.warning("Worker reply failed: phase=%s error=%s exitcode=%s",
                                phase, type(error).__name__, process.exitcode)
                raise WorkerError("worker exited without a result") from None
            process.join(_remaining(deadline))
            check_cancelled()
            _remaining(deadline)
            if process.is_alive():
                raise TimeoutError("deadline exceeded")
            if process.exitcode:
                _LOGGER.warning("Worker exited after replying: exitcode=%s", process.exitcode)
                raise WorkerError("worker exited without a result")
            success, result = reply
            if not success:
                raise WorkerError(result)
            return result
        finally:
            startup.close()
            parent.close()
            child.close()
            if process.pid is not None:
                if process.is_alive():
                    process.kill()
                process.join()
            process.close()


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError("deadline exceeded")
    return seconds


def _send(connection: socket.socket, value: object, deadline: float) -> None:
    _remaining(deadline)
    data = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
    # Keep both directions open while the worker is running.
    connection.settimeout(_remaining(deadline))
    connection.sendall(len(data).to_bytes(_LENGTH_BYTES, "big"))
    connection.settimeout(_remaining(deadline))
    connection.sendall(data)
    _remaining(deadline)


def _receive(connection: socket.socket, deadline: float) -> bytearray:
    size = int.from_bytes(_read_exactly(connection, _LENGTH_BYTES, deadline), "big")
    return _read_exactly(connection, size, deadline)


def _read_exactly(connection: socket.socket, size: int, deadline: float) -> bytearray:
    data = bytearray()
    while len(data) < size:
        connection.settimeout(_remaining(deadline))
        chunk = connection.recv(min(65_536, size - len(data)))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return data


def _decode(data: bytearray, deadline: float):
    _remaining(deadline)
    value = pickle.loads(data)
    _remaining(deadline)
    return value


def _windows_worker(reader: Connection, worker: Callable, operation: Callable, deadline: float) -> None:
    """Set up communication between processes and run the operation on Windows."""
    with reader:
        if not reader.poll(_remaining(deadline)):
            return
        handle = reader.recv_bytes()
    with socket.fromshare(handle) as connection:
        worker(connection, operation, deadline)


def _worker(connection: socket.socket, operation: Callable, deadline: float) -> None:
    """Execute the operation and return its result or a safe error message."""
    with connection:
        phase = "receive"
        try:
            data = _receive(connection, deadline)
            phase = "deserialize"
            args = _decode(data, deadline)
            try:
                reply = True, operation(*args)
            except SafeWorkerError as error:
                reply = False, str(error)
            except Exception as error:
                reply = False, type(error).__name__
            phase = "send"
            _send(connection, reply, deadline)
        except (EOFError, OSError, pickle.PickleError) as error:
            _LOGGER.warning("Worker channel failed: phase=%s error=%s", phase, type(error).__name__)
            return
