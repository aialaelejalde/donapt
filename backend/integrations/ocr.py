"""Extract text from images using Tesseract OCR."""

import os
import shutil
import subprocess

from backend.integrations.processing_interruption import check_cancelled

from backend.settings import OCR_LANGUAGE


_OCR_ENVIRONMENT = ("SystemRoot", "TEMP", "TMP", "TMPDIR", "TESSDATA_PREFIX")


def recognize_text(image: bytes, *, timeout: float) -> tuple[str | None, str | None]:
    """Extract text from an image or return an OCR error code."""
    check_cancelled()
    try:
        executable = shutil.which("tesseract")
        if executable is None:
            return None, "ocr_unavailable"
        environment = {name: os.environ[name] for name in _OCR_ENVIRONMENT if name in os.environ}
        result = subprocess.run(
            [os.path.abspath(executable), "stdin", "stdout", "-l", OCR_LANGUAGE],
            input=image,
            capture_output=True,
            check=True,
            timeout=timeout,
            env=environment,
        )
        check_cancelled()
        return result.stdout.decode("utf-8"), None
    except FileNotFoundError:
        return None, "ocr_unavailable"
    except subprocess.TimeoutExpired:
        return None, "ocr_timeout"
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None, "ocr_failed"
