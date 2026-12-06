"""Tests communication with external APIs and web services."""

import json
import subprocess
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
import requests

from backend.document_search.download import download_pdf
from backend.integrations import ocr, openai, public_web
from backend.integrations.public_web import PublicHttpsAdapter, PublicWeb, UnsafeAddress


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


def test_follows_public_redirect_and_reuses_response_without_reading_redirect_body(session):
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


@pytest.mark.parametrize("url", [
    "http://publisher.example",
    "https://user@publisher.example",
    "https://publisher.example:80",
    "https://publisher.example\\@other.example",
    "https://publisher.example\n",
    "https://publisher.example:bad",
    "file:///etc/passwd",
])
def test_rejects_unsafe_urls(session, url):
    assert PublicWeb(session, timeout=15).fetch(url).error == "unsupported_address"
    session.get_adapter.assert_not_called()


@pytest.mark.parametrize(("destination", "error"), [
    ("http://publisher.example/terms", "unsupported_address"),
    ("/manual.pdf", "blocked_url"),
])
def test_rechecks_redirect_destinations_before_sending(session, destination, error):
    start = "https://publisher.example/download"
    send = session.get_adapter.return_value.send
    send.return_value = reply(302, {"Location": destination})

    web = PublicWeb(session, timeout=15, blocked_url="https://publisher.example/manual.pdf")

    assert web.fetch(start).error == error
    assert [call.args[0].url for call in send.call_args_list] == [start]


def test_stops_at_redirect_limit(session, monkeypatch):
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


def test_public_adapter_pins_socket_address_and_preserves_tls_hostname(session):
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
def test_rejects_mixed_public_and_unsafe_dns_answers(monkeypatch, address):
    monkeypatch.setattr(public_web.socket, "getaddrinfo", lambda *a, **k: [
        (0, 0, 0, "", ("93.184.216.34", 443)), (0, 0, 0, "", (address, 443))
    ])
    adapter = PublicHttpsAdapter()
    with pytest.raises(UnsafeAddress):
        adapter.build_connection_pool_key_attributes(requests.Request("GET", "https://publisher.example").prepare(), True)


def test_rejects_disabled_tls_verification():
    with pytest.raises(UnsafeAddress):
        PublicHttpsAdapter().build_connection_pool_key_attributes(requests.Request("GET", "https://publisher.example").prepare(), False)


@pytest.mark.parametrize("url", ["https://publisher.example/manual.pdf?download=1", "https://publisher.example/%6danual.pdf", "https://publisher.example./manual.pdf", "https://publisher.example/a/../manual.pdf"])
def test_blocks_manual_variants(session, url):
    web = PublicWeb(session, timeout=15, blocked_url="https://publisher.example/manual.pdf")
    assert web.fetch(url).error == "blocked_url"
    session.get_adapter.assert_not_called()


@pytest.mark.parametrize(("headers", "body", "reason"), [
    ({"Content-Type": "application/octet-stream"}, b"test", "unsupported_content_type"),
    ({"Content-Type": "text/html"}, b"long body", "content_limit"),
    ({"Content-Type": "application/pdf"}, b"%PDF-more", "content_limit"),
    ({"Content-Type": "text/html", "Content-Length": "20"}, b"a", "content_limit"),
    ({"Content-Type": "text/html", "Content-Encoding": "gzip"}, b"compressed", "unsupported_content_encoding"),
])
def test_rejects_unsupported_and_oversized_content(session, monkeypatch, headers, body, reason):
    monkeypatch.setattr(public_web, "WEB_MAX_HTML_BYTES", 4)
    monkeypatch.setattr(public_web, "WEB_MAX_PDF_BYTES", 4)
    session.get_adapter.return_value.send.return_value = reply(200, headers, body)
    assert PublicWeb(session, timeout=15).fetch("https://publisher.example/notice").error == reason


@pytest.fixture
def download_send(session, monkeypatch):
    @contextmanager
    def open_session():
        yield session

    monkeypatch.setattr(public_web.requests, "Session", open_session)
    return session.get_adapter.return_value.send


def test_download_returns_pdf_bytes_without_opening_the_pdf(download_send):
    url = "https://publisher.example/manual.pdf"
    pdf = b"%PDF-1.7\ntruncated"
    download_send.return_value = reply(200, {"Content-Type": "application/pdf"}, pdf)

    result = download_pdf(url)

    assert result.error is None
    assert result.url == url
    assert result.pdf == pdf
    assert [call.args[0].url for call in download_send.call_args_list] == [url]


def test_download_reports_redirect_without_requesting_its_destination(download_send):
    url = "https://publisher.example/download"
    redirect = reply(302, {"Location": "https://cdn.example/manual.pdf"})
    redirect.iter_content = Mock(side_effect=AssertionError("Redirect body must not be read"))
    download_send.return_value = redirect

    result = download_pdf(url)

    assert result.error == "redirect_not_followed"
    assert result.url == url
    assert result.pdf is None
    assert [call.args[0].url for call in download_send.call_args_list] == [url]
    redirect.iter_content.assert_not_called()


@pytest.mark.parametrize(("status", "media_type", "body", "error"), [
    (503, "text/html", b"Unavailable", "http_503"),
    (200, "text/html", b"<p>Not a PDF</p>", "expected_pdf"),
    (200, "application/pdf", b"", "expected_pdf"),
])
def test_download_rejects_bad_responses_without_retrying(download_send, status, media_type, body, error):
    download_send.return_value = reply(status, {"Content-Type": media_type}, body)

    result = download_pdf("https://publisher.example/manual.pdf")

    assert result.error == error
    assert result.pdf is None
    download_send.assert_called_once()


def test_web_stops_reading_when_deadline_expires(session, monkeypatch):
    times = iter([0, 1, 16])
    monkeypatch.setattr(public_web, "monotonic", lambda: next(times))
    session.get_adapter.return_value.send.return_value = reply(200, {"Content-Type": "text/html"}, b"text")

    assert PublicWeb(session, timeout=15).fetch("https://publisher.example/terms").error == "request_timeout"


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    adapter = Mock()
    monkeypatch.setattr(openai.requests.adapters, "HTTPAdapter", lambda **kwargs: adapter)
    return adapter


def test_openai_request_uses_fixed_url_and_secure_options(api):
    api.send.return_value = reply(200, {"Content-Type": "application/json"}, b'{"status":"completed"}')
    assert openai.create_response({"model": "test", "store": True, "stream": True}) == {"status": "completed"}
    request = api.send.call_args.args[0]
    assert request.url == openai.OPENAI_URL
    assert request.headers["Authorization"] == "Bearer test-key"
    assert json.loads(request.body) == {"model": "test", "store": False, "stream": False}
    assert api.send.call_args.kwargs["stream"] is True
    assert api.send.call_args.kwargs["verify"] is True
    assert api.send.call_args.kwargs["proxies"] == {}


def test_openai_missing_key(monkeypatch, api):
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(ValueError, match="not configured"):
        openai.create_response({})
    api.send.assert_not_called()


@pytest.mark.parametrize("status", [302, 429])
def test_openai_does_not_read_error_or_redirect_body(api, status):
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
def test_openai_rejects_invalid_response(api, body, headers):
    api.send.return_value = reply(200, headers, body)
    with pytest.raises(RuntimeError):
        openai.create_response({})


def test_openai_does_not_expose_transport_error(api):
    api.send.side_effect = requests.ConnectionError("test-key")
    with pytest.raises(RuntimeError, match="OpenAI request failed") as error:
        openai.create_response({})
    assert "test-key" not in str(error.value)
    assert api.send.call_count == 1


def test_openai_checks_response_deadline(api, monkeypatch):
    times = iter([0, openai.OPENAI_REQUEST_TIMEOUT + 1])
    monkeypatch.setattr(openai, "monotonic", lambda: next(times))
    api.send.return_value = reply(200, {"Content-Type": "application/json"}, b"{}")
    with pytest.raises(RuntimeError, match="timed out"):
        openai.create_response({})


@pytest.mark.parametrize("declared_length", [None, "10"])
def test_openai_bounds_response_size_with_or_without_declared_length(api, monkeypatch, declared_length):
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


def test_ocr_sends_image_via_stdin_and_reads_stdout(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=b"Recognized text."))
    monkeypatch.setattr(ocr.subprocess, "run", run)

    assert ocr.recognize_text(b"PNG bytes", timeout=12) == ("Recognized text.", None)
    command = run.call_args.args[0]
    assert command[:3] == ["tesseract", "stdin", "stdout"]
    assert run.call_args.kwargs["input"] == b"PNG bytes"
    assert run.call_args.kwargs["timeout"] == 12


@pytest.mark.parametrize(("failure", "error"), [
    (FileNotFoundError(), "ocr_unavailable"),
    (subprocess.TimeoutExpired("tesseract", 12), "ocr_timeout"),
    (subprocess.CalledProcessError(1, "tesseract"), "ocr_failed"),
])
def test_ocr_reports_a_failed_process_without_retrying(monkeypatch, failure, error):
    run = Mock(side_effect=failure)
    monkeypatch.setattr(ocr.subprocess, "run", run)

    assert ocr.recognize_text(b"PNG bytes", timeout=12) == (None, error)
    run.assert_called_once()
