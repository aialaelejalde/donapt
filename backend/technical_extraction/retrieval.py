"""Select and prepare relevant documentary evidence for technical extraction
using lexical and semantic retrieval, table reconstruction, and token budgeting.
"""


from collections import defaultdict
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
import logging
import re
from time import monotonic

import pymupdf

from backend.document_search.collection import AuthorizedDocument
from backend.integrations import pdf_isolation
from backend.integrations.temporary_process import WorkerError, run_timed as _run_timed
from backend.settings import (
    TECHNICAL_BM25_TIMEOUT, TECHNICAL_INPUT_TOKENS, TECHNICAL_SEMANTIC_TIMEOUT, TECHNICAL_TABLE_TIMEOUT,
    WEB_MAX_PDF_BYTES,
)
from backend.technical_extraction.catalogue import RETRIEVAL_QUERIES
from backend.technical_extraction.validation import DocumentarySource


MINILM_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
_LOGGER = logging.getLogger(__name__)
_CHUNK_TOKENS = 192
_CHUNK_OVERLAP = 48
_RANK_DEPTH = 50
_RRF_K = 60
_PAGES_PER_TOPIC = 2
_WORD = re.compile(r"[^\W_]+", re.UNICODE)

_PageKey = tuple[str, int]
_Rankings = dict[str, tuple[tuple[int, ...], ...]]


@dataclass(frozen=True)
class _Page:
    number: int
    text: str
    tables: tuple[tuple[tuple[str | None, ...], ...], ...] = ()


@dataclass(frozen=True)
class _Document:
    identifier: str
    pages: tuple[_Page, ...]


@dataclass(frozen=True)
class PreparedRetrieval:
    """Budget-verified pages and the separate original-text evidence boundary."""

    documents: tuple[_Document, ...]
    evidence: dict[str, DocumentarySource]
    input_tokens: int | None
    diagnostics: tuple[str, ...] = ()
    document_urls: tuple[tuple[str, str], ...] = ()

    def payload(self) -> list[dict]:
        """Build the document data for token counting and extraction."""
        return _payload(self.documents)


class RetrievalError(RuntimeError):
    """Raised when the retrieval process fails or exceeds the token budget."""


def prepare_retrieval(
    documents: Sequence[AuthorizedDocument],
    model: str,
    *,
    count_tokens: Callable[[list[dict]], int],
    max_tokens: int = TECHNICAL_INPUT_TOKENS,
    checkpoints: dict | None = None,
) -> PreparedRetrieval:
    """Prepare authorized document content within the input token budget."""
    if not documents:
        return PreparedRetrieval((), {}, None)
    if max_tokens <= 0:
        raise ValueError("The token budget must be positive")

    diagnostics: list[str] = []
    saved = checkpoints if checkpoints is not None else {}
    original, document_urls = _original_documents(documents)
    started = monotonic()
    try:
        full = saved.get("tables")
        if full is None:
            full = _with_tables(original, documents, diagnostics)
            if not diagnostics:
                saved["tables"] = full
    finally:
        _LOGGER.info("Technical table reconstruction took %.3f s", monotonic() - started)
    tokens = _count(full, count_tokens)
    if tokens <= max_tokens:
        return _prepared(original, full, tokens, diagnostics, document_urls)

    queries = tuple(query.for_model(model) for query in RETRIEVAL_QUERIES)
    lexical = _saved_rankings(saved, _bm25, original, tuple(query[0] for query in queries),
                              TECHNICAL_BM25_TIMEOUT, "BM25", diagnostics)
    semantic = _saved_rankings(saved, _semantic, original, tuple(query[1] for query in queries),
                               TECHNICAL_SEMANTIC_TIMEOUT, "Semantic retrieval", diagnostics)

    failed = {doc.identifier for doc in original if doc.identifier not in lexical and doc.identifier not in semantic}
    if len(failed) == len(original):
        if full != original:
            tokens = _count(original, count_tokens)
            if tokens <= max_tokens:
                diagnostics.append("Using full original text without reconstructed tables")
                return _prepared(original, original, tokens, diagnostics, document_urls)
        raise RetrievalError("Both retrieval methods failed and the full collection exceeds the budget; "
                             "retrieval coverage is unavailable")

    missing = {doc.identifier for doc in original
               if not any(lexical.get(doc.identifier, ())) and not any(semantic.get(doc.identifier, ()))}
    for identifier in sorted(missing):
        status = "Both retrieval methods failed" if identifier in failed else "No retrieval matches"
        diagnostics.append(f"{status} for {identifier}; rank-based coverage unavailable, keeping its full text")
    mandatory = tuple(
        (doc.identifier, page.number)
        for doc in full for page in doc.pages if page.number == 1 or doc.identifier in missing
    )
    mandatory_set = set(mandatory)
    ranked = _select_pages(original, lexical, semantic)
    optional = tuple(key for key in ranked if key not in mandatory_set)
    chosen, tokens = _fit_pages(full, mandatory, optional, count_tokens, max_tokens, tokens,
                                without_coverage=tuple(sorted(missing)))
    return _prepared(original, chosen, tokens, diagnostics, document_urls)


def _saved_rankings(saved, worker, documents, queries, timeout, label, diagnostics) -> _Rankings:
    """Reuse saved rankings or calculate new ones. Only save rankings completed without errors."""
    if label not in saved:
        initial_diagnostics = len(diagnostics)
        rankings = _run_retriever(worker, documents, queries, timeout, label, diagnostics)
        if len(diagnostics) != initial_diagnostics:
            return rankings
        saved[label] = rankings
    return saved[label]


def _original_documents(
    documents: Sequence[AuthorizedDocument],
) -> tuple[tuple[_Document, ...], tuple[tuple[str, str], ...]]:
    original = []
    document_urls = []
    for index, document in enumerate(documents, 1):
        reviewed = document.legal_review
        if (
            reviewed.decision != "authorized" or document.identity.status != "match"
            or not (reviewed.pdf or reviewed.pdf_path) or reviewed.pdf_review is None or not reviewed.pdf_review.pages
        ):
            raise RetrievalError("Expected authorized, identity-matched PDFs with extracted pages")
        pages = tuple(sorted(
            (_Page(record["page"], record["text"] or "") for record in reviewed.pdf_review.pages),
            key=lambda page: page.number,
        ))
        if [page.number for page in pages] != list(range(1, len(pages) + 1)):
            raise RetrievalError("Expected one text record per physical PDF page")
        identifier = f"doc_{index}"
        original.append(_Document(identifier, pages))
        if reviewed.document_url is not None:
            document_urls.append((identifier, reviewed.document_url))
    return tuple(original), tuple(document_urls)


def _with_tables(
    original: tuple[_Document, ...], documents: Sequence[AuthorizedDocument], diagnostics: list[str],
) -> tuple[_Document, ...]:
    try:
        enriched = []
        notices = []
        with pdf_isolation.pdf_job(TECHNICAL_TABLE_TIMEOUT) as deadline:
            for record, document in zip(original, documents, strict=True):
                review = document.legal_review
                if review.pdf_path is None:
                    pdf = review.pdf
                else:
                    with review.pdf_path.open("rb") as file:
                        pdf = file.read(WEB_MAX_PDF_BYTES + 1)
                if pdf is None:
                    raise WorkerError("Missing authorized PDF")
                tables, failed_pages = pdf_isolation.reconstruct_tables(
                    pdf, record.identifier, len(record.pages), deadline,
                )
                pages = tuple(
                    _Page(page.number, page.text, tuple(tuple(tuple(row) for row in table) for table in found))
                    for page, found in zip(record.pages, tables, strict=True)
                )
                enriched.append(_Document(record.identifier, pages))
                notices.extend(f"Native table reconstruction failed: {identifier}, page {page}"
                               for identifier, page in failed_pages)
    except TimeoutError:
        diagnostics.append(f"Native table reconstruction timed out after {TECHNICAL_TABLE_TIMEOUT} s; using original text")
        return original
    except (WorkerError, OSError) as error:
        diagnostics.append(f"Native table reconstruction failed: {error}; using original text")
        return original
    diagnostics.extend(notices)
    return tuple(enriched)


def _reconstruct_tables(original: tuple[_Document, ...], pdfs: tuple[Path | bytes | None, ...]):
    """Reconstruct tables without changing the original page text."""
    failed_pages: list[tuple[str, int]] = []
    enriched = []
    for doc, data in zip(original, pdfs, strict=True):
        pages = list(doc.pages)
        try:
            pdf = pymupdf.open(data, filetype="pdf") if isinstance(data, Path) else (
                pymupdf.open(stream=data, filetype="pdf")
            )
            with pdf:
                if pdf.page_count != len(pages):
                    raise RetrievalError(f"PDF page records do not match {doc.identifier}")
                for index, page in enumerate(doc.pages):
                    try:
                        tables = tuple(
                            tuple(tuple(row) for row in table.extract())
                            for table in pdf[index].find_tables().tables
                        )
                    except (RuntimeError, ValueError):
                        failed_pages.append((doc.identifier, page.number))
                    else:
                        pages[index] = _Page(page.number, page.text, tables)
        except (RuntimeError, ValueError) as error:
            if isinstance(error, RetrievalError):
                raise
            raise RetrievalError(f"Could not open authorized PDF {doc.identifier}") from error
        enriched.append(_Document(doc.identifier, tuple(pages)))
    return tuple(enriched), failed_pages


def _payload(documents: tuple[_Document, ...]) -> list[dict]:
    return [
        {"document_id": doc.identifier, "pages": [
            {"page": page.number, "text": page.text, **({"tables": page.tables} if page.tables else {})}
            for page in doc.pages
        ]}
        for doc in documents
    ]


def _prepared(
    original: tuple[_Document, ...], selected: tuple[_Document, ...],
    tokens: int, diagnostics: list[str],
    document_urls: tuple[tuple[str, str], ...],
) -> PreparedRetrieval:
    return PreparedRetrieval(
        selected,
        {
            doc.identifier: DocumentarySource(
                {page.number: page.text for page in doc.pages},
                {page.number: (page.text,) for page in packed.pages},
            )
            for doc, packed in zip(original, selected, strict=True)
        },
        tokens, tuple(diagnostics), document_urls,
    )


def _count(documents: tuple[_Document, ...], count_tokens: Callable[[list[dict]], int]) -> int:
    tokens = count_tokens(_payload(documents))
    if type(tokens) is not int or tokens < 0:
        raise RetrievalError("The full-request token count could not be verified")
    return tokens


def _fit_pages(
    documents: tuple[_Document, ...], mandatory: tuple[_PageKey, ...], optional: tuple[_PageKey, ...],
    count_tokens: Callable[[list[dict]], int], max_tokens: int, full_tokens: int,
    *, without_coverage: tuple[str, ...] = (),
) -> tuple[tuple[_Document, ...], int]:
    """Select pages by priority without exceeding the token budget."""
    def subset(size: int) -> tuple[_Document, ...]:
        keys = set(mandatory + optional[:size])
        return tuple(_Document(doc.identifier, tuple(
            page for page in doc.pages if (doc.identifier, page.number) in keys
        )) for doc in documents)

    chosen = subset(len(optional))
    tokens = full_tokens if chosen == documents else _count(chosen, count_tokens)
    if tokens <= max_tokens:
        return chosen, tokens

    if optional:
        chosen = subset(0)
        tokens = _count(chosen, count_tokens)
    if tokens > max_tokens:
        if any(page.tables for doc in chosen for page in doc.pages):
            without_tables = tuple(
                _Document(doc.identifier, tuple(_Page(page.number, page.text) for page in doc.pages))
                for doc in chosen
            )
            tokens = _count(without_tables, count_tokens)
            if tokens <= max_tokens:
                return without_tables, tokens
        message = "Required covers or fallback document text exceed the input budget"
        if without_coverage:
            message += f"; retrieval coverage unavailable for {', '.join(without_coverage)}"
        raise RetrievalError(message)

    low, high = 0, len(optional)
    while high - low > 1:
        middle = (low + high) // 2
        candidate = subset(middle)
        counted = _count(candidate, count_tokens)
        if counted <= max_tokens:
            low, chosen, tokens = middle, candidate, counted
        else:
            high = middle
    return chosen, tokens


def _fuse(lexical: Sequence[int], semantic: Sequence[int]) -> list[int]:
    scores: dict[int, float] = defaultdict(float)
    for ranking in (lexical, semantic):
        for rank, page in enumerate(tuple(dict.fromkeys(ranking))[:_RANK_DEPTH], 1):
            scores[page] += 0.5 / (_RRF_K + rank)
    return sorted(scores, key=lambda page: (-scores[page], page))


def _select_pages(
    documents: tuple[_Document, ...], lexical: _Rankings, semantic: _Rankings,
) -> tuple[_PageKey, ...]:
    fused = {}
    empty = ((),) * len(RETRIEVAL_QUERIES)
    for doc in documents:
        fused[doc.identifier] = tuple(
            _fuse(left, right)
            for left, right in zip(lexical.get(doc.identifier, empty), semantic.get(doc.identifier, empty), strict=True)
        )
    def at_rank(rank: int):
        for essential in (True, False):
            for topic, query in enumerate(RETRIEVAL_QUERIES):
                if query.essential != essential:
                    continue
                for doc in documents:
                    pages = fused[doc.identifier][topic]
                    if rank < len(pages):
                        yield doc.identifier, pages[rank]

    direct = list(dict.fromkeys(key for rank in range(_PAGES_PER_TOPIC) for key in at_rank(rank)))
    page_counts = {doc.identifier: len(doc.pages) for doc in documents}
    adjacent = [
        (identifier, neighbor)
        for identifier, page in direct for neighbor in (page - 1, page + 1)
        if 1 <= neighbor <= page_counts[identifier]
    ]
    depth = max((len(pages) for topics in fused.values() for pages in topics), default=0)
    remaining = (key for rank in range(_PAGES_PER_TOPIC, depth) for key in at_rank(rank))
    return tuple(dict.fromkeys([*((doc.identifier, 1) for doc in documents), *direct, *adjacent, *remaining]))


def _bm25(documents: tuple[_Document, ...], queries: tuple[str, ...]) -> _Rankings:
    from rank_bm25 import BM25Okapi

    query_words = [_WORD.findall(query.casefold()) for query in queries]
    results = {}
    for doc in documents:
        corpus = [(page.number, _WORD.findall(page.text.casefold())) for page in doc.pages]
        corpus = [(number, words) for number, words in corpus if words]
        if not corpus:
            results[doc.identifier] = ((),) * len(queries)
            continue
        index = BM25Okapi([words for _, words in corpus])
        topic_ranks = []
        for words in query_words:
            terms = set(words)
            scores = index.get_scores(words)
            ranked = sorted(
                ((score, page) for score, (page, tokens) in zip(scores, corpus, strict=True)
                 if terms.intersection(tokens) and isfinite(score)),
                key=lambda hit: (-hit[0], hit[1]),
            )
            topic_ranks.append(tuple(page for _, page in ranked[:_RANK_DEPTH]))
        results[doc.identifier] = tuple(topic_ranks)
    return results


def _chunks(text: str, tokenizer, max_length: int) -> list[str]:
    """Split page text into overlapping chunks using the MiniLM tokenizer."""
    if _CHUNK_TOKENS + tokenizer.num_special_tokens_to_add(pair=False) > max_length:
        raise ValueError("MiniLM does not support the approved chunk window")
    offsets = tokenizer(
        text, add_special_tokens=False, truncation=False,
        return_offsets_mapping=True, verbose=False,
    )["offset_mapping"]
    chunks = []
    for start in range(0, len(offsets), _CHUNK_TOKENS - _CHUNK_OVERLAP):
        window = offsets[start:start + _CHUNK_TOKENS]
        chunk = text[window[0][0]:window[-1][1]]
        # A window can start mid-word: re-tokenizing it must not truncate it.
        if len(tokenizer.encode(chunk, add_special_tokens=True, verbose=False)) > max_length:
            raise ValueError("A MiniLM chunk would be truncated")
        chunks.append(chunk)
        if start + _CHUNK_TOKENS >= len(offsets):
            break
    return chunks


def _semantic(documents: tuple[_Document, ...], queries: tuple[str, ...]) -> _Rankings:
    import os

    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    from langchain_huggingface import HuggingFaceEmbeddings
    embeddings = HuggingFaceEmbeddings(
        model_name=MINILM_MODEL,
        model_kwargs={"device": "cpu", "local_files_only": True, "trust_remote_code": False},
    )
    return _rank_vectors(documents, queries, embeddings, embeddings._client)


def _rank_vectors(documents: tuple[_Document, ...], queries: tuple[str, ...], embeddings, encoder) -> _Rankings:
    from qdrant_client import QdrantClient

    vectors = embeddings.embed_documents(list(queries))
    results: _Rankings = {}
    with closing(QdrantClient(location=":memory:")) as client:
        for doc in documents:
            try:
                results[doc.identifier] = _rank_document_vectors(doc, vectors, embeddings, encoder, client)
            except (ValueError, RuntimeError, OSError):
                continue
    return results


def _rank_document_vectors(doc: _Document, vectors, embeddings, encoder, client) -> tuple[tuple[int, ...], ...]:
    from langchain_qdrant import QdrantVectorStore
    from qdrant_client import models

    texts, metadata = [], []
    for page in doc.pages:
        for index, chunk in enumerate(_chunks(page.text, encoder.tokenizer, encoder.max_seq_length)):
            texts.append(chunk)
            metadata.append({"document_id": doc.identifier, "page": page.number, "chunk": index})
    if not texts:
        return ((),) * len(vectors)

    client.create_collection(
        doc.identifier, vectors_config=models.VectorParams(
            size=encoder.get_sentence_embedding_dimension(), distance=models.Distance.COSINE,
        ),
    )
    store = QdrantVectorStore(
        client, doc.identifier, embedding=embeddings, validate_collection_config=False,
    )
    store.add_texts(texts, metadatas=metadata)
    ranks = []
    for vector in vectors:
        # A few long pages can fill a chunk top-k. Read scores before limiting distinct pages.
        hits = store.similarity_search_with_score_by_vector(vector, k=len(texts))
        best: dict[int, float] = {}
        for chunk, score in hits:
            page = chunk.metadata["page"]
            if isfinite(score):
                best[page] = max(score, best.get(page, score))
        ranks.append(tuple(sorted(best, key=lambda page: (-best[page], page))[:_RANK_DEPTH]))
    return tuple(ranks)


def _run_retriever(
    worker: Callable[[tuple[_Document, ...], tuple[str, ...]], _Rankings],
    documents: tuple[_Document, ...], queries: tuple[str, ...], timeout: float,
    label: str, diagnostics: list[str],
) -> _Rankings:
    started = monotonic()
    try:
        # Pass only page text to the retrieval workers.
        rankings = _run_timed(worker, timeout, documents, queries)
    except (WorkerError, RetrievalError, OSError) as error:
        diagnostics.append(f"{label} failed: {error}")
        return {}
    finally:
        _LOGGER.info("%s took %.3f s", label, monotonic() - started)
    diagnostics.extend(f"{label} failed for {doc.identifier}" for doc in documents if doc.identifier not in rankings)
    diagnostics.extend(f"{label} found no matches for {identifier}"
                       for identifier, ranking in rankings.items() if not any(ranking))
    return rankings
