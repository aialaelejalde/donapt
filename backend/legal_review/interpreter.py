"""Use an AI model to interpret legal information and identify
restrictions and conditions for the intended uses."""

import json
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from itertools import count
from pathlib import Path

from backend.integrations.openai import (
    OpenAIRequestError, completed_output, create_response, metered_response, read_output_json, strict_object,
)
from backend.integrations.pdf_isolation import extract_pages as extract_pdf_pages
from backend.integrations.processing_interruption import check_cancelled
from backend.legal_review.collector import collect_legal_information
from backend.legal_review.decision import decide_pdf_review, decide_web_review
from backend.legal_review.page_selection import select_legal_pages
from backend.legal_review.validator import OPERATIONS, STATUSES, validate_assessment
from backend.settings import (
    LEGAL_MAX_OUTPUT_TOKENS,
    LEGAL_MAX_WEB_GENERATIONS,
    LEGAL_MODEL,
    LEGAL_REASONING_EFFORT,
)

_web_generations = ContextVar("legal_web_generations", default=None)


@contextmanager
def retain_web_generations(generations):
    token = _web_generations.set(generations)
    try:
        yield
    finally:
        _web_generations.reset(token)


_WEB_PROMPT = Path(__file__).with_name("prompts") / "legal_review_web.txt"
_PDF_PROMPT = _WEB_PROMPT.with_name("legal_review_pdf.txt")
_FINAL_WEB_INPUT_NOTE = (
    "\n\nIn this final turn, web_sources contains the collected evidence. "
    "Each web_references group lists the source URLs where its links appeared. "
    "A link is not evidence of what an unread destination says."
)


@dataclass(frozen=True)
class WebReview:
    """Store the results of the web legal review."""

    decision: str
    operations: list[dict] | None
    sources: dict[str, dict]
    error: str | None = None
    error_code: str | None = None
    provider_status: int | None = None


@dataclass(frozen=True)
class PdfReview:
    """Store the results of the internal PDF legal review."""
    
    decision: str
    operations: list[dict] | None = None
    error: str | None = None
    pages: list[dict] | None = None
    error_code: str | None = None
    page_errors: tuple[tuple[int, str], ...] = ()
    provider_status: int | None = None


def interpret_web_review(primary_url: str | None, document_url: str) -> WebReview:
    """Review legal information from web sources using an AI model
    before downloading the technical document."""
    collection = collect_legal_information(primary_url, document_url)
    with ExitStack() as stack:
        try:
            collector = stack.enter_context(collection)
        except (ValueError, RuntimeError, OSError) as error:
            return WebReview("technical_unavailable", None, {}, str(error), "source_read_failed")
        primary = collector.primary
        primary_source = asdict(primary)
        sources = {}
        if primary.url is not None and primary.error != "source_page_missing":
            sources[primary.url] = primary_source
        if not _readable_texts(sources):
            return WebReview(
                decide_web_review(None, primary_unavailable=primary.error != "source_page_missing"),
                None,
                sources,
                primary.error,
                primary.error or "no_readable_text",
            )

        try:
            instructions = _WEB_PROMPT.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return WebReview("technical_unavailable", None, sources,
                             "The legal instructions could not be loaded.", "prompt_unavailable")
        available_ids = collector.available_link_ids()
        initial = {
            "target_document": document_url,
            "primary": primary_source,
            "available_link_ids": available_ids,
        }
        history = []

        error_code = "generation_failed"
        try:
            for turn in count(1):
                check_cancelled()
                final_turn = turn >= LEGAL_MAX_WEB_GENERATIONS
                tools = [_READ_PAGES] if available_ids and not final_turn else []
                error_code = "generation_failed"
                payload = {
                    "model": LEGAL_MODEL,
                    "reasoning": {"effort": LEGAL_REASONING_EFFORT},
                    "instructions": instructions + _FINAL_WEB_INPUT_NOTE if final_turn else instructions,
                    "input": _web_context(initial, history, sources if final_turn else None),
                    "max_output_tokens": LEGAL_MAX_OUTPUT_TOKENS,
                    "include": ["reasoning.encrypted_content"],
                    "text": {"format": _WEB_FORMAT},
                    "tools": tools,
                    "parallel_tool_calls": False,
                }
                generations = _web_generations.get()
                saved = generations.get(turn) if generations is not None else None
                if saved is not None and saved[0] == payload:
                    response = saved[1]
                else:
                    response = metered_response(payload, create_response)
                    if generations is not None:
                        generations[turn] = (payload, response)
                error_code = "response_invalid"
                output = completed_output(response)
                calls = [item for item in output if item["type"] == "function_call"]
                if not calls:
                    assessment = read_output_json(output)
                    error_code = "assessment_invalid"
                    operations = validate_assessment(assessment, _readable_texts(sources))
                    return WebReview(decide_web_review(operations), operations, sources)

                if not tools or len(calls) != 1:
                    raise ValueError("Unexpected call to the web navigation tool.")
                call_id, link_ids = _read_link_request(calls[0])
                error_code = "source_read_failed"
                results = collector.read_pages(link_ids)
                for result in results:
                    url = result.get("url")
                    if url is None:
                        continue
                    error = result["error"]
                    previous = sources.get(url)
                    if previous is not None and previous["error"] is None:
                        continue
                    if error is None or (error == "pdf_extraction_incomplete" and result["pages"]):
                        sources[url] = result
                    elif error not in {"already_visited", "depth_limit", "page_limit"}:
                        sources.setdefault(url, result)

                available_ids = collector.available_link_ids()
                history.extend(output)
                history.append({
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": {"results": results, "available_link_ids": available_ids},
                })
        except OpenAIRequestError as error:
            return WebReview("technical_unavailable", None, sources, str(error), error.code, error.status)
        except (ValueError, RuntimeError, OSError) as error:
            return WebReview("technical_unavailable", None, sources, str(error), error_code)


def interpret_pdf_review(
    web_review: WebReview, document_url: str, pdf: bytes, *,
    saved_pages: list[dict] | None = None, keep_pages: Callable[[list[dict]], None] | None = None,
) -> PdfReview:
    """Review legal information inside the PDF using an AI model
    and the previously collected web sources."""
    web_decision = web_review.decision
    if web_decision != "internal_review_required":
        return PdfReview(
            decide_pdf_review(web_decision, None),
            error=web_review.error,
            error_code=web_review.error_code,
            provider_status=web_review.provider_status,
        )

    try:
        if saved_pages is None:
            extracted = extract_pdf_pages(pdf)
        elif any(page["error"] not in (None, "ocr_no_text") for page in saved_pages):
            extracted = extract_pdf_pages(pdf, saved_pages=saved_pages)
        else:
            extracted = saved_pages
    except (RuntimeError, ValueError, OSError):
        return PdfReview(
            "technical_unavailable",
            error="pdf_extraction_failed",
            error_code="pdf_extraction_failed",
        )

    if keep_pages is not None:
        keep_pages(extracted)
    page_errors = tuple(
        (page["page"], page["error"]) for page in extracted if page["error"] is not None
    )
    if page_errors:
        technical_failure = any(code != "ocr_no_text" for _, code in page_errors)
        return PdfReview(
            "technical_unavailable" if technical_failure else "verification_incomplete",
            error="pdf_extraction_incomplete",
            error_code="pdf_extraction_incomplete",
            page_errors=page_errors,
        )
    if not any(page["text"] for page in extracted):
        return PdfReview(
            "technical_unavailable",
            error="no_readable_text",
            error_code="no_readable_text",
        )

    selected_pages = select_legal_pages(extracted)
    web_sources, web_references = _project_web_evidence(web_review.sources)
    try:
        instructions = _PDF_PROMPT.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return PdfReview("technical_unavailable", error="The legal instructions could not be loaded.",
                         error_code="prompt_unavailable")
    error_code = "generation_failed"
    try:
        payload = {
            "model": LEGAL_MODEL,
            "reasoning": {"effort": LEGAL_REASONING_EFFORT},
            "instructions": instructions,
            "input": json.dumps({
                "pdf": {
                    "url": document_url,
                    "pages": selected_pages,
                },
                "web_assessment": web_review.operations,
                "web_sources": list(web_sources.values()),
                "web_references": web_references,
            }, ensure_ascii=False, separators=(",", ":")),
            "max_output_tokens": LEGAL_MAX_OUTPUT_TOKENS,
            "text": {"format": _PDF_FORMAT},
        }
        response = metered_response(payload, create_response)
        error_code = "response_invalid"
        output = completed_output(response)
        if any(item["type"] == "function_call" for item in output):
            raise ValueError("The PDF review does not allow tool calls.")
        assessment = read_output_json(output)
        error_code = "assessment_invalid"
        operations = validate_assessment(
            assessment,
            _readable_texts(web_sources),
            pdf_url=document_url,
            pdf_pages={page["page"]: page["text"] for page in selected_pages},
        )
    except OpenAIRequestError as error:
        return PdfReview("technical_unavailable", error=str(error), error_code=error.code,
                         provider_status=error.status)
    except (ValueError, RuntimeError, OSError) as error:
        return PdfReview(
            "technical_unavailable",
            error=str(error),
            error_code=error_code,
        )
    decision = decide_pdf_review(web_decision, operations)
    return PdfReview(decision, operations, pages=extracted if decision == "authorized" else None)


def _web_context(initial: dict, history: list[dict], final_sources: dict[str, dict] | None) -> list[dict]:
    """Build the input for each web review request."""
    final = final_sources is not None
    separators = (",", ":") if final else None
    content = initial
    if final_sources is not None:
        web_sources, web_references = _project_web_evidence(final_sources)
        content = {
            "target_document": initial["target_document"],
            "primary_url": initial["primary"]["url"],
            "web_sources": list(web_sources.values()),
            "web_references": web_references,
        }

    items = [{"role": "user", "content": json.dumps(content, ensure_ascii=False, separators=separators)}]
    for item in history:
        if item["type"] == "function_call_output":
            output = item["output"]
            if final:
                output = {"results": [
                    {key: result[key] for key in ("url", "error") if key in result}
                    for result in output["results"]
                ]}
            item = {**item, "output": json.dumps(output, ensure_ascii=False, separators=separators)}
        items.append(item)
    return items


def _project_web_evidence(sources: dict[str, dict]) -> tuple[dict[str, dict], list[dict]]:
    """Remove navigation metadata and group duplicate links while
    preserving source text and link origins."""
    projected = {}
    references = {}
    for url, source in sources.items():
        evidence = {key: value for key, value in source.items() if key not in {"id", "depth", "links"}}
        download_links = []
        for link in source.get("links", ()):
            reference = {key: value for key, value in link.items() if key != "id"}
            if reference.get("target_document"):
                download_links.append(reference)
                continue
            key = json.dumps(reference, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            _, origins = references.setdefault(key, (reference, {}))
            origins[url] = None
        if download_links:
            evidence["download_links"] = download_links
        projected[url] = evidence

    links_by_origins = {}
    for reference, origins in references.values():
        links_by_origins.setdefault(tuple(origins), []).append(reference)
    return projected, [
        {"source_urls": origins, "links": links} for origins, links in links_by_origins.items()
    ]


_TEXT = {"type": "string"}
_READ_PAGES = {
    "type": "function",
    "name": "read_pages",
    "description": "Read the requested legal sources by their available link IDs.",
    "strict": True,
    "parameters": strict_object({"link_ids": {"type": "array", "items": _TEXT}}),
}


def _assessment_format(*, internal: bool) -> dict:
    """Define the JSON response format for the web or internal PDF review."""
    citation_fields = {"quote": _TEXT, "source_url": _TEXT}
    if internal:
        citation_fields["page"] = {"type": ["integer", "null"]}
    return {
        "type": "json_schema",
        "name": "legal_review",
        "strict": True,
        "schema": strict_object({
            "operations": {"type": "array", "items": strict_object({
                "operation": {"type": "string", "enum": list(OPERATIONS)},
                "status": {"type": "string", "enum": list(STATUSES)},
                "explanation": _TEXT,
                "evidence": {"type": "array", "items": strict_object(citation_fields)},
            })},
        }),
    }


_WEB_FORMAT = _assessment_format(internal=False)
_PDF_FORMAT = _assessment_format(internal=True)


def _readable_texts(sources: dict[str, dict]) -> dict[str, str | list[str]]:
    """Group readable source texts by URL, keeping PDF pages separate."""
    texts = {}
    for url, source in sources.items():
        if source["text"]:
            texts[url] = source["text"]
        elif page_texts := [page["text"] for page in source.get("pages", ()) if page["text"]]:
            texts[url] = page_texts
    return texts


def _read_link_request(call: dict) -> tuple[str, list[str]]:
    """Extract the IDs of the web sources requested by the AI model."""
    call_id, arguments = call.get("call_id"), call.get("arguments")
    if call.get("name") != "read_pages" or not isinstance(call_id, str) or not call_id:
        raise ValueError("Invalid web navigation call.")
    if not isinstance(arguments, str):
        raise ValueError("Invalid web navigation arguments.")
    arguments = json.loads(arguments)
    if not isinstance(arguments, dict) or arguments.keys() != {"link_ids"}:
        raise ValueError("Expected only link IDs in the web navigation call.")
    link_ids = arguments["link_ids"]
    if not isinstance(link_ids, list) or not all(isinstance(link_id, str) for link_id in link_ids):
        raise ValueError("Expected a list of link IDs.")
    return call_id, link_ids
