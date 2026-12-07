"""
Builds and runs technical document searches,
filters URLs and obtains document candidates.
"""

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


def build_document_queries(
    manufacturer: str, model: str, variant: str | None = None
) -> tuple[str, ...]:
    """Build the four queries in order."""
    equipment = f"{manufacturer} {model}"
    if variant:
        equipment = f"{equipment} {variant}"
    return tuple(f"{equipment} {suffix}" for suffix in _QUERY_SUFFIXES)


def search_documents(query: str, model: str) -> list[DocumentCandidate]:
    """Run one Exa query and find document candidates with source pages."""
    eligible_urls = {}
    for result in search_exa(query):
        url = result["url"]
        if is_eligible_url(url):
            eligible_urls.setdefault(url_deduplication_key(url), url)
    if not eligible_urls:
        return []
    return discover_document_candidates(list(eligible_urls.values()), model)
