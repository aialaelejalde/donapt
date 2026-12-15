"""
Handles access to public web pages and the retrieval
of online content and documents.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from ipaddress import ip_address, ip_network
from posixpath import normpath
import socket
from time import monotonic
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import requests

from backend.integrations.processing_interruption import check_cancelled
from backend.settings import WEB_MAX_HTML_BYTES, WEB_MAX_PDF_BYTES, WEB_MAX_REDIRECTS

IPV6_TRANSLATION_NETWORKS = (ip_network("64:ff9b::/96"), ip_network("64:ff9b:1::/48"))
HTML_CONTENT_TYPES = {"text/html", "application/xhtml+xml"}


@dataclass(frozen=True)
class PageResponse:
    """Hold the result URL, HTML or PDF content, or a request error."""

    url: str
    html: str | None = None
    error: str | None = None
    pdf: bytes | None = None
    content_type: str | None = None


_evaluation_cache: ContextVar[dict[tuple[str, bool], PageResponse | str] | None] = ContextVar(
    "web_evaluation_cache", default=None
)
_cache_binary: ContextVar[bool] = ContextVar("web_cache_binary", default=True)


class UnsafeAddress(requests.RequestException):
    """Signal that a destination does not meet the public HTTPS rules."""


def page_url(url: str) -> str:
    """Standardize the host and default HTTPS port, and drop the page fragment."""
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if parts.scheme == "https" and host.endswith(":443"):
        host = host[:-4]
    return urlunsplit((parts.scheme, host, parts.path or "/", parts.query, ""))


def encode_html_link_path_spaces(url: str, href: str) -> str:
    """Encode literal path spaces in a resolved HTML link without rewriting other components."""
    address, fragment_separator, fragment = url.partition("#")
    address, query_separator, query = address.partition("?")
    scheme, scheme_separator, authority_and_path = address.partition("://")
    if not scheme_separator:
        return url
    authority, path_separator, path = authority_and_path.partition("/")
    if " " not in path:
        return url

    # URL resolution can silently strip control characters from the original link.
    _check_url_text(href.replace(" ", ""))
    return (
        scheme + scheme_separator + authority + path_separator + path.replace(" ", "%20")
        + query_separator + query + fragment_separator + fragment
    )


def validated_https_hostname(url: str) -> str:
    """Return the host of a valid HTTPS URL on the default port.

    Reject credentials and local IPv6 interface identifiers. The IP addresses
    for this host are checked separately before connecting.
    """
    _check_url_text(url)
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        if (
            parts.scheme != "https"
            or not hostname
            or parts.username is not None
            or parts.password is not None
            or "%" in hostname
            or parts.port not in (None, 443)
        ):
            raise UnsafeAddress()
        hostname.encode("idna")
    except ValueError:
        raise UnsafeAddress() from None
    return hostname


def prepare_https_url(url: str) -> str:
    """Return the validated URL that the public transport will actually request."""
    return _prepare_public_request(url).url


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
        html_only: bool = False,
    ):
        """Set up request limits and policies for redirects and accepted content."""
        self.session = session
        self.session.trust_env = False
        self.session.mount("https://", PublicHttpsAdapter(max_retries=0))
        self.timeout = timeout
        self._follow_redirects = follow_redirects
        self._html_only = html_only
        self._shared_responses = _evaluation_cache.get() if html_only or blocked_url is not None else None
        self._blocked_address = None
        if blocked_url is not None:
            self._blocked_address = document_url_key(prepare_https_url(blocked_url))
        self._responses: dict[str, PageResponse] = {}

    def fetch(self, url: str) -> PageResponse:
        """Fetch HTML or PDF content, or only HTML when configured.

        Reuse web responses within the evaluation when a cache is active.
        """
        try:
            validated_https_hostname(url)
            current = page_url(url)
        except UnsafeAddress:
            return PageResponse(url, error="unsupported_address")

        deadline = monotonic() + self.timeout
        visited: set[str] = set()
        for hop in range(WEB_MAX_REDIRECTS + 1):
            check_cancelled()
            if monotonic() >= deadline:
                result = PageResponse(current, error="request_timeout")
                break
            if self._shared_responses is None and current in self._responses:
                result = self._responses[current]
                break
            if current in visited:
                result = PageResponse(current, error="redirect_loop")
                break
            visited.add(current)

            try:
                request = _prepare_public_request(current)
                if (
                    self._blocked_address is not None
                    and document_url_key(request.url) == self._blocked_address
                ):
                    result = PageResponse(current, error="blocked_url")
                    break

                # Preserve discovery URL keys; downloads report the actual request URL.
                response_url = current if self._follow_redirects else request.url
                response = self._get_response(response_url, request, deadline)
                if isinstance(response, PageResponse):
                    result = response if response.url == response_url else replace(response, url=response_url)
                    break
                if not self._follow_redirects:
                    result = PageResponse(current, error="redirect_not_followed")
                    break
                if hop == WEB_MAX_REDIRECTS:
                    result = PageResponse(current, error="redirect_limit")
                    break
                _check_url_text(response)
                current = urljoin(current, response)
                validated_https_hostname(current)
                current = page_url(current)
            except UnsafeAddress:
                result = PageResponse(current, error="unsupported_address")
                break
            except requests.Timeout:
                result = PageResponse(current, error="request_timeout")
                break
            except (requests.RequestException, OSError, ValueError):
                result = PageResponse(current, error="request_failed")
                break

        if not self._html_only and result.content_type is not None:
            result = replace(result, content_type=None)
        if self._shared_responses is None and result.error is None:
            for address in visited:
                self._responses[address] = result
        return result

    def _get_response(self, url: str, request: requests.PreparedRequest, deadline: float) -> PageResponse | str:
        """Return a cached HTTP response or make a new request."""
        cache = self._shared_responses
        if cache is None:
            return self._request(url, request, deadline)

        key = (request.url, False)
        html_key = (request.url, True)
        if self._html_only and html_key in cache:
            return cache[html_key]
        if key in cache:
            cached = cache[key]
            if (self._html_only and isinstance(cached, PageResponse)
                    and cached.content_type == "application/pdf"
                    and not (cached.error or "").startswith("http_")):
                return PageResponse(cached.url, error="unsupported_content_type", content_type="application/pdf")
            return cached

        response = self._request(url, request, deadline)
        if isinstance(response, PageResponse) and response.error == "request_timeout" and monotonic() >= deadline:
            return response
        if (self._html_only and isinstance(response, PageResponse)
                and response.content_type == "application/pdf"
                and response.error == "unsupported_content_type"):
            cache[html_key] = response
        elif _cache_binary.get() or not isinstance(response, PageResponse) or response.pdf is None:
            cache[key] = response
        return response

    def _request(self, url: str, request: requests.PreparedRequest, deadline: float) -> PageResponse | str:
        """Read one response or return its redirect location."""
        adapter = self.session.get_adapter(request.url)
        check_cancelled()
        remaining = deadline - monotonic()
        if remaining <= 0:
            return PageResponse(url, error="request_timeout")
        try:
            with adapter.send(
                request, stream=True, timeout=remaining, verify=True, proxies={}
            ) as response:
                check_cancelled()
                if monotonic() >= deadline:
                    return PageResponse(url, error="request_timeout")
                if response.is_redirect:
                    return response.headers["Location"]
                content_type = _content_type(response)
                if not 200 <= response.status_code < 300:
                    result = PageResponse(url, error=f"http_{response.status_code}")
                elif self._html_only and content_type not in HTML_CONTENT_TYPES:
                    result = PageResponse(url, error="unsupported_content_type")
                else:
                    try:
                        result = self._read_content(url, response, deadline)
                    except requests.ConnectionError:
                        if monotonic() >= deadline:
                            return PageResponse(url, error="request_timeout")
                        raise
                return replace(result, content_type=content_type)
        except UnsafeAddress:
            return PageResponse(url, error="unsupported_address")
        except requests.Timeout:
            return PageResponse(url, error="request_timeout")
        except (requests.RequestException, OSError, ValueError):
            return PageResponse(url, error="request_failed")

    @staticmethod
    def _read_content(url: str, response: requests.Response, deadline: float) -> PageResponse:
        """Read a supported, uncompressed response in chunks.

        Check the declared size and the bytes actually received, and check the
        deadline while reading. Decode HTML to text and leave PDFs as bytes.
        """
        media_type = _content_type(response)
        if media_type not in HTML_CONTENT_TYPES and media_type != "application/pdf":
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
            check_cancelled()
            if monotonic() >= deadline:
                return PageResponse(url, error="request_timeout")
            if len(body) + len(chunk) > limit:
                return PageResponse(url, error="content_limit")
            body.extend(chunk)
        check_cancelled()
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
def cache_web_requests(cache: dict[tuple[str, bool], PageResponse | str] | None = None, *, cache_binary: bool = True):
    """Reuse web responses when pausing and resuming document searches."""
    owned = cache is None
    if owned:
        cache = {}
    token = _evaluation_cache.set(cache)
    binary_token = _cache_binary.set(cache_binary)
    try:
        yield
    finally:
        if owned:
            cache.clear()
        _evaluation_cache.reset(token)
        _cache_binary.reset(binary_token)


@contextmanager
def open_public_web(
    *,
    timeout: float,
    blocked_url: str | None = None,
    follow_redirects: bool = True,
    html_only: bool = False,
):
    """Provide a web client and close its HTTP session when leaving the block."""
    with requests.Session() as session:
        yield PublicWeb(
            session, timeout=timeout, blocked_url=blocked_url,
            follow_redirects=follow_redirects, html_only=html_only,
        )


def _prepare_public_request(url: str) -> requests.PreparedRequest:
    """Validate both the supplied address and its prepared HTTPS representation."""
    try:
        validated_https_hostname(url)
        request = requests.Request(
            "GET", page_url(url), headers={"Accept-Encoding": "identity"}
        ).prepare()
        validated_https_hostname(request.url)
    except (requests.exceptions.InvalidURL, ValueError):
        raise UnsafeAddress() from None
    return request


def _content_type(response: requests.Response) -> str | None:
    """Return the content type without parameters."""
    return response.headers.get("Content-Type", "").partition(";")[0].strip().lower() or None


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
