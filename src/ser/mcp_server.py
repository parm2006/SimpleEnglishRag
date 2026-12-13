import os
import sys

from mcp.server.mcpserver import MCPServer

from ser.cloud import ensure_cloud_ready
from ser.db import get_collection_name, get_storage_client, init_collection
from ser.generate import generate_answer, is_confident
from ser.ingest import fetch_wiki_article
from ser.pipeline import federated_ask, index_documents

mcp = MCPServer("ser")


def _ensure_ready_stderr() -> None:
    ensure_cloud_ready(notify=lambda msg: print(msg, file=sys.stderr))


@mcp.tool()
def search_wikipedia(
    query: str,
    limit: int = 3,
    hybrid: bool = False,
    rerank: bool = False,
    scope: str = "all",
) -> str:
    """Performs semantic or hybrid search across local personal docs and/or cloud Simple English Wikipedia.

    Args:
        query: The search text or question.
        limit: Number of results to return (default: 3).
        hybrid: Enable hybrid search blending dense vectors with BM25 via RRF (default: False).
        rerank: Apply 2nd-stage cross-encoder re-ranking for higher precision (default: False).
        scope: Which stores to query: 'all', 'local', or 'cloud' (default: 'all').
    """
    if not query or not query.strip():
        return "Query must not be empty."

    try:
        if scope in ("all", "cloud"):
            _ensure_ready_stderr()
        chunks, warnings = federated_ask(
            query=query,
            k=max(1, min(limit, 20)),
            hybrid=hybrid,
            rerank=rerank,
            scope=scope,
        )
    except ValueError as exc:
        return str(exc)
    except Exception as exc:
        return f"Search failed ({type(exc).__name__}): check Qdrant configuration and connectivity."

    if not chunks:
        msg = "No relevant articles or documents found."
        if warnings:
            msg += "\n\nWarnings:\n" + "\n".join(f"- {w}" for w in warnings)
        return msg

    results = []
    for idx, c in enumerate(chunks, 1):
        payload = c.payload or {}
        title = payload.get("title", "Unknown")
        breadcrumb = payload.get("breadcrumb", "")
        url = payload.get("url", "")
        text = payload.get("text", "")
        origin = payload.get("_source", "")
        origin_tag = "[Local] " if origin == "local" else "[Cloud Wiki] " if origin == "cloud" else ""
        score = float(c.score or 0.0)
        display_title = breadcrumb if breadcrumb else title

        results.append(
            f"[{idx}] {origin_tag}{display_title} (Score: {score:.4f})\nURL: {url}\n{text}\n"
        )

    out = "\n---\n".join(results)
    if warnings:
        out += "\n\nWarnings:\n" + "\n".join(f"- {w}" for w in warnings)
    return out


@mcp.tool()
def ask_wikipedia(
    question: str,
    hybrid: bool = False,
    rerank: bool = False,
    scope: str = "all",
) -> str:
    """Answers a question using retrieved local/Wikipedia excerpts with strict citations.

    Args:
        question: The question to answer.
        hybrid: Enable hybrid search blending dense vectors with BM25 via RRF (default: False).
        rerank: Apply 2nd-stage cross-encoder re-ranking for higher precision (default: False).
        scope: Which stores to query: 'all', 'local', or 'cloud' (default: 'all').
    """
    if not question or not question.strip():
        return "Question must not be empty."

    try:
        if scope in ("all", "cloud"):
            _ensure_ready_stderr()
        chunks, warnings = federated_ask(
            query=question,
            k=4,
            hybrid=hybrid,
            rerank=rerank,
            scope=scope,
        )
    except ValueError as exc:
        return str(exc)
    except Exception as exc:
        return f"Retrieval failed ({type(exc).__name__}): check Qdrant configuration and connectivity."

    if not is_confident(chunks):
        msg = "I could not find sufficient information in the available sources to answer this question."
        if warnings:
            msg += "\n\nWarnings:\n" + "\n".join(f"- {w}" for w in warnings)
        return msg

    try:
        answer, citations = generate_answer(question, chunks)
    except Exception as exc:
        return f"Answer generation failed: {exc}"

    cite_text = "\n\nSources Cited:\n" + "\n".join(
        [
            f"[{c['index']}] {('[Local] ' if c.get('source') == 'local' else '[Cloud Wiki] ' if c.get('source') == 'cloud' else '')}{c['title']} - {c['url']}"
            for c in citations
        ]
    )
    if warnings:
        cite_text += "\n\nWarnings:\n" + "\n".join(f"- {w}" for w in warnings)
    return answer + cite_text


@mcp.tool()
def index_article(title: str, target: str = "local") -> str:
    """Fetches a Simple English Wikipedia article and indexes it into the personal local store.

    Cloud writes are disabled by default unless SER_MCP_ALLOW_CLOUD_WRITE=true is set.
    """
    if not title or not title.strip():
        return "Article title must not be empty."

    target_norm = (target or "local").strip().lower()
    if target_norm == "cloud" and os.getenv("SER_MCP_ALLOW_CLOUD_WRITE", "").lower() != "true":
        return "Cloud writes are disabled in MCP (read-only public wiki). Use target='local' instead."
    if target_norm not in ("local", "cloud"):
        return f"Invalid target '{target}'. Use 'local' or 'cloud'."

    doc = fetch_wiki_article(title)
    if not doc:
        return f"Could not find article '{title}' on Simple English Wikipedia."

    try:
        if target_norm == "cloud":
            _ensure_ready_stderr()
        qclient = get_storage_client(target_norm)
        col = get_collection_name(target_norm)
        init_collection(qclient, collection_name=col)
        count = index_documents([doc], client=qclient, collection_name=col, quiet=True)
        return f"Successfully indexed {count} chunks for '{doc.title}' ({doc.url}) into {target_norm} collection '{col}'."
    except Exception as exc:
        return f"Indexing failed ({type(exc).__name__}): check Qdrant configuration."


if __name__ == "__main__":
    mcp.run(transport="stdio")
