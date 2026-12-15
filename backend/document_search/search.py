"""
Builds and runs technical document searches,
filters URLs and obtains document candidates.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from backend.document_search.provenance import (
    DocumentCandidate,
    discover_document_candidates,
    inspection_failures,
    is_eligible_url,
    url_deduplication_key,
)
from backend.integrations.exa import search_exa

_QUERY_SUFFIXES = (
    "technical specifications instructions for use operator manual service manual PDF",
    "service manual PDF",
    "technical specifications datasheet PDF",
    "instructions for use operator manual PDF",
)
_search_results: ContextVar[dict[tuple[str, str], list[str]] | None] = ContextVar("search_results", default=None)


@contextmanager
def retain_search_results(results: dict[tuple[str, str], list[str]]) -> Iterator[None]:
    """Keep search results if retrieving their source pages fails."""
    token = _search_results.set(results)
    try:
        yield
    finally:
        _search_results.reset(token)


def build_document_queries(
    manufacturer: str, model: str
) -> tuple[str, ...]:
    """Build the four queries in order."""
    equipment = f"{manufacturer} {model}"
    return tuple(f"{equipment} {suffix}" for suffix in _QUERY_SUFFIXES)


def search_documents(query: str, model: str) -> list[DocumentCandidate]:
    """Find document candidates for one search query."""
    saved = _search_results.get()
    key = (query, model)
    urls = saved.get(key) if saved is not None else None
    if urls is None:
        eligible_urls: dict[tuple[str, str, str], str] = {}
        for result in search_exa(query):
            url = result["url"]
            if is_eligible_url(url):
                eligible_urls.setdefault(url_deduplication_key(url), url)
        urls = list(eligible_urls.values())
        if saved is not None:
            saved[key] = urls
    candidates = discover_document_candidates(urls, model) if urls else []
    if saved is not None and not inspection_failures.get():
        saved.pop(key, None)
    return candidates
