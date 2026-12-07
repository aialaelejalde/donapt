"""
Uses GPT to interpret the collected legal information and
identify restrictions and conditions applicable to the intended uses.
"""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from backend.integrations.openai import create_response
from backend.integrations.pdf_extraction import extract_pdf_pages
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


_WEB_PROMPT = Path(__file__).with_name("prompts") / "legal_review_web.txt"
_PDF_PROMPT = _WEB_PROMPT.with_name("legal_review_pdf.txt")


@dataclass(frozen=True)
class WebReview:

    decision: str
    operations: list[dict] | None
    sources: dict[str, dict]
    error: str | None = None


@dataclass(frozen=True)
class PdfReview:
    
    decision: str
    operations: list[dict] | None = None
    error: str | None = None
    pages: list[dict] | None = None


def interpret_web_review(primary_url: str | None, document_url: str) -> WebReview:
    """Coordinate the legal review of web sources using GPT
    before downloading the technical document.
    """
    with collect_legal_information(primary_url, document_url) as collector:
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
            )

        instructions = _WEB_PROMPT.read_text(encoding="utf-8")
        available_ids = collector.available_link_ids()
        context = [{
            "role": "user",
            "content": json.dumps({
                "target_document": document_url,
                "primary": primary_source,
                "available_link_ids": available_ids,
            }, ensure_ascii=False),
        }]

        try:
            for turn in range(1, LEGAL_MAX_WEB_GENERATIONS + 1):
                tools = [_READ_PAGES] if available_ids and turn < LEGAL_MAX_WEB_GENERATIONS else []
                response = create_response({
                    "model": LEGAL_MODEL,
                    "reasoning": {"effort": LEGAL_REASONING_EFFORT},
                    "instructions": instructions,
                    "input": context,
                    "max_output_tokens": LEGAL_MAX_OUTPUT_TOKENS,
                    "include": ["reasoning.encrypted_content"],
                    "text": {"format": _WEB_FORMAT},
                    "tools": tools,
                    "parallel_tool_calls": False,
                })
                output = _completed_output(response)
                calls = [item for item in output if item["type"] == "function_call"]
                if not calls:
                    operations = validate_assessment(_read_assessment(output), _readable_texts(sources))
                    return WebReview(decide_web_review(operations), operations, sources)

                if not tools or len(calls) != 1:
                    raise ValueError("Unexpected call to the web navigation tool.")
                call_id, link_ids = _read_link_request(calls[0])
                results = collector.read_pages(link_ids)
                for result in results:
                    url = result.get("url")
                    if url is None:
                        continue
                    error = result["error"]
                    previous = sources.get(url)
                    if previous is not None and previous["error"] is None:
                        continue
                    if error is None or (
                        result["pages"] and (previous is None or not _readable_texts({url: previous}))
                    ):
                        sources[url] = result
                    elif error not in {"already_visited", "depth_limit", "page_limit"}:
                        sources.setdefault(url, result)

                available_ids = collector.available_link_ids()
                context.extend(output)
                context.append({
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps({
                        "results": results,
                        "available_link_ids": available_ids,
                    }, ensure_ascii=False),
                })
        except (ValueError, RuntimeError) as error:
            return WebReview(decide_web_review(None), None, sources, str(error))

        return WebReview(decide_web_review(None), None, sources, "Web review did not finish.")


def interpret_pdf_review(web_review: WebReview, document_url: str, pdf: bytes) -> PdfReview:
    """Coordinate the internal legal review of the technical PDF
    using GPT and the previously collected web sources.
    """
    web_decision = web_review.decision
    if web_decision != "internal_review_required":
        return PdfReview(
            decide_pdf_review(web_decision, None, pdf_text_available=False),
            error=web_review.error,
        )

    try:
        extracted = extract_pdf_pages(pdf)
    except (RuntimeError, ValueError):
        return PdfReview(
            decide_pdf_review(web_decision, None, pdf_text_available=False),
            error="pdf_extraction_failed",
        )

    if any(page["error"] is not None for page in extracted):
        return PdfReview(
            decide_pdf_review(
                web_decision, None, pdf_text_available=any(page["text"] for page in extracted),
                pdf_extraction_incomplete=True,
            ),
            error="pdf_extraction_incomplete",
        )
    if not any(page["text"] for page in extracted):
        return PdfReview(
            decide_pdf_review(web_decision, None, pdf_text_available=False),
            error="no_readable_text",
        )

    selected_pages = select_legal_pages(extracted)
    instructions = _PDF_PROMPT.read_text(encoding="utf-8")
    try:
        response = create_response({
            "model": LEGAL_MODEL,
            "reasoning": {"effort": LEGAL_REASONING_EFFORT},
            "instructions": instructions,
            "input": json.dumps({
                "pdf": {
                    "url": document_url,
                    "pages": selected_pages,
                },
                "web_sources": list(web_review.sources.values()),
            }, ensure_ascii=False),
            "max_output_tokens": LEGAL_MAX_OUTPUT_TOKENS,
            "text": {"format": _PDF_FORMAT},
        })
        output = _completed_output(response)
        if any(item["type"] == "function_call" for item in output):
            raise ValueError("The PDF review does not allow tool calls.")
        operations = validate_assessment(
            _read_assessment(output),
            _readable_texts(web_review.sources),
            pdf_url=document_url,
            pdf_pages={page["page"]: page["text"] for page in selected_pages},
        )
    except (ValueError, RuntimeError) as error:
        return PdfReview(
            decide_pdf_review(web_decision, None, pdf_text_available=True),
            error=str(error),
        )
    decision = decide_pdf_review(web_decision, operations, pdf_text_available=True)
    return PdfReview(decision, operations, pages=extracted if decision == "authorized" else None)


def _strict_object(properties: dict) -> dict:
    """Define the exact fields GPT must provide in a JSON object."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_TEXT = {"type": "string"}
_READ_PAGES = {
    "type": "function",
    "name": "read_pages",
    "description": "Read the requested legal sources by their available link IDs.",
    "strict": True,
    "parameters": _strict_object({"link_ids": {"type": "array", "items": _TEXT}}),
}


def _assessment_format(*, internal: bool) -> dict:
    """Define the JSON response format required from GPT
    for the web or internal PDF review.
    """
    citation_fields = {"quote": _TEXT, "source_url": _TEXT}
    if internal:
        citation_fields["page"] = {"type": ["integer", "null"]}
    return {
        "type": "json_schema",
        "name": "legal_review",
        "strict": True,
        "schema": _strict_object({
            "operations": {"type": "array", "items": _strict_object({
                "operation": {"type": "string", "enum": list(OPERATIONS)},
                "status": {"type": "string", "enum": list(STATUSES)},
                "explanation": _TEXT,
                "evidence": {"type": "array", "items": _strict_object(citation_fields)},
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


def _completed_output(response: dict) -> list[dict]:
    """Check that OpenAI has returned a complete response
    that can be used for legal review.
    """
    output = response.get("output")
    if response.get("status") != "completed" or not isinstance(output, list) or not output:
        raise ValueError("OpenAI did not complete the legal review response.")
    if any(
        not isinstance(item, dict) or item.get("type") not in ("reasoning", "message", "function_call")
        for item in output
    ):
        raise ValueError("Unexpected item in the legal review response.")
    return output


def _read_link_request(call: dict) -> tuple[str, list[str]]:
    """Extract the IDs of the web sources GPT wants to consult."""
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


def _read_assessment(output: list[dict]) -> object:
    """Extract the legal assessment from GPT's response
    and convert it into Python data.
    """
    parts = []
    for item in output:
        if item["type"] != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            raise ValueError("Invalid legal assessment message.")
        for part in content:
            if (
                not isinstance(part, dict)
                or part.get("type") != "output_text"
                or not isinstance(part.get("text"), str)
            ):
                raise ValueError("OpenAI did not return a legal assessment.")
            parts.append(part["text"])
    return json.loads("".join(parts))
