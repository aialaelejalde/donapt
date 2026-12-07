"""
Validates the structure, completeness and supporting evidence
of the legal interpretation returned by GPT.
"""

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
    """Check that GPT has correctly returned all six operations,
    with valid statuses, explanations and supporting citations.

    Return the six operation assessments if all checks pass.
    Otherwise, raise an error. This function does not verify whether
    GPT's legal interpretation is correct.
    """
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
        texts[(url, None)] = tuple(_normalize_whitespace(text) for text in fragments)
    if pdf_url is not None and pdf_pages is not None:
        for page, text in pdf_pages.items():
            texts[(pdf_url, page)] = (_normalize_whitespace(text),)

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

        for citation in evidence:
            _validate_citation(citation, texts, internal=pdf_url is not None)

    return rows


def _validate_citation(
    citation: object, texts: dict[tuple[str, int | None], tuple[str, ...]], *, internal: bool
) -> None:
    """Check that the text quoted by GPT actually appears in the
    specified web source or PDF page. Raise an error if the
    citation is invalid or the quoted text cannot be found.
    """
    fields = {"quote", "source_url", "page"} if internal else {"quote", "source_url"}
    if not isinstance(citation, dict) or citation.keys() != fields:
        raise ValueError("Invalid evidence fields.")

    url, quote, page = citation["source_url"], citation["quote"], citation.get("page")
    if not isinstance(url, str) or not isinstance(quote, str):
        raise ValueError("Evidence URL and quote must be text.")
    if page is not None and (type(page) is not int or page < 1):
        raise ValueError("Evidence page must be a positive integer or null.")

    quote = _normalize_whitespace(quote)
    if not quote or not any(quote in text for text in texts.get((url, page), ())):
        raise ValueError("Evidence does not match the cited source.")


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.split())
