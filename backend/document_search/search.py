"""
Builds and runs technical document searches,
filters URLs and obtains document candidates.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from backend.document_search.provenance import (
    DocumentCandidate,
    discover_document_candidates,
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
_search_results: ContextVar[dict[tuple[str, str], list[dict]] | None] = ContextVar("search_results", default=None)


@contextmanager
def retain_search_results(results: dict[tuple[str, str], list[dict]]):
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
    """Run one Exa query and find document candidates with source pages."""
    eligible_urls = {}
    saved = _search_results.get()
    key = (query, model)
    results = saved.get(key) if saved is not None else None
    if results is None:
        results = search_exa(query)
        if saved is not None:
            saved[key] = results
    for result in results:
        url = result["url"]
        if is_eligible_url(url):
            eligible_urls.setdefault(url_deduplication_key(url), url)
    candidates = discover_document_candidates(list(eligible_urls.values()), model) if eligible_urls else []
    if saved is not None:
        saved.pop(key, None)
    return candidates
