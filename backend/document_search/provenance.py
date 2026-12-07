"""
Identifies and prioritizes technical document candidates
and associates them with source web pages.
"""

import logging
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from backend.integrations.public_web import (
    PageResponse,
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


def url_deduplication_key(url: str) -> tuple[str, str, str]:
    """Generate a normalized URL key for duplicate detection."""
    address, separator, query = url.split("#", 1)[0].partition("?")
    parts = urlsplit(address)
    return parts.netloc.lower().removesuffix(":443"), parts.path, separator + query


def discover_document_candidates(
    urls: list[str], model: str
) -> list[DocumentCandidate]:
    """Find potential technical PDFs and associate them with source web pages."""
    with open_public_web(timeout=WEB_REQUEST_TIMEOUT, html_only=True) as web:
        responses = {}
        direct = {}
        resolved_documents = {}
        pages = {}
        for rank, url in enumerate(urls):
            if _has_document_suffix(url):
                direct[rank] = url
                continue
            key = url_deduplication_key(url)
            if key not in responses:
                responses[key] = web.fetch(url)
            response = responses[key]
            if not is_eligible_url(response.url):
                continue
            responses.setdefault(url_deduplication_key(response.url), response)
            if response.error == "unsupported_content_type" and response.content_type == "application/pdf":
                direct[rank] = response.url
                if key != url_deduplication_key(response.url):
                    resolved_documents.setdefault(url_deduplication_key(response.url), response.url)
            elif response.error is None and response.html:
                pages[rank] = response
            elif response.error:
                _LOGGER.info("Discovery inspection on %s failed: %s", urlsplit(url).hostname, response.error)

        direct_keys = {url_deduplication_key(url) for url in direct.values()}
        full_model = _model_pattern(model)
        identifier = re.split(r"[\s_-]+", model.strip())[-1]
        alternative = (
            _model_pattern(identifier)
            if re.fullmatch(r"(?=.*[a-zA-Z])(?=.*[0-9])[a-zA-Z0-9]+", identifier)
            else None
        )
        observed_sources = {}
        documents = {}
        preferred_keys = set(direct_keys)
        for rank in range(len(urls)):
            if rank in direct:
                url = direct[rank]
                documents.setdefault(url_deduplication_key(url), url)
            elif rank in pages:
                page = pages[rank]
                for key, url, matches_model in _extract_ranked_document_links(
                    page.url, page.html, direct_keys, full_model, alternative
                ):
                    documents.setdefault(key, url)
                    observed_sources.setdefault(key, page.url)
                    if matches_model:
                        preferred_keys.add(key)

        preferred_candidates = []
        other_candidates = []
        homepages = {}
        for key, url in documents.items():
            url = resolved_documents.get(key, url)
            candidates = preferred_candidates if key in preferred_keys else other_candidates
            if key in observed_sources:
                candidates.append(DocumentCandidate(url, observed_sources[key], "observed_link"))
            else:
                try:
                    host = validated_https_hostname(url)
                except (UnsafeAddress, ValueError):
                    continue
                root = urljoin(url, "/")
                if host not in homepages:
                    homepage_key = url_deduplication_key(root)
                    if homepage_key in direct_keys:
                        homepages[host] = None
                    else:
                        if homepage_key not in responses:
                            responses[homepage_key] = web.fetch(root)
                        homepages[host] = _get_same_host_homepage_url(responses[homepage_key], host)
                if source := homepages[host]:
                    candidates.append(DocumentCandidate(url, source, "homepage"))
        return preferred_candidates + other_candidates


def _extract_ranked_document_links(page_url, html, direct_keys, full_model, alternative):
    """Extract unique document links from HTML and prioritize them by model match."""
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
    links = {}
    for anchor, href in anchors:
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
            fields += [_normalize(label), _normalize(_local_context(anchor, label))]
        priority = 3
        for rank, pattern in enumerate((full_model, alternative), start=1):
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


def _local_context(anchor, label: str) -> str:
    """Read nearby descriptive text, not the whole catalog or page."""
    if row := anchor.find_parent("tr"):
        return _text(row)[:800]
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


def _text(node) -> str:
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
