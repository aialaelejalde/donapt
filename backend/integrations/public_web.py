"""
Handles access to public web pages and the retrieval
of online content and documents.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from posixpath import normpath
import socket
from time import monotonic
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import requests

from backend.settings import WEB_MAX_HTML_BYTES, WEB_MAX_PDF_BYTES, WEB_MAX_REDIRECTS

IPV6_TRANSLATION_NETWORKS = (ip_network("64:ff9b::/96"), ip_network("64:ff9b:1::/48"))


@dataclass(frozen=True)
class PageResponse:
    """Hold the result URL and either HTML text, PDF bytes, or an error code."""

    url: str
    html: str | None = None
    error: str | None = None
    pdf: bytes | None = None


class UnsafeAddress(requests.RequestException):
    """Signal that a destination does not meet the public HTTPS rules."""


def page_url(url: str) -> str:
    """Standardize the host and default HTTPS port, and drop the page fragment."""
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if parts.scheme == "https" and host.endswith(":443"):
        host = host[:-4]
    return urlunsplit((parts.scheme, host, parts.path or "/", parts.query, ""))


def validated_https_hostname(url: str) -> str:
    """Return the host of a valid HTTPS URL on the default port.

    Reject credentials and local IPv6 interface identifiers. The IP addresses
    for this host are checked separately before connecting.
    """
    _check_url_text(url)
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or "%" in parts.hostname
        or parts.port not in (None, 443)
    ):
        raise UnsafeAddress()
    try:
        parts.hostname.encode("idna")
    except UnicodeError:
        raise UnsafeAddress() from None
    return parts.hostname


def document_url_key(url: str) -> tuple[str, str]:
    """Build a host and path key to block variants of the same document URL."""
    address = urlsplit(url)
    host = address.hostname.rstrip(".")
    if ":" in host:
        host = str(ip_address(host))
    return host, normpath(unquote(address.path or "/"))


class PublicHttpsAdapter(requests.adapters.HTTPAdapter):
    """Connect only to checked public IPs without skipping certificate checks."""

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        """Check every IP returned for the host, then connect to the first one.

        Using the checked IP prevents a second lookup from changing the
        destination. The certificate must still match the original host.
        """
        if verify is not True:
            raise UnsafeAddress()
        hostname = validated_https_hostname(request.url)
        records = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        addresses = [record[4][0] for record in records]
        if not addresses or not all(_is_public_ip(address) for address in addresses):
            raise UnsafeAddress()

        host, tls = super().build_connection_pool_key_attributes(request, verify, cert)
        host["host"] = str(ip_address(addresses[0]))
        tls.update(server_hostname=hostname, assert_hostname=hostname)
        request.headers["Host"] = urlsplit(request.url).netloc
        return host, tls


class PublicWeb:
    """Fetch public HTML and PDFs with URL, redirect, size, and time checks."""

    def __init__(
        self,
        session: requests.Session,
        *,
        timeout: float,
        blocked_url: str | None = None,
        follow_redirects: bool = True,
    ):
        """Set up the request limits, redirect policy, and optional document block."""
        self.session = session
        self.session.trust_env = False
        self.session.mount("https://", PublicHttpsAdapter(max_retries=0))
        self.timeout = timeout
        self._follow_redirects = follow_redirects
        self._blocked_address = None
        if blocked_url is not None:
            validated_https_hostname(blocked_url)
            prepared_url = requests.Request("GET", blocked_url).prepare().url
            self._blocked_address = document_url_key(prepared_url)
        self._responses: dict[str, PageResponse] = {}

    def fetch(self, url: str) -> PageResponse:
        """Fetch HTML or PDF content, checking each URL before making a request.

        Reuse successful responses within this client and return an error code
        when a request fails or the content cannot be accepted.
        """
        try:
            validated_https_hostname(url)
            current = page_url(url)
        except (UnsafeAddress, ValueError):
            return PageResponse(url, error="unsupported_address")

        visited: set[str] = set()
        for hop in range(WEB_MAX_REDIRECTS + 1):
            if current in self._responses:
                result = self._responses[current]
                break
            if current in visited:
                result = PageResponse(current, error="redirect_loop")
                break
            visited.add(current)

            try:
                request = requests.Request(
                    "GET", current, headers={"Accept-Encoding": "identity"}
                ).prepare()
                validated_https_hostname(request.url)
                if (
                    self._blocked_address is not None
                    and document_url_key(request.url) == self._blocked_address
                ):
                    result = PageResponse(current, error="blocked_url")
                    break

                deadline = monotonic() + self.timeout
                adapter = self.session.get_adapter(request.url)
                with adapter.send(
                    request, stream=True, timeout=self.timeout, verify=True, proxies={}
                ) as response:
                    if monotonic() >= deadline:
                        result = PageResponse(current, error="request_timeout")
                        break
                    if response.is_redirect:
                        if not self._follow_redirects:
                            result = PageResponse(current, error="redirect_not_followed")
                            break
                        if hop == WEB_MAX_REDIRECTS:
                            result = PageResponse(current, error="redirect_limit")
                            break
                        location = response.headers["Location"]
                        _check_url_text(location)
                        current = urljoin(current, location)
                        validated_https_hostname(current)
                        current = page_url(current)
                        continue
                    if not 200 <= response.status_code < 300:
                        result = PageResponse(current, error=f"http_{response.status_code}")
                        break
                    result = self._read_content(current, response, deadline)
                    break
            except UnsafeAddress:
                result = PageResponse(current, error="unsupported_address")
                break
            except requests.Timeout:
                result = PageResponse(current, error="request_timeout")
                break
            except (requests.RequestException, OSError, ValueError):
                result = PageResponse(current, error="request_failed")
                break

        if result.error is None:
            for address in visited:
                self._responses[address] = result
        return result

    @staticmethod
    def _read_content(url: str, response: requests.Response, deadline: float) -> PageResponse:
        """Read a supported, uncompressed response in chunks.

        Check the declared size and the bytes actually received, and check the
        deadline while reading. Decode HTML to text and leave PDFs as bytes.
        """
        media_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if media_type not in {"text/html", "application/xhtml+xml", "application/pdf"}:
            return PageResponse(url, error="unsupported_content_type")
        if response.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
            return PageResponse(url, error="unsupported_content_encoding")

        limit = WEB_MAX_PDF_BYTES if media_type == "application/pdf" else WEB_MAX_HTML_BYTES
        length = response.headers.get("Content-Length")
        if length is not None:
            length = length.strip()
            if not length.isascii() or not length.isdecimal():
                return PageResponse(url, error="invalid_content_length")
            try:
                too_large = int(length) > limit
            except ValueError:
                too_large = True
            if too_large:
                return PageResponse(url, error="content_limit")

        body = bytearray()
        for chunk in response.iter_content(chunk_size=16_384):
            if monotonic() >= deadline:
                return PageResponse(url, error="request_timeout")
            if len(body) + len(chunk) > limit:
                return PageResponse(url, error="content_limit")
            body.extend(chunk)
        if monotonic() >= deadline:
            return PageResponse(url, error="request_timeout")

        if media_type == "application/pdf":
            return PageResponse(url, pdf=bytes(body))

        encoding = requests.utils.get_encoding_from_headers(response.headers)
        if encoding == "ISO-8859-1" and "charset" not in response.headers["Content-Type"].lower():
            encoding = None
        try:
            html = body.decode(encoding or "utf-8", errors="replace")
        except LookupError:
            html = body.decode("utf-8", errors="replace")
        return PageResponse(url, html=html)


@contextmanager
def open_public_web(
    *, timeout: float, blocked_url: str | None = None, follow_redirects: bool = True
):
    """Provide a web client and close its HTTP session when leaving the block."""
    with requests.Session() as session:
        yield PublicWeb(
            session, timeout=timeout, blocked_url=blocked_url, follow_redirects=follow_redirects
        )


def _check_url_text(url: str) -> None:
    """Reject characters that URL parsers could strip or interpret differently."""
    if "\\" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise UnsafeAddress()


def _is_public_ip(value: str) -> bool:
    """Check that the IP is meant for public use, not a local or special address.

    Check embedded IPv4 addresses too, and reject IPv6 ranges that can route
    through an IPv4 address we have not checked.
    """
    address = ip_address(value)
    if address.version == 6:
        if address.scope_id is not None or address.is_site_local:
            return False
        if address.ipv4_mapped is not None:
            return _is_public_ip(str(address.ipv4_mapped))
        if address.sixtofour or address.teredo or any(
            address in network for network in IPV6_TRANSLATION_NETWORKS
        ):
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved
