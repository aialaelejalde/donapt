"""Extracts text from PDF documents."""

import logging
from contextlib import ExitStack
from math import ceil, sqrt
from time import monotonic
from unicodedata import category

import pymupdf

from backend.integrations.ocr import recognize_text
from backend.integrations.processing_interruption import check_cancelled
from backend.settings import (
    OCR_CORRUPTION_THRESHOLD,
    OCR_DOCUMENT_TIMEOUT,
    OCR_MAX_IMAGE_PIXELS,
    OCR_MIN_CORRUPTION_LENGTH,
    OCR_PAGE_TIMEOUT,
    OCR_TARGET_DPI,
)


_LOGGER = logging.getLogger(__name__)
_WHITE_BLOCK = memoryview(b"\xff" * 65_536).cast("Q")


def extract_pdf_pages(pdf: bytes, *, saved_pages: list[dict] | None = None) -> list[dict]:
    """Extract text from each PDF page and record its source or error. Reuse saved pages from the same PDF in their original order."""
    check_cancelled()
    pages = []
    ocr_time_left = float(OCR_DOCUMENT_TIMEOUT)
    started = monotonic()

    def report_timing() -> None:
        _LOGGER.info("PDF text processing took %.3f s; OCR/rendering subset took %.3f s",
                     monotonic() - started, OCR_DOCUMENT_TIMEOUT - ocr_time_left)

    with ExitStack() as stack:
        stack.callback(report_timing)
        document = stack.enter_context(pymupdf.open(stream=pdf, filetype="pdf"))
        if not document.is_pdf:
            raise ValueError("Expected a PDF document.")
        for index in range(document.page_count):
            check_cancelled()
            if saved_pages is not None and saved_pages[index]["error"] in (None, "ocr_no_text"):
                pages.append(saved_pages[index])
                continue
            result = {"page": index + 1, "text": None, "origin": None, "error": None}
            pages.append(result)
            try:
                page = document[index]
            except (RuntimeError, ValueError):
                result["error"] = "page_extraction_failed"
                continue
            try:
                native_text = page.get_text("text", sort=False)
            except (RuntimeError, ValueError):
                native_text = None
            check_cancelled()

            if native_text is not None and native_text.strip() and not _is_corrupt(native_text):
                result.update(text=_normalize_lines(native_text), origin="native")
                continue

            if ocr_time_left <= 0:
                result["error"] = "ocr_document_timeout"
                continue
            started = monotonic()
            try:
                pixmap = _render_page(page)
                check_cancelled()
                if native_text is not None and not native_text.strip() and _is_white_image(pixmap):
                    result.update(text="", origin="native")
                    continue

                image = pixmap.tobytes("png")
                check_cancelled()
                remaining = ocr_time_left - (monotonic() - started)
                if remaining <= 0:
                    result["error"] = "ocr_document_timeout"
                    continue
                text, error = recognize_text(image, timeout=min(OCR_PAGE_TIMEOUT, remaining))
                check_cancelled()
                if error is not None:
                    result["error"] = error
                elif not text or not text.strip():
                    result["error"] = "ocr_no_text"
                else:
                    result.update(text=_normalize_lines(text), origin="ocr")
            except (RuntimeError, ValueError):
                result["error"] = "page_render_failed"
            finally:
                ocr_time_left -= monotonic() - started
    return pages


def _is_white_image(pixmap: pymupdf.Pixmap) -> bool:
    """Check whether all image pixels are white without copying the image."""
    samples = pixmap.samples_mv
    end = len(samples) - len(samples) % _WHITE_BLOCK.itemsize
    words = samples[:end].cast("Q")
    tail = samples[end:]
    return all(
        words[offset:offset + len(_WHITE_BLOCK)] == _WHITE_BLOCK[:len(words) - offset]
        for offset in range(0, len(words), len(_WHITE_BLOCK))
    ) and tail == b"\xff" * len(tail)


def _is_corrupt(text: str) -> bool:
    """Check native text for corruption."""
    if len(text) < OCR_MIN_CORRUPTION_LENGTH:
        return False
    anomalous = sum(
        char == "\ufffd" or (category(char) == "Cc" and char not in "\t\r\n\f\v")
        for char in text
    )
    return anomalous / len(text) > OCR_CORRUPTION_THRESHOLD


def _render_page(page: pymupdf.Page) -> pymupdf.Pixmap:
    """Render a grayscale image, reducing the scale before allocating large pages."""
    rect = page.rect
    scale = OCR_TARGET_DPI / 72
    width, height = ceil(rect.width * scale), ceil(rect.height * scale)
    if width * height > OCR_MAX_IMAGE_PIXELS:
        factor = sqrt(OCR_MAX_IMAGE_PIXELS / (width * height))
        width = min(OCR_MAX_IMAGE_PIXELS, max(1, int(width * factor)))
        height = min(OCR_MAX_IMAGE_PIXELS, max(1, int(height * factor)))
        scale = min(scale, width / rect.width, height / rect.height)
    return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY)


def _normalize_lines(text: str) -> str:
    return "\n".join(" ".join(line.split()) for line in text.splitlines())
