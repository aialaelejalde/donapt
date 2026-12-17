"""Prevent network access during offline tests."""

import json
import os
import socket
from copy import deepcopy
from inspect import getsource
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

import pytest


class MemoryUsageStore:
    def __init__(self):
        self.records = {}
        self.lock = Lock()

    def transact(self, operation):
        with self.lock:
            tx = MemoryUsageStore()
            tx.records = deepcopy(self.records)
            result = operation(tx)
            self.records = tx.records
            return result

    def get(self, path):
        return deepcopy(self.records.get(path, {}))

    def put(self, path, values):
        self.records[path] = deepcopy(values)

    def expired(self, now):
        with self.lock:
            return [path for path, record in self.records.items()
                    if path.startswith("usage_reservations/") and record.get("expires", now + 1) <= now]


@pytest.fixture
def usage_store():
    return MemoryUsageStore()


def _blocked(*args, **kwargs):
    raise AssertionError("Python network access is disabled during offline tests.")


_DNS = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr")
_CONNECTIONS = ("connect_ex", "sendto")


def _local_pair_guards():
    """Allow communication between local processes while blocking external connections."""
    from contextvars import ContextVar

    creating_pair = ContextVar("creating_pair", default=False)
    original_connect, original_pair = socket.socket.connect, socket.socketpair

    def connect(sock, address):
        if (creating_pair.get() and sock.family == socket.AF_INET
                and isinstance(address, tuple) and address[0] == "127.0.0.1"):
            return original_connect(sock, address)
        return _blocked()

    def socketpair(*args, **kwargs):
        token = creating_pair.set(True)
        try:
            return original_pair(*args, **kwargs)
        finally:
            creating_pair.reset(token)

    return connect, socketpair


@pytest.fixture(scope="session", autouse=True)
def isolate_python_network(tmp_path_factory):
    """Block Python sockets in the test runner and fresh spawned interpreters."""
    startup = tmp_path_factory.mktemp("offline_startup")
    assignments = [*(f"socket.{name} = _blocked" for name in _DNS),
                   *(f"socket.socket.{name} = _blocked" for name in _CONNECTIONS)]
    (startup / "sitecustomize.py").write_text(
        "import socket\n\n" + getsource(_blocked) + "\n" + getsource(_local_pair_guards)
        + "\nsocket.socket.connect, socket.socketpair = _local_pair_guards()\n"
        + "\n".join(assignments) + "\n", encoding="utf-8",
    )
    with pytest.MonkeyPatch.context() as patch:
        connect, socketpair = _local_pair_guards()
        patch.setattr(socket.socket, "connect", connect)
        patch.setattr(socket, "socketpair", socketpair)
        for name in _DNS:
            patch.setattr(socket, name, _blocked)
        for name in _CONNECTIONS:
            patch.setattr(socket.socket, name, _blocked)
        paths = [str(startup), *filter(None, [os.environ.get("PYTHONPATH")])]
        patch.setenv("PYTHONPATH", os.pathsep.join(paths))
        patch.delenv("OPENAI_API_KEY", raising=False)
        patch.delenv("EXA_API_KEY", raising=False)
        yield


@pytest.fixture(autouse=True)
def process_test_pdfs(monkeypatch, request):
    """Process test PDFs directly without starting the PDF supervisor."""
    if "trusted_pdf_fixtures" in request.fixturenames:
        return
    from backend.integrations import pdf_isolation, pdf_worker

    def process(operation, pdf, metadata, deadline):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.pdf"
            path.write_bytes(pdf)
            return json.loads(json.dumps(pdf_worker.process(operation, path, metadata)))

    monkeypatch.setattr(pdf_isolation, "request", process)
