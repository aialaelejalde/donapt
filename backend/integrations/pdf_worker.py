"""Manage PDF worker processes, enforce resource limits and clean up after processing."""

import ctypes
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from time import monotonic, sleep

from backend.integrations.pdf_isolation import (
    HEADER_LIMIT, JSON_LIMIT, POLL_INTERVAL, STOP_TIMEOUT, chunks, encode_json, read_frame, valid_pages,
)
from backend.settings import PDF_EXTRACTION_TIMEOUT, TECHNICAL_TABLE_TIMEOUT, WEB_MAX_PDF_BYTES


MIB = 1024 * 1024
VOLUME_LIMIT = 128 * MIB
OPERATIONS = {"pages": PDF_EXTRACTION_TIMEOUT, "tables": TECHNICAL_TABLE_TIMEOUT}
_PROJECT = Path(__file__).resolve().parents[2]


def serve(listener_fd: int, ready_fd: int, owner_fd: int, volume: Path) -> None:
    """Check the security requirements and listen for PDF processing requests."""
    import resource

    prctl = ctypes.CDLL(None, use_errno=True).prctl
    if (os.getuid() == 0 or prctl(36, 1, 0, 0, 0)
            or prctl(4, 0, 0, 0, 0) or not _bounded_volume(volume)):
        raise RuntimeError("PDF isolation prerequisites unavailable")
    # Verify the interface before accepting work. Actual limits are set in each worker.
    for name in ("AS", "CPU", "NPROC", "NOFILE", "CORE", "FSIZE"):
        resource.getrlimit(getattr(resource, f"RLIMIT_{name}"))
    with socket.socket(fileno=listener_fd) as listener:
        listener.set_inheritable(False)
        os.write(ready_fd, b"1")
        os.close(ready_fd)
        try:
            while True:
                readable, _, _ = select.select([listener, owner_fd], [], [])
                if owner_fd in readable:
                    return
                channel, _ = listener.accept()
                with channel:
                    channel.settimeout(POLL_INTERVAL)
                    _handle(channel, volume)
        finally:
            os.close(owner_fd)


def _bounded_volume(volume: Path) -> bool:
    stats = os.statvfs(volume)
    return volume.is_mount() and 0 < stats.f_blocks * stats.f_frsize <= VOLUME_LIMIT


def _handle(channel: socket.socket, volume: Path) -> None:
    payload = None
    status = "failed"
    started = monotonic()
    deadline = started + PDF_EXTRACTION_TIMEOUT

    def check_deadline():
        if monotonic() >= deadline:
            raise TimeoutError

    with tempfile.TemporaryDirectory(dir=volume) as directory:
        folder = Path(directory)
        try:
            header = read_frame(channel, HEADER_LIMIT, check_deadline)
            operation, size, metadata = _validate_request(header)
            deadline = started + OPERATIONS[operation]
            with (folder / "input.pdf").open("xb") as file:
                for block in chunks(channel, size, check_deadline):
                    file.write(block)
            (folder / "input.json").write_bytes(encode_json(metadata, HEADER_LIMIT))
            payload = _execute(channel, folder, operation, deadline)
        except EOFError:
            status = "cancelled"
        except TimeoutError:
            status = "timeout"
        except (OSError, ValueError, RecursionError):
            pass
    if payload is None:
        payload = encode_json([status, None], JSON_LIMIT)
    with suppress(OSError):
        channel.settimeout(1)
        channel.sendall(len(payload).to_bytes(4, "big"))
        channel.sendall(payload)


def _validate_request(header):
    if not isinstance(header, list) or len(header) != 3:
        raise ValueError("Invalid PDF request")
    operation, size, metadata = header
    if (operation not in ("pages", "tables") or type(size) is not int
            or not 0 < size <= WEB_MAX_PDF_BYTES):
        raise ValueError("Invalid PDF request")
    if operation == "pages":
        if metadata is not None and not valid_pages(metadata):
            raise ValueError("Invalid saved PDF pages")
    elif (not isinstance(metadata, list) or len(metadata) != 2
          or not isinstance(metadata[0], str) or not metadata[0]
          or type(metadata[1]) is not int or not 0 < metadata[1] <= JSON_LIMIT):
        raise ValueError("Invalid PDF table metadata")
    return operation, size, metadata


def _execute(channel: socket.socket, folder: Path, operation: str, deadline: float) -> bytes:
    env = {"PATH": os.defpath, "PYTHONPATH": str(_PROJECT), "TMPDIR": str(folder),
           "HOME": str(folder), "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    worker = subprocess.Popen(
        [sys.executable, "-B", "-s", "-m", "backend.integrations.pdf_worker", "worker", operation],
        cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        output = bytearray()
        pipes = [channel, worker.stdout]
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            readable, _, _ = select.select(pipes, [], [], min(remaining, POLL_INTERVAL))
            if channel in readable:
                raise EOFError
            if worker.stdout in readable:
                block = os.read(worker.stdout.fileno(), min(65536, JSON_LIMIT + 1 - len(output)))
                if not block:
                    pipes.remove(worker.stdout)
                else:
                    output.extend(block)
                    if len(output) > JSON_LIMIT:
                        raise ValueError("PDF response too large")
            if worker.stdout not in pipes and worker.poll() is not None:
                if worker.returncode != 0 or not output:
                    raise ValueError("PDF worker failed")
                return bytes(output)
    finally:
        worker.stdout.close()
        _stop_tree(worker)


def _stop_tree(worker: subprocess.Popen) -> None:
    """Stop the PDF worker and all its child processes and wait for them to exit."""
    if worker.poll() is None:
        with suppress(ProcessLookupError):
            os.killpg(worker.pid, signal.SIGKILL)
    try:
        worker.wait(timeout=STOP_TIMEOUT / 2)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("PDF worker stop was not confirmed") from error
    deadline = monotonic() + STOP_TIMEOUT / 2
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    while monotonic() < deadline:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        for pid in children.read_text().split():
            with suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGKILL)
        sleep(0.02)
    raise RuntimeError("PDF worker stop was not confirmed")


def _limit_worker(operation: str) -> None:
    import resource

    if os.getuid() == 0:
        raise RuntimeError("PDF worker must not be root")
    limits = {"AS": (4096 if operation == "tables" else 512) * MIB, "CPU": 150,
              "NPROC": 64, "NOFILE": 64, "CORE": 0, "FSIZE": 64 * MIB}
    for name, value in limits.items():
        resource.setrlimit(getattr(resource, f"RLIMIT_{name}"), (value, value))


def process(operation: str, path: Path, metadata: object):
    """Extract PDF pages or reconstruct tables inside the isolated worker."""
    if operation == "pages":
        from backend.integrations.pdf_extraction import extract_pdf_pages

        return extract_pdf_pages(path.read_bytes(), saved_pages=metadata)

    from backend.technical_extraction.retrieval import _Document, _Page, _reconstruct_tables

    identifier, page_count = metadata
    original = _Document(identifier, tuple(_Page(i, "") for i in range(1, page_count + 1)))
    (enriched,), failed_pages = _reconstruct_tables((original,), (path,))
    return [[page.tables for page in enriched.pages], failed_pages]


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        serve(int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), Path(sys.argv[5]))
    else:
        operation = sys.argv[2]
        _limit_worker(operation)
        with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as result_pipe:
            os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
            metadata = json.loads(Path("input.json").read_bytes())
            result = process(operation, Path("input.pdf"), metadata)
            result_pipe.write(encode_json(["ok", result], JSON_LIMIT))
