"""Validate legal review results and their supporting quotes."""

import re


OPERATIONS = (
    "AUTOMATED_ACCESS",
    "DOWNLOAD",
    "TEMPORARY_STORAGE",
    "LOCAL_PROCESSING",
    "AI_PROCESSING",
    "REPORT_GENERATION",
)
STATUSES = ("ALLOWED", "RESTRICTED", "UNCERTAIN")


def validate_assessment(
    assessment: object,
    web_sources: dict[str, str | list[str]],
    *,
    pdf_url: str | None = None,
    pdf_pages: dict[int, str] | None = None,
) -> list[dict]:
    """Check all six operations and their supporting quotes."""
    if not isinstance(assessment, dict) or assessment.keys() != {"operations"}:
        raise ValueError("Expected an object with only the operations field.")
    rows = assessment["operations"]
    if not isinstance(rows, list) or len(rows) != len(OPERATIONS):
        raise ValueError("Expected one assessment for each of the six operations.")
    if (pdf_url is None) != (pdf_pages is None):
        raise ValueError("Provide both the PDF URL and its page texts for internal review.")

    texts: dict[tuple[str, int | None], tuple[str, ...]] = {}
    for url, source in web_sources.items():
        fragments = [source] if isinstance(source, str) else source
        texts[(url, None)] = tuple(fragments)
    if pdf_url is not None and pdf_pages is not None:
        for page, text in pdf_pages.items():
            texts[(pdf_url, page)] = (text,)

    validated = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {
            "operation", "status", "explanation", "evidence"
        }:
            raise ValueError("Invalid operation fields.")

        operation = row["operation"]
        if operation not in OPERATIONS or operation in seen:
            raise ValueError("Unknown or repeated operation.")
        seen.add(operation)

        status, explanation, evidence = row["status"], row["explanation"], row["evidence"]
        if status not in STATUSES:
            raise ValueError("Invalid operation status.")
        if not isinstance(explanation, str) or not explanation.strip():
            raise ValueError("Each operation needs an explanation.")
        if not isinstance(evidence, list):
            raise ValueError("Expected an evidence list.")
        if status in ("RESTRICTED", "UNCERTAIN") and not evidence:
            raise ValueError(f"{status.title()} operations require at least one citation.")

        validated.append({**row, "evidence": [
            _validate_citation(citation, texts, internal=pdf_url is not None) for citation in evidence
        ]})

    return validated


def _validate_citation(
    citation: object, texts: dict[tuple[str, int | None], tuple[str, ...]], *, internal: bool
) -> dict:
    """Validate a citation and return the original quote from the source."""
    fields = {"quote", "source_url", "page"} if internal else {"quote", "source_url"}
    if not isinstance(citation, dict) or citation.keys() != fields:
        raise ValueError("Invalid evidence fields.")

    url, quote, page = citation["source_url"], citation["quote"], citation.get("page")
    if not isinstance(url, str) or not isinstance(quote, str):
        raise ValueError("Evidence URL and quote must be text.")
    if page is not None and (type(page) is not int or page < 1):
        raise ValueError("Evidence page must be a positive integer or null.")

    words = quote.split()
    if words:
        pattern = re.compile(r"\s+".join(map(re.escape, words)))
        for text in texts.get((url, page), ()):
            match = pattern.search(text)
            if match:
                return {**citation, "quote": match.group()}
    raise ValueError("Evidence does not match the cited source.")
