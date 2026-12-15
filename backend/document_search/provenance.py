"""
Identifies and prioritizes technical document candidates
and associates them with source web pages.
"""

import logging
import re
import unicodedata
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from backend.integrations.processing_interruption import check_cancelled
from backend.integrations.public_web import (
    PageResponse,
    PublicWeb,
    UnsafeAddress,
    encode_html_link_path_spaces,
    open_public_web,
    validated_https_hostname,
)
from backend.settings import WEB_REQUEST_TIMEOUT

_SOCIAL_HOSTS = ("linkedin.com", "facebook.com", "instagram.com", "youtube.com", "tiktok.com")
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_CONTAINERS = ("body", "html", "[document]", "main", "nav", "footer", "header")
_DESCRIPTION_BLOCKS = ("li", "article", "section", "div", "p", "dd", "dt", "td", "figure")
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!important\s*)?(?:;|$)",
    re.IGNORECASE,
)
_LOGGER = logging.getLogger(__name__)

type UrlKey = tuple[str, str, str]
inspection_failures: ContextVar[set[str] | None] = ContextVar("inspection_failures", default=None)


@dataclass(frozen=True)
class DocumentCandidate:
    """Keep the original document URL and how its source was established."""

    document_url: str
    source_url: str
    association: str


def is_eligible_url(url: str) -> bool:
    """Check that the URL uses HTTPS and is not from a social network."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    return parts.scheme == "https" and bool(host) and not any(
        host == social or host.endswith("." + social) for social in _SOCIAL_HOSTS
    )


def url_deduplication_key(url: str) -> UrlKey:
    """Generate a normalized URL key for duplicate detection."""
    address, separator, query = url.split("#", 1)[0].partition("?")
    parts = urlsplit(address)
    return parts.netloc.lower().removesuffix(":443"), parts.path, separator + query


def discover_document_candidates(
    urls: list[str], model: str
) -> list[DocumentCandidate]:
    """Find potential technical PDFs and associate them with source web pages."""
    with open_public_web(timeout=WEB_REQUEST_TIMEOUT, html_only=True) as web:
        responses: dict[UrlKey, PageResponse] = {}
        direct, pages, resolved_documents = _inspect_results(web, urls, responses)
        direct_keys = {url_deduplication_key(url) for url in direct.values()}
        full_model = _model_pattern(model)
        identifier = re.split(r"[\s_-]+", model.strip())[-1]
        identifier_pattern = (
            _model_pattern(identifier)
            if re.fullmatch(r"(?=.*[a-zA-Z])(?=.*[0-9])[a-zA-Z0-9]+", identifier)
            else None
        )
        observed_sources: dict[UrlKey, str] = {}
        documents: dict[UrlKey, str] = {}
        preferred_keys = set(direct_keys)
        for rank in range(len(urls)):
            check_cancelled()
            if rank in direct:
                url = direct[rank]
                documents.setdefault(url_deduplication_key(url), url)
            elif rank in pages:
                page_url, html = pages[rank]
                for key, url, matches_model in _extract_ranked_document_links(
                    page_url, html, direct_keys, full_model, identifier_pattern
                ):
                    documents.setdefault(key, url)
                    observed_sources.setdefault(key, page_url)
                    if matches_model:
                        preferred_keys.add(key)

        preferred_candidates = []
        other_candidates = []
        homepages: dict[str, str | None] = {}
        for key, url in documents.items():
            check_cancelled()
            url = resolved_documents.get(key, url)
            candidates = preferred_candidates if key in preferred_keys else other_candidates
            if key in observed_sources:
                candidates.append(DocumentCandidate(url, observed_sources[key], "observed_link"))
            else:
                try:
                    host = validated_https_hostname(url)
                except UnsafeAddress:
                    continue
                root = urljoin(url, "/")
                if host not in homepages:
                    homepage_key = url_deduplication_key(root)
                    if homepage_key in direct_keys:
                        homepages[host] = None
                    else:
                        if homepage_key not in responses:
                            responses[homepage_key] = web.fetch(root)
                        response = responses[homepage_key]
                        _record_inspection_failure(response.error)
                        homepages[host] = _get_same_host_homepage_url(response, host)
                if source := homepages[host]:
                    candidates.append(DocumentCandidate(url, source, "homepage"))
        return preferred_candidates + other_candidates


def _inspect_results(
    web: PublicWeb, urls: list[str], responses: dict[UrlKey, PageResponse],
) -> tuple[dict[int, str], dict[int, tuple[str, str]], dict[UrlKey, str]]:
    """Find direct documents and keep each final HTML page at its first rank."""
    direct: dict[int, str] = {}
    pages: dict[int, tuple[str, str]] = {}
    resolved_documents: dict[UrlKey, str] = {}
    seen_pages: set[UrlKey] = set()
    for rank, url in enumerate(urls):
        check_cancelled()
        if _has_document_suffix(url):
            direct[rank] = url
            continue
        key = url_deduplication_key(url)
        if key not in responses:
            responses[key] = web.fetch(url)
        response = responses[key]
        if not is_eligible_url(response.url):
            continue
        final_key = url_deduplication_key(response.url)
        if response.error == "unsupported_content_type" and response.content_type == "application/pdf":
            responses.setdefault(final_key, response)
            direct[rank] = response.url
            if key != final_key:
                resolved_documents.setdefault(final_key, response.url)
        elif response.error is None and response.html:
            responses.setdefault(final_key, response)
            if final_key not in seen_pages:
                pages[rank] = response.url, response.html
                seen_pages.add(final_key)
        elif response.error:
            _record_inspection_failure(response.error)
            _LOGGER.info("Discovery inspection on %s failed: %s", urlsplit(url).hostname, response.error)
    return direct, pages, resolved_documents


def _record_inspection_failure(error: str | None) -> None:
    """Keep temporary web errors separate from source exclusions."""
    failures = inspection_failures.get()
    if failures is not None and error and (
        error in {"request_timeout", "request_failed", "http_408", "http_429"}
        or error.startswith("http_5")
    ):
        failures.add(error)


def _extract_ranked_document_links(
    page_url: str, html: str, direct_keys: set[UrlKey],
    full_model: re.Pattern[str] | None, identifier_pattern: re.Pattern[str] | None,
) -> list[tuple[UrlKey, str, bool]]:
    """Rank links using their URLs and nearby visible text."""
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.find_all(["script", "style", "template", "noscript", "svg"]):
        if node.parent is not None:
            node.decompose()
    try:
        base_tag = soup.find("base", href=True)
        base = urljoin(page_url, base_tag["href"]) if base_tag else page_url
    except ValueError:
        base = page_url

    anchors = [(anchor, anchor["href"].strip()) for anchor in soup.find_all("a", href=True)]
    _remove_hidden_elements(soup)
    links: dict[UrlKey, tuple[str, int]] = {}
    row_text: dict[int, str] = {}
    for anchor, href in anchors:
        check_cancelled()
        if not href or href.startswith("#"):
            continue
        try:
            url = encode_html_link_path_spaces(urljoin(base, href), href)
        except (UnsafeAddress, ValueError):
            continue
        if not is_eligible_url(url):
            continue
        key = url_deduplication_key(url)
        if key not in direct_keys and not _has_document_suffix(url):
            continue
        fields = [_normalize(unquote(url))]
        if anchor.parent is not None:
            label = _text(anchor)
            fields += [_normalize(label), _normalize(_local_context(anchor, label, row_text))]
        priority = 3
        for rank, pattern in enumerate((full_model, identifier_pattern), start=1):
            if pattern is not None and any(pattern.search(field) for field in fields):
                priority = rank
                break
        first_url, best = links.get(key, (url, priority))
        links[key] = (first_url, min(priority, best))

    return [
        (key, url, priority < 3)
        for key, (url, priority) in sorted(links.items(), key=lambda item: item[1][1])
    ]


def _get_same_host_homepage_url(response: PageResponse, host: str) -> str | None:
    """Return an accessible HTML homepage on the document's exact host."""
    if response.error or not response.html or urlsplit(response.url).hostname != host:
        _LOGGER.info("Homepage association on %s unavailable: %s", host, response.error or "not_same_host_html")
        return None

    return response.url


def _local_context(anchor: Tag, label: str, row_text: dict[int, str]) -> str:
    """Read nearby descriptive text, not the whole catalog or page."""
    if row := anchor.find_parent("tr"):
        row_id = id(row)
        if row_id not in row_text:
            row_text[row_id] = _text(row)[:800]
        return row_text[row_id]
    for block in list(anchor.parents)[:5]:
        if block.name in _CONTAINERS:
            break
        if block.name not in _DESCRIPTION_BLOCKS:
            continue
        text = _text(block)
        if len(text) > 800:
            break
        if text and text != label and len(block.find_all("a", href=True, limit=4)) <= 3:
            previous = block.find_previous_sibling()
            if previous and previous.name in _HEADINGS and not previous.find("a", href=True):
                heading = _text(previous)
                if len(heading) <= 200 and not block.find(_HEADINGS):
                    return (heading + " " + text)[:800]
            return text
    for node in [anchor, *list(anchor.parents)[:3]]:
        if node.name in _CONTAINERS:
            break
        previous = node.find_previous_sibling()
        if previous and previous.name in (*_HEADINGS, "p") and not previous.find("a", href=True):
            text = _text(previous)
            if 0 < len(text) <= 400:
                return text
    return ""


def _remove_hidden_elements(soup: BeautifulSoup) -> None:
    """Remove HTML elements marked as hidden."""
    for node in soup.find_all(True):
        if node.parent is not None and (
            node.has_attr("hidden")
            or node.get("aria-hidden", "").lower() == "true"
            or _HIDDEN_STYLE.search(node.get("style", ""))
        ):
            node.decompose()


def _text(node: Tag) -> str:
    return " ".join(node.get_text(" ", strip=True).split())


def _has_document_suffix(url: str) -> bool:
    return unquote(urlsplit(url).path).lower().endswith((".pdf", ".ashx"))


def _model_pattern(model: str) -> re.Pattern[str] | None:
    """Match complete letter and digit runs while allowing separator variations."""
    runs = re.findall(r"[a-z]+|[0-9]+", _normalize(model))
    if not runs:
        return None
    return re.compile(r"(?<![a-z0-9])" + r"[^a-z0-9]*".join(runs) + r"(?![a-z0-9])")


def _normalize(text: str) -> str:
    """Fold case and accents without changing stored document URLs."""
    return "".join(
        char for char in unicodedata.normalize("NFKD", text).casefold()
        if not unicodedata.combining(char)
    )
