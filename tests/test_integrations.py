"""Test external services, OCR, process execution and cancellation."""

import json
import multiprocessing
import os
import pickle
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import Mock

import pymupdf
import pytest
import requests
from urllib3.exceptions import ReadTimeoutError

from backend.document_search.download import download_pdf
from backend.integrations import exa, firestore, ocr, openai, pdf_extraction, pdf_isolation, pdf_worker, public_web
from backend.integrations import temporary_process
from backend.integrations.firestore import StoreUnavailable
from backend.integrations.pdf_extraction import extract_pdf_pages
from backend.integrations.processing_interruption import OperationCancelled, cancellation_scope
from backend.integrations.public_web import PublicHttpsAdapter, PublicWeb, UnsafeAddress
from backend.integrations.temporary_process import WorkerError
from backend.integrations.usage import AssessmentLimit, Usage, billable, new_reservation, usage_scope


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(
        public_web.socket, "getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, "", ("93.184.216.34", 443))],
    )
    return Mock(spec=requests.Session)


def reply(status, headers, body=b""):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response._content = body
    response._content_consumed = True
    return response


def test_web_reuses_redirect_result_without_reading_redirect_body(session):
    start = "https://publisher.example/start"
    target = "https://publisher.example/terms"
    redirect = reply(302, {"Location": "/terms#scope"})
    redirect.iter_content = Mock(side_effect=AssertionError("Redirect body must not be read"))
    send = session.get_adapter.return_value.send
    send.side_effect = [redirect, reply(200, {"Content-Type": "text/html"}, b"Terms")]
    web = PublicWeb(session, timeout=15)
    first = web.fetch(start)
    assert first.url == target and first.html == "Terms"
    assert web.fetch(target) == first
    assert web.fetch(start) == first
    assert [call.args[0].url for call in send.call_args_list] == [start, target]
    assert all(call.kwargs["stream"] for call in send.call_args_list)
    redirect.iter_content.assert_not_called()


@pytest.mark.parametrize(("status", "declared_type", "content_type", "error"), [
    (200, "Application/PDF; version=1.7", "application/pdf", "unsupported_content_type"),
    (200, "application/octet-stream", "application/octet-stream", "unsupported_content_type"),
    (200, None, None, "unsupported_content_type"),
    (403, "application/pdf", "application/pdf", "http_403"),
])
def test_html_only_reports_final_type_without_reading_non_html_body(
    session, status, declared_type, content_type, error
):
    start = "https://publisher.example/download"
    target = "https://publisher.example/opaque"
    headers = {"Content-Type": declared_type} if declared_type else {}
    final = reply(status, headers)
    final.iter_content = Mock(side_effect=AssertionError("Non-HTML body must not be read"))
    send = session.get_adapter.return_value.send
    send.side_effect = [reply(302, {"Location": "/opaque"}), final]

    result = PublicWeb(session, timeout=15, html_only=True).fetch(start)

    assert result == public_web.PageResponse(target, error=error, content_type=content_type)
    assert [call.args[0].url for call in send.call_args_list] == [start, target]
    final.iter_content.assert_not_called()


def test_html_only_accepts_html_and_xhtml(session):
    send = session.get_adapter.return_value.send
    web = PublicWeb(session, timeout=15, html_only=True)

    for path, content_type in (("html", "text/html"), ("xhtml", "application/xhtml+xml")):
        send.return_value = reply(200, {"Content-Type": f"{content_type}; charset=utf-8"}, b"Page")
        page = web.fetch(f"https://publisher.example/{path}")
        assert page.html == "Page" and page.content_type == content_type


def test_web_cache_reuses_results_only_within_one_evaluation(session):
    page = "https://publisher.example/terms"
    failed = "https://publisher.example/unavailable"
    send = session.get_adapter.return_value.send
    send.side_effect = [
        reply(200, {"Content-Type": "text/html"}, b"Terms"),
        requests.Timeout(),
        reply(200, {"Content-Type": "text/html"}, b"New terms"),
        reply(200, {"Content-Type": "text/html"}, b"Recovered"),
    ]

    with public_web.cache_web_requests():
        discovery = PublicWeb(session, timeout=15, html_only=True)
        legal = PublicWeb(session, timeout=15, blocked_url="https://publisher.example/manual.pdf")
        assert discovery.fetch(page).html == legal.fetch(page).html == "Terms"
        assert legal.fetch(failed).error == discovery.fetch(failed).error == "request_timeout"
        assert send.call_count == 2
    with public_web.cache_web_requests():
        discovery = PublicWeb(session, timeout=15, html_only=True)
        assert discovery.fetch(page).html == "New terms"
        assert discovery.fetch(failed).html == "Recovered"


def test_web_cache_keeps_blocked_pdf_hidden_after_redirect(download_send):
    alias = "https://publisher.example/notice"
    pdf_url = "https://publisher.example/manual.pdf"
    pdf_headers = {"Content-Type": "application/pdf"}
    header_only = reply(200, pdf_headers)
    header_only.iter_content = Mock(side_effect=AssertionError("PDF body must not be read"))
    download_send.side_effect = [
        reply(302, {"Location": pdf_url}), header_only,
        reply(200, pdf_headers, b"%PDF-1.7 legal source"),
        reply(200, pdf_headers, b"%PDF-1.7 downloaded"),
    ]

    with public_web.cache_web_requests():
        with public_web.open_public_web(timeout=15, html_only=True) as discovery:
            assert discovery.fetch(alias).content_type == "application/pdf"
        with public_web.open_public_web(timeout=15, blocked_url=pdf_url) as blocked:
            assert blocked.fetch(alias).error == "blocked_url"
        with public_web.open_public_web(timeout=15, blocked_url=alias) as legal:
            assert legal.fetch(pdf_url).pdf == b"%PDF-1.7 legal source"
        with public_web.open_public_web(timeout=15, blocked_url=pdf_url) as blocked:
            assert blocked.fetch(pdf_url).error == "blocked_url"
        assert download_pdf(pdf_url).pdf == b"%PDF-1.7 downloaded"

    assert [request.args[0].url for request in download_send.call_args_list] == [
        alias, pdf_url, pdf_url, pdf_url,
    ]
    header_only.iter_content.assert_not_called()


def test_html_only_rejects_pdf_cached_by_legal_review(download_send):
    pdf_url = "https://publisher.example/legal.pdf"
    download_send.return_value = reply(200, {"Content-Type": "application/pdf"}, b"%PDF-1.7")

    with public_web.cache_web_requests():
        with public_web.open_public_web(timeout=15, blocked_url="https://publisher.example/manual.pdf") as legal:
            assert legal.fetch(pdf_url).pdf
        with public_web.open_public_web(timeout=15, html_only=True) as discovery:
            assert discovery.fetch(pdf_url) == public_web.PageResponse(
                pdf_url, error="unsupported_content_type", content_type="application/pdf"
            )
    download_send.assert_called_once()


@pytest.mark.parametrize("url", [
    "http://publisher.example",
    "https://user@publisher.example",
    "https://publisher.example:80",
    "https://publisher.example\\@other.example",
    "https://publisher.example\n",
    "https://publisher.example:bad",
    "file:///etc/passwd",
])
def test_web_rejects_unsafe_urls_before_sending(session, url):
    assert PublicWeb(session, timeout=15).fetch(url).error == "unsupported_address"
    session.get_adapter.assert_not_called()


@pytest.mark.parametrize(("destination", "error"), [
    ("http://publisher.example/terms", "unsupported_address"),
    ("/manual.pdf", "blocked_url"),
])
def test_web_rejects_unsafe_or_blocked_redirects(session, destination, error):
    start = "https://publisher.example/download"
    send = session.get_adapter.return_value.send
    send.return_value = reply(302, {"Location": destination})

    web = PublicWeb(session, timeout=15, blocked_url="https://publisher.example/manual.pdf")

    assert web.fetch(start).error == error
    assert [call.args[0].url for call in send.call_args_list] == [start]


def test_web_stops_before_sending_past_redirect_limit(session, monkeypatch):
    monkeypatch.setattr(public_web, "WEB_MAX_REDIRECTS", 1)
    send = session.get_adapter.return_value.send
    send.side_effect = [
        reply(302, {"Location": "/second"}),
        reply(302, {"Location": "/not-requested"}),
    ]

    result = PublicWeb(session, timeout=15).fetch("https://publisher.example/first")

    assert result.error == "redirect_limit"
    assert [call.args[0].url for call in send.call_args_list] == [
        "https://publisher.example/first", "https://publisher.example/second"
    ]


def test_https_adapter_pins_ip_and_preserves_tls_hostname(session):
    request = requests.Request("GET", "https://publisher.example/terms").prepare()
    host, tls = PublicHttpsAdapter().build_connection_pool_key_attributes(request, True)
    assert host["host"] == "93.184.216.34"
    assert tls["server_hostname"] == tls["assert_hostname"] == "publisher.example"
    assert request.headers["Host"] == "publisher.example"


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.1.2.3", "169.254.169.254", "100.64.0.1", "224.0.0.1",
    "::1", "fe80::1", "fec0::1", "::ffff:127.0.0.1", "64:ff9b::a00:1",
    "2002:7f00:1::", "ff02::1",
])
def test_https_adapter_rejects_dns_answers_with_unsafe_ips(monkeypatch, address):
    monkeypatch.setattr(public_web.socket, "getaddrinfo", lambda *a, **k: [
        (0, 0, 0, "", ("93.184.216.34", 443)), (0, 0, 0, "", (address, 443))
    ])
    adapter = PublicHttpsAdapter()
    with pytest.raises(UnsafeAddress):
        adapter.build_connection_pool_key_attributes(requests.Request("GET", "https://publisher.example").prepare(), True)


def test_https_adapter_rejects_requests_without_tls_verification():
    with pytest.raises(UnsafeAddress):
        PublicHttpsAdapter().build_connection_pool_key_attributes(requests.Request("GET", "https://publisher.example").prepare(), False)


@pytest.mark.parametrize("url", ["https://publisher.example/manual.pdf?download=1", "https://publisher.example/%6danual.pdf", "https://publisher.example./manual.pdf", "https://publisher.example/a/../manual.pdf"])
def test_web_blocks_variants_of_manual_url_before_sending(session, url):
    web = PublicWeb(session, timeout=15, blocked_url="https://publisher.example/manual.pdf")
    assert web.fetch(url).error == "blocked_url"
    session.get_adapter.assert_not_called()


@pytest.mark.parametrize(("headers", "body", "reason", "html_only"), [
    ({"Content-Type": "application/octet-stream"}, b"test", "unsupported_content_type", False),
    ({"Content-Type": "text/html"}, b"long body", "content_limit", False),
    ({"Content-Type": "text/html"}, b"long body", "content_limit", True),
    ({"Content-Type": "application/pdf"}, b"%PDF-more", "content_limit", False),
    ({"Content-Type": "text/html", "Content-Length": "20"}, b"a", "content_limit", False),
    ({"Content-Type": "text/html", "Content-Encoding": "gzip"}, b"compressed", "unsupported_content_encoding", False),
])
def test_web_rejects_unsupported_or_oversized_content(session, monkeypatch, headers, body, reason, html_only):
    monkeypatch.setattr(public_web, "WEB_MAX_HTML_BYTES", 4)
    monkeypatch.setattr(public_web, "WEB_MAX_PDF_BYTES", 4)
    session.get_adapter.return_value.send.return_value = reply(200, headers, body)
    result = PublicWeb(session, timeout=15, html_only=html_only).fetch("https://publisher.example/notice")
    assert result.error == reason
    assert result.html is None and result.pdf is None


@pytest.fixture
def download_send(session, monkeypatch):
    @contextmanager
    def open_session():
        yield session

    monkeypatch.setattr(public_web.requests, "Session", open_session)
    return session.get_adapter.return_value.send


def test_download_returns_unparsed_pdf_and_prepared_url(download_send):
    url = "https://publisher.example/manual.pdf"
    pdf = b"%PDF-1.7\ntruncated"
    download_send.return_value = reply(200, {"Content-Type": "application/pdf"}, pdf)

    result = download_pdf("https://publisher.example/manu%61l.pdf")

    assert result.error is None
    assert result.url == url
    assert result.pdf == pdf
    download_send.assert_called_once()
    assert download_send.call_args.args[0].url == url


def test_download_rejects_redirect_without_following_it(download_send):
    url = "https://publisher.example/download"
    redirect = reply(302, {"Location": "https://cdn.example/manual.pdf"})
    redirect.iter_content = Mock(side_effect=AssertionError("Redirect body must not be read"))
    download_send.return_value = redirect

    result = download_pdf(url)

    assert result.error == "redirect_not_followed"
    assert result.url == url
    assert result.pdf is None
    download_send.assert_called_once()
    redirect.iter_content.assert_not_called()


@pytest.mark.parametrize(("status", "media_type", "body", "error"), [
    pytest.param(503, "text/html", b"Unavailable", "http_503", id="http-error"),
    pytest.param(200, "text/html", b"<p>Not a PDF</p>", "expected_pdf", id="html-response"),
    pytest.param(200, "application/pdf", b"", "expected_pdf", id="empty-pdf"),
])
def test_download_rejects_invalid_pdf_responses_without_retry(download_send, status, media_type, body, error):
    download_send.return_value = reply(status, {"Content-Type": media_type}, body)

    result = download_pdf("https://publisher.example/manual.pdf")

    assert result.error == error
    assert result.pdf is None
    download_send.assert_called_once()


@pytest.mark.parametrize("redirect", [False, True])
def test_web_stops_reading_when_deadline_expires(session, monkeypatch, redirect):
    now = 0
    send = session.get_adapter.return_value.send

    def chunks(*args, **kwargs):
        nonlocal now
        now = 16
        if redirect:
            raise ReadTimeoutError(None, "/terms", "Read timed out")
        yield b"text"

    def respond(request, **kwargs):
        nonlocal now
        if request.url.endswith("/first"):
            now = 10
            return reply(302, {"Location": "/terms"})
        response = reply(200, {"Content-Type": "text/html"})
        response._content_consumed = False
        response.raw = Mock()
        response.raw.stream.side_effect = chunks
        return response

    monkeypatch.setattr(public_web, "monotonic", lambda: now)
    send.side_effect = respond
    start = "first" if redirect else "terms"
    with public_web.cache_web_requests():
        web = PublicWeb(session, timeout=15, html_only=True)
        assert web.fetch(f"https://publisher.example/{start}").error == "request_timeout"
        assert [call.kwargs["timeout"] for call in send.call_args_list] == ([15, 5] if redirect else [15])

        # A fresh request must not reuse the previous request's expired budget.
        send.side_effect = None
        send.return_value = reply(200, {"Content-Type": "text/html"}, b"Terms")
        assert web.fetch("https://publisher.example/terms").html == "Terms"
        assert send.call_args.kwargs["timeout"] == 15


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    adapter = Mock()
    monkeypatch.setattr(openai.requests.adapters, "HTTPAdapter", lambda **kwargs: adapter)
    return adapter


def test_openai_sends_generation_with_secure_options(api):
    api.send.return_value = reply(200, {"Content-Type": "application/json"}, b'{"status":"completed"}')
    assert openai.create_response({"model": "test", "store": True, "stream": True}) == {"status": "completed"}
    request = api.send.call_args.args[0]
    assert request.url == openai.OPENAI_URL
    assert request.headers["Authorization"] == "Bearer test-key"
    assert json.loads(request.body) == {"model": "test", "store": False, "stream": False}
    assert api.send.call_args.kwargs["stream"] is True
    assert api.send.call_args.kwargs["verify"] is True
    assert api.send.call_args.kwargs["proxies"] == {}
    assert api.send.call_args.kwargs["timeout"] == (10, 120)


@pytest.fixture
def count_transport(monkeypatch, api):
    timed = Mock(side_effect=lambda operation, timeout, *args: operation(*args))
    monkeypatch.setattr(openai, "run_timed", timed)
    return timed, api


def test_openai_count_keeps_allowed_fields_without_changing_request(count_transport):
    timed, api = count_transport
    inputs = {
        "model": "gpt-6-luna", "instructions": "Read the authorized manual.",
        "input": '{"pages": [{"page": 1, "text": "Manual"}]}',
        "reasoning": {"effort": "medium"}, "truncation": "disabled",
        "text": {"format": {"type": "json_schema", "schema": {"type": "object"}}},
        "tools": [], "parallel_tool_calls": False, "previous_response_id": None,
    }
    api.send.return_value = reply(200, {"Content-Type": "application/json"}, b'{"input_tokens":43}')

    generation_only = {"max_output_tokens": 8_000, "store": False, "stream": False,
                       "include": ["reasoning.encrypted_content"], "metadata": {"test": "value"}}
    generation = inputs | generation_only
    original = json.dumps(generation)
    assert openai.count_input_tokens(generation) == 43
    assert json.dumps(generation) == original

    timed.assert_called_once()
    assert timed.call_args.args[1] == 15
    api.send.assert_called_once()
    request = api.send.call_args.args[0]
    assert (request.method, request.url) == ("POST", "https://api.openai.com/v1/responses/input_tokens")
    assert json.loads(request.body) == inputs
    assert api.send.call_args.kwargs["timeout"] == (10, 15)
    api.close.assert_called_once()
    assert openai.create_response({}, 180) == {"input_tokens": 43}
    assert api.send.call_args.kwargs["timeout"] == (10, 180)


def test_openai_count_logs_successes_and_unavailable_counts(count_transport, caplog):
    _, api = count_transport
    api.send.side_effect = [
        reply(200, {"Content-Type": "application/json"}, b'{"input_tokens":51000}'),
        reply(200, {"Content-Type": "application/json"}, b'{"input_tokens":49000}'),
        requests.ConnectionError("private text"),
    ]
    with caplog.at_level("INFO", logger=openai.__name__):
        for expected in (51_000, 49_000):
            assert openai.count_input_tokens({"input": "private text"}) == expected
        with pytest.raises(RuntimeError):
            openai.count_input_tokens({"input": "private text"})
    assert [record.getMessage().split("input tokens=")[1] for record in caplog.records] == [
        "51000", "49000", "None",
    ]
    assert "private text" not in caplog.text


@pytest.mark.parametrize("body", [{}, {"input_tokens": True}, {"input_tokens": -1}, {"input_tokens": "43"}])
def test_openai_count_rejects_invalid_token_counts_without_retry(count_transport, body):
    timed, api = count_transport
    api.send.return_value = reply(200, {"Content-Type": "application/json"}, json.dumps(body).encode())
    with pytest.raises(RuntimeError, match="invalid input token count"):
        openai.count_input_tokens({})
    timed.assert_called_once()
    api.send.assert_called_once()


def test_openai_count_does_not_retry_connection_failure(count_transport):
    timed, api = count_transport
    api.send.side_effect = requests.ConnectionError("hidden")
    with pytest.raises(RuntimeError, match="OpenAI request failed"):
        openai.count_input_tokens({"input": "Authorized text."})
    timed.assert_called_once()
    api.send.assert_called_once()
    api.close.assert_called_once()


def _blocked_token_count(url, payload, timeout):
    Path(payload["input"]).write_text(str(os.getpid()), encoding="ascii")
    sleep(120)


def _check_child_network_guard():
    with socket.socket() as connection:
        for operation, args in (
            (socket.getaddrinfo, ("127.0.0.1", 1)), (connection.connect, (("127.0.0.1", 1),)),
            (connection.connect, (("203.0.113.1", -1),)),
            (connection.connect_ex, (("203.0.113.1", -1),)),
        ):
            with pytest.raises(AssertionError, match="network access is disabled"):
                operation(*args)
    left, right = socket.socketpair()
    with left, right:
        left.sendall(b"local")
        assert right.recv(5) == b"local"
    assert "OPENAI_API_KEY" not in os.environ
    assert "EXA_API_KEY" not in os.environ


def test_offline_guard_blocks_network_in_parent_and_worker():
    _check_child_network_guard()
    assert temporary_process.run_timed(_check_child_network_guard, 5) is None


def _exit_without_reply():
    os._exit(7)


def test_worker_leaves_no_child_after_exit_without_reply():
    children = set(multiprocessing.active_children())
    with pytest.raises(temporary_process.WorkerError):
        temporary_process.run_timed(_exit_without_reply, 5)
    assert set(multiprocessing.active_children()) == children


@pytest.mark.parametrize("fail", [False, True])
def test_worker_closes_resources_when_start_fails_or_expires(monkeypatch, fail):
    context = multiprocessing.get_context("spawn")
    children = set(multiprocessing.active_children())
    sockets = socket.socketpair()
    create_process = context.Process
    process = create_process(target=len, args=([],))
    start = type(process).start

    def start_worker(instance):
        if fail:
            raise OSError("start failed")
        start(instance)
        sleep(0.1)

    monkeypatch.setattr(type(process), "start", start_worker)
    monkeypatch.setattr(temporary_process.multiprocessing, "get_context", lambda _: context)
    monkeypatch.setattr(temporary_process.socket, "socketpair", lambda: sockets)
    monkeypatch.setattr(context, "Process", lambda **kwargs: process)

    with pytest.raises(OSError if fail else TimeoutError):
        temporary_process.run_timed(len, 0.05, [])
    assert all(connection.fileno() == -1 for connection in sockets)
    assert set(multiprocessing.active_children()) == children


def _hold_socket_without_reading(connection, operation, deadline):
    with connection:
        sleep(120)


@pytest.mark.parametrize("interrupted", [False, True])
def test_worker_cleans_up_when_send_times_out_or_is_interrupted(monkeypatch, interrupted):
    children = set(multiprocessing.active_children())
    threads = set(threading.enumerate())
    parent, child = socket.socketpair()
    parent.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    child.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    pending = False

    def interrupt_when_pending(data):
        nonlocal pending
        if len(data) == temporary_process._LENGTH_BYTES:
            parent.sendall(data)
            return
        written = parent.send(memoryview(data)[:4096])
        assert 0 < written < len(data)
        pending = True
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        endpoint = Mock(wraps=parent) if interrupted else parent
        if interrupted:
            endpoint.sendall.side_effect = interrupt_when_pending
            endpoint.__enter__ = Mock(return_value=endpoint)
            endpoint.__exit__ = Mock(side_effect=lambda *_: parent.close())
        patch.setattr(temporary_process.socket, "socketpair", lambda: (endpoint, child))
        patch.setattr(temporary_process, "_worker", _hold_socket_without_reading)
        started = monotonic()
        with pytest.raises(KeyboardInterrupt if interrupted else TimeoutError):
            temporary_process.run_timed(len, 1, bytes(4 * 1024 * 1024))
        assert monotonic() - started < 5
    assert pending == interrupted
    assert parent.fileno() == child.fileno() == -1
    assert set(threading.enumerate()) == threads
    assert set(multiprocessing.active_children()) == children
    assert temporary_process.run_timed(len, 5, b"new channel") == 11


def _leave_partial_reply(connection, operation, deadline):
    with connection:
        temporary_process._receive(connection, deadline)
        connection.sendall((131_072).to_bytes(temporary_process._LENGTH_BYTES, "big"))
        connection.sendall(b"x" * 65_536)
        sleep(120)


def test_worker_cleans_up_when_partial_reply_times_out(monkeypatch):
    children = set(multiprocessing.active_children())
    with monkeypatch.context() as patch:
        patch.setattr(temporary_process, "_worker", _leave_partial_reply)
        started = monotonic()
        with pytest.raises(TimeoutError):
            temporary_process.run_timed(len, 1, b"input")
        assert monotonic() - started < 5
    assert set(multiprocessing.active_children()) == children
    size = 4 * 1024 * 1024
    assert temporary_process.run_timed(bytes, 5, size) == bytes(size)


@pytest.mark.parametrize("data", [b"\x00", (10).to_bytes(8, "big") + b"short"])
def test_worker_rejects_truncated_message_when_channel_closes(data):
    reader, writer = socket.socketpair()
    with reader, writer:
        writer.sendall(data)
        writer.close()
        with pytest.raises(EOFError):
            temporary_process._receive(reader, monotonic() + 5)


def _delayed_reply(delay, size):
    sleep(delay)
    return bytes(size)


@pytest.mark.skipif(os.name != "nt", reason="Windows loopback TCP half-close regression")
def test_worker_returns_large_reply_after_windows_half_close_limit():
    children = set(multiprocessing.active_children())
    size = 1024 * 1024
    result = temporary_process.run_timed(_delayed_reply, 180, 125, size)
    assert result == bytes(size)
    assert set(multiprocessing.active_children()) == children


def _raise_worker_error(safe):
    if safe:
        raise temporary_process.SafeWorkerError("OpenAI API returned HTTP 429.")
    raise RuntimeError("private-document-and-key")


@pytest.mark.parametrize(("safe", "message"), [(True, "HTTP 429"), (False, "^RuntimeError$")])
def test_worker_shares_only_safe_error_messages(safe, message):
    with pytest.raises(temporary_process.WorkerError, match=message):
        temporary_process.run_timed(_raise_worker_error, 5, safe)


@pytest.mark.parametrize(("function", "phase", "error_type"), [
    ("_send", "send", OSError),
    ("_receive", "receive", OSError),
    ("_decode", "deserialize", pickle.UnpicklingError),
])
def test_worker_parent_logs_channel_failure_without_private_data(monkeypatch, caplog, function, phase, error_type):
    children = set(multiprocessing.active_children())
    failure = Mock(side_effect=error_type("private-document-and-key"))
    monkeypatch.setattr(temporary_process, function, failure)
    with pytest.raises(temporary_process.WorkerError, match="^worker exited without a result$"):
        temporary_process.run_timed(len, 5, b"private-document-and-key")

    assert f"phase={phase} error={error_type.__name__} exitcode=" in caplog.text
    assert "private-document-and-key" not in caplog.text
    failure.assert_called_once()
    assert set(multiprocessing.active_children()) == children


def _reply_before_unsuccessful_exit(connection, operation, deadline):
    with connection:
        temporary_process._receive(connection, deadline)
        temporary_process._send(connection, (True, 1), deadline)
    raise SystemExit(7)


def test_worker_parent_rejects_reply_after_unsuccessful_exit(monkeypatch, caplog):
    monkeypatch.setattr(temporary_process, "_worker", _reply_before_unsuccessful_exit)
    with pytest.raises(temporary_process.WorkerError, match="^worker exited without a result$"):
        temporary_process.run_timed(len, 5, b"data")
    assert "exitcode=7" in caplog.text


def test_worker_logs_reply_send_failure_without_private_data(monkeypatch, caplog):
    monkeypatch.setattr(temporary_process, "_receive", Mock(return_value=bytearray(pickle.dumps((b"data",)))))
    monkeypatch.setattr(temporary_process, "_send", Mock(side_effect=OSError("private-document-and-key")))

    connection, peer = socket.socketpair()
    with connection, peer:
        temporary_process._worker(connection, len, monotonic() + 5)

    assert "phase=send error=OSError" in caplog.text
    assert "private-document-and-key" not in caplog.text


def test_openai_count_stops_worker_when_deadline_expires(tmp_path, monkeypatch):
    pid_file = tmp_path / "count_pid"
    monkeypatch.setattr(openai, "_post", _blocked_token_count)
    monkeypatch.setattr(openai, "OPENAI_TOKEN_COUNT_TIMEOUT", 3)
    started = monotonic()

    with pytest.raises(RuntimeError, match="input token count timed out"):
        openai.count_input_tokens({"input": str(pid_file)})

    assert monotonic() - started < 6
    assert int(pid_file.read_text(encoding="ascii")) not in {child.pid for child in multiprocessing.active_children()}


def test_openai_rejects_missing_key_before_sending(monkeypatch, api):
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(ValueError, match="not configured"):
        openai.create_response({})
    api.send.assert_not_called()


@pytest.mark.parametrize("status", [302, 429])
def test_openai_leaves_error_and_redirect_bodies_unread(api, status):
    response = reply(status, {"Location": "https://other.example"}, b"secret")
    response.iter_content = Mock(side_effect=AssertionError("Body must not be read"))
    api.send.return_value = response
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        openai.create_response({})
    response.iter_content.assert_not_called()
    assert api.send.call_count == 1


@pytest.mark.parametrize("body,headers", [
    (b"not json", {"Content-Type": "application/json"}),
    (b"[]", {"Content-Type": "application/json"}),
    (b"{}", {"Content-Type": "text/html"}),
    (b"{}", {"Content-Type": "application/json", "Content-Encoding": "gzip"}),
])
def test_openai_rejects_invalid_response_body_or_headers(api, body, headers):
    api.send.return_value = reply(200, headers, body)
    with pytest.raises(RuntimeError):
        openai.create_response({})


def test_openai_hides_private_details_of_transport_failure(api):
    api.send.side_effect = requests.ConnectionError("test-key")
    with pytest.raises(RuntimeError, match="OpenAI request failed") as error:
        openai.create_response({})
    assert "test-key" not in str(error.value)
    assert api.send.call_count == 1


def test_openai_rejects_response_when_headers_arrive_after_deadline(api, monkeypatch):
    times = iter([0, openai.OPENAI_REQUEST_TIMEOUT + 1])
    monkeypatch.setattr(openai, "monotonic", lambda: next(times))
    api.send.return_value = reply(200, {"Content-Type": "application/json"}, b"{}")
    with pytest.raises(RuntimeError, match="timed out"):
        openai.create_response({})


@pytest.mark.parametrize("declared_length", [None, "10"])
def test_openai_rejects_oversized_body_or_declared_length(api, monkeypatch, declared_length):
    monkeypatch.setattr(openai, "OPENAI_MAX_RESPONSE_BYTES", 4)
    headers = {"Content-Type": "application/json"}
    if declared_length is not None:
        headers["Content-Length"] = declared_length
    response = reply(200, headers, b'{"result":true}')
    if declared_length is not None:
        response.iter_content = Mock(side_effect=AssertionError("Oversized body must not be read"))
    api.send.return_value = response
    with pytest.raises(RuntimeError, match="too large"):
        openai.create_response({})


@pytest.fixture
def exa_api(monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "test-exa-key")
    adapter_factory = Mock()
    monkeypatch.setattr(exa.requests.adapters, "HTTPAdapter", adapter_factory)
    return adapter_factory


@pytest.mark.parametrize("results", [
    [],
    [
        {"url": "http://publisher.example/z", "title": "Z"},
        {"url": "https://youtube.com/a", "title": "A"},
        {"url": "http://publisher.example/z"},
    ],
])
def test_exa_sends_one_lite_search_and_preserves_results(exa_api, results):
    send = exa_api.return_value.send
    send.return_value = reply(
        200, {"Content-Type": "application/json"}, json.dumps({"results": results}).encode()
    )
    query = "Acme X100 service manual PDF"

    assert exa.search_exa(query) == results

    exa_api.assert_called_once_with(max_retries=0)
    send.assert_called_once()
    request = send.call_args.args[0]
    assert (request.method, request.url) == ("POST", "https://api.exa.ai/search")
    assert request.headers["x-api-key"] == "test-exa-key"
    assert json.loads(request.body) == {"query": query, "type": "lite", "numResults": 10}
    assert send.call_args.kwargs["verify"] is True
    assert send.call_args.kwargs["proxies"] == {}


@pytest.mark.parametrize("status,body,error", [
    (302, b"", "HTTP 302"),
    (429, b"", "HTTP 429"),
    (200, b"not-json", "invalid response"),
    (200, b"{}", "invalid search results"),
    (200, b'{"results":[{}]}', "invalid search results"),
])
def test_exa_rejects_http_errors_or_invalid_results_without_retry(exa_api, status, body, error):
    send = exa_api.return_value.send
    send.return_value = reply(status, {"Location": "https://other.example/"}, body)

    with pytest.raises(RuntimeError, match=error):
        exa.search_exa("query")

    send.assert_called_once()


def test_exa_keeps_only_the_first_ten_results(exa_api):
    results = [{"url": f"https://publisher.example/{index}"} for index in range(10)]
    exa_api.return_value.send.return_value = reply(
        200, {}, json.dumps({"results": [*results, {}]}).encode()
    )
    assert exa.search_exa("query") == results


def test_exa_rejects_oversized_body_despite_small_content_length(exa_api):
    response = reply(200, {"Content-Length": "10"})
    response.iter_content = Mock(return_value=iter([b" " * (64 * 1024), b" "]))
    exa_api.return_value.send.return_value = response
    with pytest.raises(RuntimeError, match="too large"):
        exa.search_exa("query")


def test_exa_reports_timeout_without_retry_or_credential_leak(exa_api):
    send = exa_api.return_value.send
    send.side_effect = requests.Timeout("test-exa-key")

    with pytest.raises(RuntimeError, match="Exa request failed") as error:
        exa.search_exa("query")

    assert "test-exa-key" not in str(error.value)
    send.assert_called_once()


@pytest.mark.parametrize("expires_at_headers", [False, True])
def test_exa_rejects_response_when_send_or_read_expires(monkeypatch, exa_api, expires_at_headers):
    send = exa_api.return_value.send
    response = reply(200, {})
    response.iter_content = Mock(return_value=iter([b'{"results":', b'[]}']))
    send.return_value = response
    limit = exa.WEB_REQUEST_TIMEOUT
    times = [0, limit] if expires_at_headers else [0, limit - 2, limit - 1, limit]
    monkeypatch.setattr(exa, "monotonic", Mock(side_effect=times))

    with pytest.raises(RuntimeError, match="Exa response timed out"):
        exa.search_exa("query")

    send.assert_called_once()
    if expires_at_headers:
        response.iter_content.assert_not_called()


def test_exa_closes_response_and_adapter_when_cancelled(exa_api):
    cancelled = False

    def chunks():
        nonlocal cancelled
        cancelled = True
        yield b'{"results":[]}'
        pytest.fail("The response was read after cancellation.")

    response = reply(200, {})
    response.iter_content = Mock(side_effect=lambda **_: chunks())
    response.close = Mock()
    exa_api.return_value.send.return_value = response
    with cancellation_scope(lambda: cancelled), pytest.raises(OperationCancelled):
        exa.search_exa("query")
    response.close.assert_called_once()
    exa_api.return_value.close.assert_called_once()


def test_exa_rejects_missing_key_before_sending(monkeypatch, exa_api):
    monkeypatch.delenv("EXA_API_KEY")

    with pytest.raises(ValueError, match="EXA_API_KEY is not configured"):
        exa.search_exa("query")

    exa_api.assert_not_called()


def test_pdf_extraction_rejects_other_formats_even_if_pymupdf_can_open_them():
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><text x="15" y="40">Text</text></svg>'
    with pytest.raises(ValueError, match="Expected a PDF"):
        extract_pdf_pages(svg)


def test_uses_ocr_for_images_and_corrupt_native_text_but_not_blank_pages(monkeypatch):
    with pymupdf.open() as document:
        for _ in range(5):
            document.new_page(width=200, height=200)
        document[0].draw_rect((20, 20, 80, 80), fill=(0, 0, 0))
        document[2].draw_rect((20, 20, 80, 80), fill=(0, 0, 0))
        pdf = document.tobytes()

    texts = ["Native text.", "", "", "X" * 95 + "\ufffd" * 5, "X" * 94 + "\ufffd" * 6]
    monkeypatch.setattr(pymupdf.Page, "get_text", lambda page, *args, **kwargs: texts[page.number])
    get_pixmap = pymupdf.Page.get_pixmap
    renders = []

    def render(page, **kwargs):
        renders.append(page.number)
        return get_pixmap(page, **kwargs)

    monkeypatch.setattr(pymupdf.Page, "get_pixmap", render)
    recognized = iter(["Image text.", "Recovered text."])
    monkeypatch.setattr(pdf_extraction, "recognize_text", lambda *args, **kwargs: (next(recognized), None))

    assert [(page["text"], page["origin"]) for page in extract_pdf_pages(pdf)] == [
        ("Native text.", "native"), ("", "native"), ("Image text.", "ocr"),
        (texts[3], "native"), ("Recovered text.", "ocr"),
    ]
    assert renders == [1, 2, 4]


def test_leaves_a_white_page_unresolved_when_native_extraction_fails(monkeypatch):
    with pymupdf.open() as document:
        document.new_page(width=200, height=200)
        pdf = document.tobytes()

    def fail_native_extraction(*args, **kwargs):
        raise RuntimeError("Cannot extract native text.")

    monkeypatch.setattr(pymupdf.Page, "get_text", fail_native_extraction)
    calls = []

    def recognize(image, *, timeout):
        calls.append(timeout)
        return "", None

    monkeypatch.setattr(pdf_extraction, "recognize_text", recognize)

    assert extract_pdf_pages(pdf) == [
        {"page": 1, "text": None, "origin": None, "error": "ocr_no_text"}
    ]
    assert len(calls) == 1


def test_ocr_scales_large_pages_and_shares_one_document_time_budget(monkeypatch):
    with pymupdf.open() as document:
        for index in range(4):
            page = document.new_page(width=1_000, height=1_200)
            if index:
                page.draw_rect((20, 20, 80, 80), fill=(0, 0, 0))
        pdf = document.tobytes()

    now = 0.0
    timeouts = []
    get_pixmap = pymupdf.Page.get_pixmap
    renders = []

    def render(page, **kwargs):
        nonlocal now
        renders.append(page.number)
        now += 10 if page.number == 0 else 5
        return get_pixmap(page, **kwargs)

    def recognize(image, *, timeout):
        nonlocal now
        pixmap = pymupdf.Pixmap(image)
        assert 9_900_000 <= pixmap.width * pixmap.height <= 10_000_000
        timeouts.append(timeout)
        now += 20 if len(timeouts) == 1 else timeout
        return "Recognized.", None

    monkeypatch.setattr(pdf_extraction, "monotonic", lambda: now)
    monkeypatch.setattr(pdf_extraction, "recognize_text", recognize)
    monkeypatch.setattr(pymupdf.Page, "get_pixmap", render)

    pages = extract_pdf_pages(pdf)
    assert timeouts == [30, 20]
    assert renders == [0, 1, 2]
    assert pages[0]["text"] == ""
    assert [page["error"] for page in pages] == [None, None, None, "ocr_document_timeout"]


@pytest.mark.parametrize("phase", ["render", "recognize"])
def test_stops_pdf_extraction_after_cancellation(monkeypatch, phase):
    with pymupdf.open() as document:
        for _ in range(2):
            page = document.new_page()
            page.draw_rect((20, 20, 80, 80), fill=(0, 0, 0))
        pdf = document.tobytes()
    cancelled = False
    render_page = pdf_extraction._render_page

    def render(page):
        nonlocal cancelled
        pixmap = render_page(page)
        cancelled = phase == "render"
        return pixmap

    def recognize(*args, **kwargs):
        nonlocal cancelled
        cancelled = True
        return "Text", None

    render_mock, recognize_mock = Mock(side_effect=render), Mock(side_effect=recognize)
    monkeypatch.setattr(pdf_extraction, "_render_page", render_mock)
    monkeypatch.setattr(pdf_extraction, "recognize_text", recognize_mock)
    with cancellation_scope(lambda: cancelled), pytest.raises(OperationCancelled):
        extract_pdf_pages(pdf)
    render_mock.assert_called_once()
    assert recognize_mock.call_count == int(phase == "recognize")


def test_keeps_the_ocr_error_on_an_unresolved_pdf_page(monkeypatch):
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=200)
        page.draw_rect((20, 20, 80, 80), fill=(0, 0, 0))
        pdf = document.tobytes()
    monkeypatch.setattr(pdf_extraction, "recognize_text", lambda *args, **kwargs: (None, "ocr_timeout"))

    assert extract_pdf_pages(pdf) == [{"page": 1, "text": None, "origin": None, "error": "ocr_timeout"}]


def test_ocr_returns_text_from_image_sent_to_stdin(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=b"Recognized text."))
    monkeypatch.setattr(ocr.subprocess, "run", run)
    executable = os.path.join("bin", "tesseract")
    monkeypatch.setattr(ocr.shutil, "which", Mock(return_value=executable))
    for name in ("SystemRoot", "TEMP", "TMP", "TMPDIR", "TESSDATA_PREFIX"):
        monkeypatch.setenv(name, f"test-{name}")
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-ocr")
    monkeypatch.setenv("EXA_API_KEY", "not-for-ocr")
    monkeypatch.setenv("HTTPS_PROXY", "not-for-ocr")

    assert ocr.recognize_text(b"PNG bytes", timeout=12) == ("Recognized text.", None)
    command = run.call_args.args[0]
    assert command == [os.path.abspath(executable), "stdin", "stdout", "-l", ocr.OCR_LANGUAGE]
    assert run.call_args.kwargs["input"] == b"PNG bytes"
    assert run.call_args.kwargs["timeout"] == 12
    assert run.call_args.kwargs["env"] == {
        "SystemRoot": "test-SystemRoot", "TEMP": "test-TEMP", "TMP": "test-TMP",
        "TMPDIR": "test-TMPDIR", "TESSDATA_PREFIX": "test-TESSDATA_PREFIX",
    }


@pytest.mark.parametrize(("failure", "error"), [
    (None, "ocr_unavailable"),
    (FileNotFoundError(), "ocr_unavailable"),
    (subprocess.TimeoutExpired("tesseract", 12), "ocr_timeout"),
    (subprocess.CalledProcessError(1, "tesseract"), "ocr_failed"),
])
def test_ocr_returns_error_code_without_retry_when_process_fails(monkeypatch, failure, error):
    run = Mock(side_effect=failure)
    monkeypatch.setattr(ocr.subprocess, "run", run)
    monkeypatch.setattr(ocr.shutil, "which", Mock(return_value="tesseract" if failure else None))

    assert ocr.recognize_text(b"PNG bytes", timeout=12) == (None, error)
    assert run.call_count == int(failure is not None)


@pytest.fixture
def trusted_pdf_fixtures():
    """Keep the real transport enabled in tests of the isolation boundary."""


@pytest.fixture
def channel(monkeypatch, tmp_path):
    client, server = socket.socketpair()
    with client, server:
        server.settimeout(0.5)
        monkeypatch.setenv(pdf_isolation.SOCKET_ENV, str(tmp_path / "pdf.sock"))
        monkeypatch.setattr(pdf_isolation, "_unavailable", False)
        monkeypatch.setattr(socket, "AF_UNIX", getattr(socket, "AF_UNIX", 1), raising=False)

        class ConnectedSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_error):
                client.close()

            def __getattr__(self, name):
                return getattr(client, name)

            def connect(self, _path):
                pass

        monkeypatch.setattr(socket, "socket", lambda *_args: ConnectedSocket())
        yield server


@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_request_fails_closed_without_a_supervisor(monkeypatch):
    monkeypatch.delenv(pdf_isolation.SOCKET_ENV, raising=False)

    with pytest.raises(WorkerError, match="isolation unavailable"):
        pdf_isolation.extract_pages(b"%PDF")


@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_reply_rejects_an_oversized_frame_before_reading_the_body():
    receiver, sender = socket.socketpair()
    with receiver, sender:
        sender.sendall((pdf_isolation.JSON_LIMIT + 1).to_bytes(4, "big"))
        with pytest.raises(ValueError, match="Invalid PDF message size"):
            pdf_isolation.read_frame(receiver, pdf_isolation.JSON_LIMIT, lambda: None)


@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_supervisor_cleans_workspace_before_returning_result(channel, monkeypatch, tmp_path):
    page = {"page": 1, "text": "Test", "origin": "native", "error": None}

    def execute(_channel, folder, operation, _deadline):
        assert operation == "pages"
        assert (folder / "input.pdf").read_bytes() == b"%PDF"
        assert json.loads((folder / "input.json").read_bytes()) is None
        return pdf_isolation.encode_json(["ok", [page]], pdf_isolation.JSON_LIMIT)

    monkeypatch.setattr(pdf_worker, "_execute", execute)
    worker = Thread(target=pdf_worker._handle, args=(channel, tmp_path), daemon=True)
    worker.start()

    assert pdf_isolation.extract_pages(b"%PDF") == [page]
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert not list(tmp_path.iterdir())


@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_job_wait_can_be_cancelled():
    checks = iter((False, True))
    with pdf_isolation.pdf_job(2), cancellation_scope(lambda: next(checks)):
        with pytest.raises(OperationCancelled):
            with pdf_isolation.pdf_job(2):
                pytest.fail("A cancelled request must not enter the slot")


@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_cancel_waits_for_supervisor_to_confirm_cleanup(channel, monkeypatch, tmp_path):
    cancel = Event()
    cleaned = Event()

    def execute(connection, _folder, _operation, _deadline):
        cancel.set()
        assert connection.recv(1) == b""
        cleaned.set()
        raise EOFError

    monkeypatch.setattr(pdf_worker, "_execute", execute)
    worker = Thread(target=pdf_worker._handle, args=(channel, tmp_path), daemon=True)
    worker.start()

    with cancellation_scope(cancel.is_set), pytest.raises(OperationCancelled):
        pdf_isolation.extract_pages(b"%PDF")

    assert cleaned.is_set()
    assert not list(tmp_path.iterdir())
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert not pdf_isolation._unavailable


@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_channel_failure_disables_subsequent_requests(channel):
    channel.close()

    with pytest.raises(WorkerError, match="stop was not confirmed"):
        pdf_isolation.request("pages", b"%PDF", None, monotonic() + 1)
    with pytest.raises(WorkerError, match="isolation unavailable"):
        pdf_isolation.extract_pages(b"%PDF")


@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_table_reply_rejects_unexpected_cell_types(monkeypatch):
    monkeypatch.setattr(pdf_isolation, "request", lambda *_args: [[[[[{"text": "not a cell"}]]]], []])

    with pytest.raises(WorkerError, match="Invalid PDF table result"):
        pdf_isolation.reconstruct_tables(b"%PDF", "doc_1", 1, monotonic() + 1)


@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_table_reply_returns_failed_pages_as_document_page_pairs(monkeypatch):
    request = Mock(return_value=[[[], []], [["doc_2", 2]]])
    monkeypatch.setattr(pdf_isolation, "request", request)
    deadline = monotonic() + 1

    assert pdf_isolation.reconstruct_tables(b"%PDF", "doc_2", 2, deadline) == ([[], []], [("doc_2", 2)])
    request.assert_called_once_with("tables", b"%PDF", ["doc_2", 2], deadline)


@pytest.mark.parametrize("failure", [["doc_1", 2], ["doc_1", 0], ["doc_1", True], ["doc_2", 1], 1])
@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_table_reply_rejects_invalid_document_page_pairs(monkeypatch, failure):
    monkeypatch.setattr(pdf_isolation, "request", Mock(return_value=[[[]], [failure]]))

    with pytest.raises(WorkerError, match="Invalid PDF table result"):
        pdf_isolation.reconstruct_tables(b"%PDF", "doc_1", 1, monotonic() + 1)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child subreaper")
@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_supervisor_reaps_a_descendant_that_left_the_worker_group():
    program = """
import ctypes
import os
import subprocess
import sys
from pathlib import Path
from backend.integrations.pdf_worker import _stop_tree

assert ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0
child_code = 'import os, time; os.setsid(); print(os.getpid(), flush=True); time.sleep(20)'
worker_code = (
    'import subprocess, sys, time; subprocess.Popen([sys.executable, "-c", sys.argv[1]]); time.sleep(20)'
)
worker = subprocess.Popen(
    [sys.executable, "-c", worker_code, child_code], stdout=subprocess.PIPE, start_new_session=True,
)
child_pid = int(worker.stdout.readline())
_stop_tree(worker)
assert not Path(f"/proc/{child_pid}").exists()
"""
    subprocess.run([sys.executable, "-c", program], check=True, timeout=8)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux worker resource limits")
@pytest.mark.parametrize(("operation", "memory"), [("pages", 512), ("tables", 4096)])
@pytest.mark.usefixtures("trusted_pdf_fixtures")
def test_pdf_worker_applies_the_approved_hard_limits(operation, memory):
    program = """
import os
import resource
import sys
from backend.integrations.pdf_worker import _limit_worker

if os.getuid() == 0:
    os.setgroups([])
    os.setgid(12002)
    os.setuid(12002)
_limit_worker(sys.argv[1])
expected = {'AS': int(sys.argv[2]) * 1024**2, 'CPU': 150, 'NPROC': 64,
            'NOFILE': 64, 'CORE': 0, 'FSIZE': 64 * 1024**2}
for key, value in expected.items():
    assert resource.getrlimit(getattr(resource, 'RLIMIT_' + key)) == (value, value)
"""
    subprocess.run([sys.executable, "-c", program, operation, str(memory)], check=True, timeout=5)


@pytest.fixture
def ledger(usage_store):
    times = [datetime(2026, 12, 31, 23, 59, tzinfo=UTC)]
    return Usage(usage_store, lambda: times[0]), times


def test_admission_limits_apply_atomically_to_concurrent_visitors(ledger):
    usage, _ = ledger
    barrier = threading.Barrier(12)

    def admit(index):
        barrier.wait(5)
        try:
            usage.admit(str(index // 3), str(index), new_reservation())
            return True
        except AssessmentLimit:
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(admit, range(12)))
    assert sum(results) == 6
    assert all(sum(results[i:i + 3]) <= 2 for i in range(0, 12, 3))
    assert usage.store.get("usage_months/2026-12") == {"reserved": 12_000_000}


def test_admission_and_call_replays_do_not_consume_quota_twice(ledger):
    usage, _ = ledger
    lease = new_reservation()
    usage.admit("visitor", "request", lease)
    usage.admit("visitor", "request", lease)
    with pytest.raises(AssessmentLimit):
        usage.admit("visitor", "request", new_reservation())
    usage.authorize(lease, "call", 3_000_000)
    usage.authorize(lease, "call", 3_000_000)
    usage.settle(lease, "call", 4000)
    usage.settle(lease, "call", 4000)
    usage.close(lease)
    usage.close(lease)
    assert usage.store.get("usage_days/2026-12-31") == {"count": 1}
    assert usage.store.get("usage_months/2026-12") == {"reserved": 0, "spent": 4000}


def test_call_uses_month_of_authorization_and_day_limits_restart_in_utc(ledger):
    usage, times = ledger
    lease = new_reservation()
    usage.admit("visitor", "request", lease)
    usage.authorize(lease, "before", 8000)
    times[0] += timedelta(minutes=1)
    usage.settle(lease, "before", 4000)
    usage.authorize(lease, "after", 8000)
    usage.settle(lease, "after", 5000)
    usage.close(lease)
    usage.admit("visitor", "next", new_reservation())
    assert usage.store.get("usage_days/2027-01-01") == {"count": 1}
    assert usage.store.get("usage_months/2026-12") == {"reserved": 0, "spent": 4000}
    assert usage.store.get("usage_months/2027-01") == {"reserved": 2_000_000, "spent": 5000}


def test_recovery_charges_only_unresolved_calls_and_rejects_an_expired_lease(ledger):
    usage, times = ledger
    lease = new_reservation()
    usage.admit("visitor", "request", lease)
    usage.authorize(lease, "unknown", 8000)
    times[0] += timedelta(minutes=1)
    usage.sweep()
    times[0] += timedelta(minutes=4)
    assert lease not in usage.store.expired(int(times[0].timestamp()))
    times[0] += timedelta(minutes=1)
    with pytest.raises(StoreUnavailable):
        usage.authorize(lease, "another", 100)
    other_instance = Usage(usage.store, lambda: times[0])
    other_instance.sweep()
    other_instance.sweep()
    usage.settle(lease, "unknown", 3000)
    assert usage.store.get("usage_months/2026-12") == {"reserved": 0, "spent": 8000}


def test_failed_accounting_pauses_and_reuses_response_without_another_send(ledger, monkeypatch):
    usage, _ = ledger
    first, second = new_reservation(), new_reservation()
    usage.open(first)
    usage.open(second)
    response = {"cost": 123}
    send = Mock(return_value=response)
    replies = {}
    with usage_scope(usage, first, replies), monkeypatch.context() as patch:
        patch.setattr(usage, "settle", Mock(side_effect=StoreUnavailable))
        with pytest.raises(StoreUnavailable):
            billable(send, 4000, lambda reply: reply["cost"], ("exa", "request"))
    with usage_scope(usage, second, replies):
        assert billable(send, 4000, lambda reply: reply["cost"], ("exa", "request")) == response
    assert usage.store.get("usage_months/2026-12")["spent"] == 123
    send.assert_called_once()


def test_openai_reserves_and_accounts_for_timed_response_in_parent(ledger, monkeypatch):
    usage, _ = ledger
    lease = new_reservation()
    usage.open(lease)
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.setattr(openai, "count_input_tokens", Mock(side_effect=AssertionError("Already counted")))

    def timed(operation, payload):
        assert usage.store.get("usage_months/2026-12")["reserved"] == 1450
        return temporary_process.run_timed(operation, 15, payload)

    with usage_scope(usage, lease, {}):
        openai.metered_response({"model": "gpt-6.1-terra", "max_output_tokens": 40}, _offline_openai, 1000,
                                timed=timed)
    usage.close(lease)
    assert usage.store.get("usage_months/2026-12") == {"reserved": 0, "spent": 315}


def _offline_openai(payload, *, send_before):
    assert send_before > 0
    assert payload["service_tier"] == "default"
    return {"usage": {"input_tokens": 1000, "output_tokens": 10,
                      "input_tokens_details": {"cached_tokens": 800, "cache_write_tokens": 100}}}


def test_unknown_cost_is_charged_at_the_reserved_maximum_after_timeout(ledger):
    usage, _ = ledger
    lease = new_reservation()
    usage.open(lease)
    with usage_scope(usage, lease, {}), pytest.raises(TimeoutError):
        billable(Mock(side_effect=TimeoutError), 4000, Mock(), ("exa", "request"))
    usage.close(lease)
    assert usage.store.get("usage_months/2026-12") == {"reserved": 0, "spent": 4000}


def test_call_is_not_sent_when_monthly_budget_cannot_cover_its_maximum(ledger):
    usage, _ = ledger
    usage.store.put("usage_months/2026-12", {"spent": 14_999_999})
    lease = new_reservation()
    usage.open(lease)
    send = Mock()
    with usage_scope(usage, lease, {}), pytest.raises(AssessmentLimit):
        billable(send, 4000, Mock(), ("exa", "request"))
    send.assert_not_called()
    assert usage.store.get("usage_months/2026-12") == {"spent": 14_999_999}


def test_recovery_racing_with_settlement_never_charges_twice(ledger):
    usage, times = ledger
    lease = new_reservation()
    usage.open(lease)
    usage.authorize(lease, "call", 8000)
    times[0] += timedelta(minutes=5)
    other_instance = Usage(usage.store, lambda: times[0])
    with ThreadPoolExecutor(max_workers=2) as pool:
        recover = pool.submit(other_instance.sweep)
        settle = pool.submit(usage.settle, lease, "call", 4000)
        recover.result(5)
        settle.result(5)
    account = usage.store.get("usage_months/2026-12")
    assert account["reserved"] == 0 and account["spent"] in (4000, 8000)


def test_firestore_uses_firebase_environment_names_for_authentication_and_project(monkeypatch):
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "test-project")
    monkeypatch.setenv("FIREBASE_API_KEY", "test-key")
    monkeypatch.setenv("FIREBASE_EMAIL", "backend@example.test")
    monkeypatch.setenv("FIREBASE_PASSWORD", "test-password")
    request = Mock(side_effect=[{"idToken": "test-token", "expiresIn": "3600"}, []])
    monkeypatch.setattr(firestore, "_request", request)

    assert firestore.Firestore().expired(0) == []
    auth, query = request.call_args_list
    assert auth.kwargs["params"] == {"key": "test-key"}
    assert auth.kwargs["json"] == {
        "email": "backend@example.test", "password": "test-password", "returnSecureToken": True,
    }
    assert query.args[0].endswith("/projects/test-project/databases/(default)/documents:runQuery")
    assert query.kwargs["headers"] == {"Authorization": "Bearer test-token"}


def test_firestore_transaction_rereads_after_conflict_and_commits_with_fresh_preconditions(monkeypatch):
    store = firestore.Firestore()
    path = "usage_days/2026-12-31"
    name = store._database + "/documents/" + path
    guard = store._database + "/documents/usage_visitors/absent"
    first = {"name": name, "updateTime": "2026-12-31T12:00:00Z", "fields": {"count": {"integerValue": "4"}}}
    second = first | {"updateTime": "2026-12-31T12:00:01Z", "fields": {"count": {"integerValue": "8"}}}
    post = Mock(side_effect=[
        {"found": first}, [{"missing": guard}], firestore.TransactionConflict(),
        [{"found": second}], {"missing": guard}, {},
    ])
    monkeypatch.setattr(store, "_post", post)

    def increment(tx):
        current = tx.get(path)
        assert tx.get("usage_visitors/absent") == {}
        assert tx.get(path) == current
        tx.put(path, {"count": current["count"] + 1})

    store.transact(increment)
    assert [entry.args[0] for entry in post.call_args_list] == ["batchGet", "batchGet", "commit"] * 2
    for read, count, call_index in ((first, "5", 2), (second, "9", 5)):
        assert post.call_args_list[call_index].args[1] == {"writes": [
            {"update": {"name": name, "fields": {"count": {"integerValue": count}}},
             "currentDocument": {"updateTime": read["updateTime"]}},
            {"verify": guard, "currentDocument": {"exists": False}},
        ]}


def test_firestore_transaction_creates_missing_documents_and_verifies_unchanged_reads(monkeypatch):
    store = firestore.Firestore()
    path = "usage_days/new"
    name = store._database + "/documents/" + path
    dependency = store._database + "/documents/usage_days/observed"
    version = "2026-12-31T12:00:00Z"
    post = Mock(side_effect=[{"found": {"name": dependency, "updateTime": version}}, {"missing": name}, {}])
    monkeypatch.setattr(store, "_post", post)

    def create(tx):
        tx.get("usage_days/observed")
        tx.put(path, {"count": 1})

    store.transact(create)
    assert post.call_args.args == ("commit", {"writes": [
        {"verify": dependency, "currentDocument": {"updateTime": version}},
        {"update": {"name": name, "fields": {"count": {"integerValue": "1"}}},
         "currentDocument": {"exists": False}},
    ]})


@pytest.mark.parametrize(("http", "status"), [
    (400, "FAILED_PRECONDITION"), (409, "ALREADY_EXISTS"), (409, "ABORTED"),
])
def test_firestore_commit_recognizes_concurrency_errors(http, status, monkeypatch):
    response = reply(http, {}, json.dumps({"error": {"status": status}}).encode())
    monkeypatch.setattr(firestore.requests, "post", Mock(return_value=response))
    with pytest.raises(firestore.TransactionConflict):
        firestore._request("https://firestore.googleapis.com/v1/test/documents:commit")
