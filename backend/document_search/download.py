"""Download technical PDFs into memory."""

from backend.integrations.public_web import PageResponse, open_public_web
from backend.settings import WEB_REQUEST_TIMEOUT


def download_pdf(document_url: str) -> PageResponse:
    """Download a PDF into memory without following redirects."""
    with open_public_web(timeout=WEB_REQUEST_TIMEOUT, follow_redirects=False) as web:
        response = web.fetch(document_url)

    if response.error is not None:
        return response
    if not response.pdf:
        return PageResponse(response.url, error="expected_pdf")
    return response
