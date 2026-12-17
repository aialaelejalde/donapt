"""Manage PDF processing requests and check the results returned by the isolated PDF supervisor."""

import json
import logging
import os
import shutil
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from time import monotonic, sleep

from backend.integrations.processing_interruption import OperationCancelled, check_cancelled
from backend.integrations.temporary_process import WorkerError
from backend.settings import PDF_EXTRACTION_TIMEOUT, WEB_MAX_PDF_BYTES


JSON_LIMIT = 4 * 1024 * 1024
HEADER_LIMIT = JSON_LIMIT + 1024
STOP_TIMEOUT = 5
POLL_INTERVAL = 0.1
SOCKET_ENV = "DONAPT_PDF_SOCKET"
OWNER_ENV = "DONAPT_PDF_OWNER_FD"
SUPERVISOR_ENV = "DONAPT_PDF_SUPERVISOR_PID"
_slot = Lock()
_unavailable = False
_LOGGER = logging.getLogger(__name__)


def close_supervisor() -> None:
    """Stop the PDF supervisor and remove its temporary directory after it exits."""
    global _unavailable
    fd = os.environ.pop(OWNER_ENV, None)
    if fd is None:
        return
    _unavailable = True
    os.close(int(fd))
    pid = int(os.environ.pop(SUPERVISOR_ENV))
    deadline = monotonic() + STOP_TIMEOUT
    while monotonic() < deadline:
        if os.waitpid(pid, os.WNOHANG)[0]:
            endpoint = Path(os.environ.pop(SOCKET_ENV))
            directory = endpoint.parent
            if (endpoint.name == "pdf.sock" and directory.parent == Path("/tmp")
                    and directory.name.startswith("donapt-") and directory.stat().st_uid == os.getuid()):
                shutil.rmtree(directory)
            return
        sleep(0.05)
    _LOGGER.error("PDF supervisor stop was not confirmed")


@contextmanager
def pdf_job(timeout: float) -> Iterator[float]:
    """Allow only one PDF job at a time. Start the time limit when the job begins."""
    check_cancelled()
    while not _slot.acquire(timeout=POLL_INTERVAL):
        check_cancelled()
    try:
        check_cancelled()
        yield monotonic() + timeout
    finally:
        _slot.release()


def extract_pages(pdf: bytes, *, saved_pages: list[dict] | None = None) -> list[dict]:
    with pdf_job(PDF_EXTRACTION_TIMEOUT) as deadline:
        pages = request("pages", pdf, saved_pages, deadline)
    if not valid_pages(pages):
        raise WorkerError("Invalid PDF extraction result")
    return pages


def reconstruct_tables(
    pdf: bytes, identifier: str, page_count: int, deadline: float,
) -> tuple[list, list[tuple[str, int]]]:
    result = request("tables", pdf, [identifier, page_count], deadline)
    if not isinstance(result, list) or len(result) != 2:
        raise WorkerError("Invalid PDF table result")
    tables, failed_pages = result
    if (not isinstance(tables, list) or len(tables) != page_count
            or not isinstance(failed_pages, list)
            or not all(isinstance(failure, list) and len(failure) == 2 and failure[0] == identifier
                       and type(failure[1]) is int and 1 <= failure[1] <= page_count
                       for failure in failed_pages)
            or not all(_valid_tables(page) for page in tables)):
        raise WorkerError("Invalid PDF table result")
    return tables, [(document_id, page) for document_id, page in failed_pages]


def request(operation: str, pdf: bytes, metadata: object, deadline: float):
    """Send a PDF to the supervisor and wait for the result and confirmation of cleanup."""
    global _unavailable
    path = os.environ.get(SOCKET_ENV)
    if not path or _unavailable or not hasattr(socket, "AF_UNIX"):
        raise WorkerError("PDF isolation unavailable")
    if len(pdf) > WEB_MAX_PDF_BYTES:
        raise WorkerError("PDF input too large")
    check_cancelled()
    if monotonic() >= deadline:
        raise TimeoutError("PDF processing timed out")
    header = encode_json([operation, len(pdf), metadata], HEADER_LIMIT)
    interruption = None
    stop_deadline = None

    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(POLL_INTERVAL)
        try:
            channel.connect(path)
        except OSError:
            _unavailable = True
            raise WorkerError("PDF isolation unavailable") from None

        def check():
            nonlocal interruption, stop_deadline
            if interruption is None:
                try:
                    check_cancelled()
                    if monotonic() >= deadline:
                        raise TimeoutError("PDF processing timed out")
                except (OperationCancelled, TimeoutError) as error:
                    interruption = error
                    stop_deadline = monotonic() + STOP_TIMEOUT
                    channel.shutdown(socket.SHUT_WR)
            if stop_deadline is not None and monotonic() >= stop_deadline:
                raise WorkerError("PDF worker stop was not confirmed")

        try:
            for part in (len(header).to_bytes(4, "big"), header, pdf):
                data = memoryview(part)
                while data:
                    check()
                    if interruption is not None:
                        break
                    try:
                        data = data[channel.send(data):]
                    except socket.timeout:
                        continue
            reply = read_frame(channel, JSON_LIMIT, check)
            status = reply[0] if isinstance(reply, list) and len(reply) == 2 else None
            if status not in ("ok", "failed", "timeout", "cancelled"):
                raise WorkerError("Invalid PDF worker reply")
        except (EOFError, OSError, ValueError, RecursionError, WorkerError):
            _unavailable = True
            raise WorkerError("PDF worker stop was not confirmed") from None

    if interruption is not None:
        raise interruption
    check_cancelled()
    if status == "timeout" or monotonic() >= deadline:
        raise TimeoutError("PDF processing timed out")
    if status != "ok":
        raise WorkerError("PDF processing failed")
    return reply[1]


def encode_json(value: object, limit: int) -> bytes:
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(data) > limit:
        raise ValueError("PDF message too large")
    return data


def chunks(channel: socket.socket, size: int, check):
    while size:
        check()
        try:
            block = channel.recv(min(size, 65536))
        except socket.timeout:
            continue
        if not block:
            raise EOFError
        size -= len(block)
        yield block


def read_frame(channel: socket.socket, limit: int, check):
    size = int.from_bytes(b"".join(chunks(channel, 4, check)), "big")
    if not 0 < size <= limit:
        raise ValueError("Invalid PDF message size")
    return json.loads(b"".join(chunks(channel, size, check)).decode("utf-8"))


def valid_pages(pages) -> bool:
    return isinstance(pages, list) and all(
        isinstance(record, dict)
        and record.keys() == {"page", "text", "origin", "error"}
        and type(record["page"]) is int and record["page"] == number
        and (record["text"] is None or isinstance(record["text"], str))
        and record["origin"] in (None, "native", "ocr")
        and record["error"] in (None, "page_extraction_failed", "page_render_failed", "ocr_timeout",
                                "ocr_document_timeout", "ocr_no_text", "ocr_failed", "ocr_unavailable")
        for number, record in enumerate(pages, 1)
    )


def _valid_tables(tables) -> bool:
    return isinstance(tables, list) and all(
        isinstance(table, list) and all(
            isinstance(row, list) and all(cell is None or isinstance(cell, str) for cell in row)
            for row in table
        ) for table in tables
    )
