"""Extract text from images using Tesseract OCR."""

import subprocess

from backend.integrations.processing_interruption import check_cancelled

from backend.settings import OCR_LANGUAGE


def recognize_text(image: bytes, *, timeout: float) -> tuple[str | None, str | None]:
    check_cancelled()
    try:
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", OCR_LANGUAGE],
            input=image,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
        return result.stdout.decode("utf-8"), None
    except FileNotFoundError:
        return None, "ocr_unavailable"
    except subprocess.TimeoutExpired:
        return None, "ocr_timeout"
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None, "ocr_failed"
