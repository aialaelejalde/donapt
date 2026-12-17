"""Collect legal information from web pages and linked documents."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from backend.integrations.pdf_isolation import extract_pages as extract_pdf_pages
from backend.integrations.public_web import (
    PublicWeb,
    UnsafeAddress,
    document_url_key,
    encode_html_link_path_spaces,
    open_public_web,
    page_url,
    validated_https_hostname,
)
from backend.settings import LEGAL_MAX_LEVELS, LEGAL_MAX_PAGES, WEB_REQUEST_TIMEOUT


_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_BLOCKS = (
    *_HEADINGS, "p", "li", "tr", "td", "th", "table", "caption", "div", "br",
    "hr", "section", "header", "footer", "nav", "dt", "dd", "blockquote",
    "article", "main", "aside", "pre",
)


@dataclass(frozen=True)
class SourcePage:

    url: str | None
    depth: int
    text: str | None = None
    links: tuple[dict, ...] = ()
    error: str | None = None
    pages: tuple[dict, ...] = ()


class LegalCollector:
    """Manage the collection of web sources for the legal
    review of a technical document.
    """

    def __init__(self, web: PublicWeb, primary_url: str | None, document_url: str):
        self._web = web
        self._document = document_url_key(document_url)
        self._link_ids: dict[str, str] = {}
        self._links: dict[str, tuple[str, int]] = {}
        self._visited: set[str] = set()
        self._visit_count = 0
        self._pdf_pages: dict[str, tuple[bytes, list[dict]]] = {}

        if primary_url is None or document_url_key(primary_url) == self._document:
            self.primary = SourcePage(primary_url, 1, error="source_page_missing")
        else:
            self.primary = self._fetch(primary_url, 1)

    def available_link_ids(self) -> list[str]:
        """List links that can still be requested."""
        if self._visit_count >= LEGAL_MAX_PAGES:
            return []
        return [
            link_id for link_id, (url, depth) in self._links.items()
            if depth <= LEGAL_MAX_LEVELS and url not in self._visited
        ]

    def read_pages(self, link_ids: list[str]) -> list[dict]:
        """Read known links within the page and depth limits. Return an error for each skipped link."""
        known_links = self._links.copy()
        results = []
        for link_id in link_ids:
            if link_id not in known_links:
                results.append({"id": link_id, "error": "unknown_link_id"})
                continue

            url, depth = known_links[link_id]
            if depth > LEGAL_MAX_LEVELS:
                page = SourcePage(url, depth, error="depth_limit")
            elif url in self._visited:
                page = SourcePage(url, depth, error="already_visited")
            elif self._visit_count >= LEGAL_MAX_PAGES:
                page = SourcePage(url, depth, error="page_limit")
            else:
                page = self._fetch(url, depth)
            results.append({"id": link_id, **asdict(page)})
        return results

    def _fetch(self, url: str, depth: int) -> SourcePage:
        """Retrieve an individual web source and extract its
        content, whether it is an HTML page or a PDF document.
        """
        self._visit_count += 1
        self._visited.add(url)
        response = self._web.fetch(url)
        self._visited.add(response.url)
        if response.error is not None:
            return SourcePage(response.url, depth, error=response.error)
        if response.pdf is not None:
            return self._read_pdf(response.pdf, response.url, depth)
        if response.html is None:
            return SourcePage(response.url, depth, error="no_readable_text")
        return self._parse_html(response.html, response.url, depth)

    def _read_pdf(self, pdf: bytes, url: str, depth: int) -> SourcePage:
        """Reuse the first PDF version and retry only pages with recoverable errors."""
        saved = self._pdf_pages.get(url)
        if saved is None:
            fingerprint = sha256(pdf).digest()
            try:
                pages = extract_pdf_pages(pdf)
            except (RuntimeError, ValueError, OSError):
                return SourcePage(url, depth, error="pdf_extraction_failed")
            self._pdf_pages[url] = fingerprint, pages
        else:
            fingerprint, pages = saved
            retryable = any(page["error"] not in (None, "ocr_no_text") for page in pages)
            if retryable and sha256(pdf).digest() == fingerprint:
                try:
                    pages = extract_pdf_pages(pdf, saved_pages=pages)
                except (RuntimeError, ValueError, OSError):
                    # Keep previously recovered text when a retry cannot open the PDF.
                    pass
                self._pdf_pages[url] = fingerprint, pages

        error = None
        if any(page["error"] is not None for page in pages):
            error = "pdf_extraction_incomplete"
        elif not any(page["text"] for page in pages):
            error = "no_readable_text"
        return SourcePage(url, depth, error=error, pages=tuple(pages))

    def _parse_html(self, html: str, url: str, depth: int) -> SourcePage:
        text, links = _extract_html(html, url, self._document)
        if not text:
            return SourcePage(url, depth, error="no_readable_text")

        for target, metadata in links.items():
            if metadata.get("target_document"):
                continue
            link_id = self._link_ids.setdefault(target, str(len(self._link_ids) + 1))
            next_depth = depth + 1
            if link_id not in self._links or next_depth < self._links[link_id][1]:
                self._links[link_id] = (target, next_depth)
            metadata["id"] = link_id
        return SourcePage(url, depth, text, tuple(links.values()))


def collect_legal_information(primary_url: str | None = None, document_url: str | None = None):
    """Start the legal source collection for a technical document.
    Open an HTTP session for retrieving web sources and close it
    when the collection is finished.
    """
    document = _link_url("", document_url) if document_url else None
    if document is None:
        raise ValueError("Provide an absolute HTTPS document URL.")
    primary = _link_url("", primary_url) if primary_url is not None else None
    if primary_url is not None and primary is None:
        raise ValueError("Provide an absolute HTTPS source page URL.")
    return _collect_sources(primary, document)


@contextmanager
def _collect_sources(primary: str | None, document: str):
    """Open and close the web session for the validated URLs."""
    with open_public_web(timeout=WEB_REQUEST_TIMEOUT, blocked_url=document) as web:
        yield LegalCollector(web, primary, document)


def _extract_html(html: str, url: str, document_key: tuple[str, str]) -> tuple[str, dict[str, dict]]:
    """Extract readable text and link information from HTML."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "template", "noscript", "svg"]):
        tag.decompose()
    base = soup.find("base", href=True)
    base_url = (_link_url(url, base["href"]) or url) if base else url

    content = soup.body or soup
    links = {}
    for anchor in content.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href or href.startswith("#"):
            continue
        target = _link_url(base_url, href, document_key=document_key)
        if target is None or target == url:
            continue
        label = " ".join(anchor.stripped_strings)
        label = label or anchor.get("aria-label") or anchor.get("title") or ""
        metadata = links.setdefault(target, {"url": target, "labels": []})
        if label and label not in metadata["labels"]:
            metadata["labels"].append(label)

        if document_url_key(target) == document_key:
            metadata["target_document"] = True
            heading = anchor.find_previous(_HEADINGS)
            block = anchor.find_parent(_BLOCKS)
            context = {
                "label": label,
                "heading": " ".join(heading.stripped_strings) if heading else "",
                "text": " ".join(block.stripped_strings) if block else label,
            }
            contexts = metadata.setdefault("download_contexts", [])
            if context not in contexts:
                contexts.append(context)

    # Separate blocks and table cells without inserting spaces inside inline words.
    for anchor in content.find_all("a"):
        if getattr(anchor.previous_sibling, "name", None) == "a":
            anchor.insert_before("\0")
    for block in content.find_all(_BLOCKS):
        block.insert_before("\0")
        block.insert_after("\0")
    blocks = (" ".join(block.split()) for block in content.get_text().split("\0"))
    text = "\n".join(block for block in blocks if block)
    return text, links


def _link_url(base: str, href: str, *, document_key: tuple[str, str] | None = None) -> str | None:
    """Convert a link into an absolute HTTPS URL
    that can be used to retrieve a web source.
    """
    try:
        target = urljoin(base, href)
        encoded = encode_html_link_path_spaces(target, href) if document_key is not None else target
        validated_https_hostname(encoded)
        if encoded != target and document_url_key(encoded) != document_key:
            return None
        return page_url(encoded)
    except (UnsafeAddress, ValueError):
        return None
