import json
import os
from typing import Iterator
import httpx
from qdrant_client import models

PREFERRED_MODELS = [
    "llama3.2:3b",
    "llama3.2",
    "qwen2.5:3b",
    "qwen2.5:7b",
    "qwen3:0.6b",
    "llama3.1:8b",
]


# Calibrated against BAAI/bge-small-en-v1.5 anisotropic floor (OOD reaches ~0.59-0.63 on local subsets; tune higher for full corpora).
DEFAULT_CONFIDENCE_THRESHOLD = 0.65


def get_ollama_host() -> str:
    return os.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")


def get_confidence_threshold() -> float:
    return float(os.getenv("CONFIDENCE_THRESHOLD", str(DEFAULT_CONFIDENCE_THRESHOLD)))


def _chunk_confidence_score(chunk: models.ScoredPoint) -> float | None:
    payload = getattr(chunk, "payload", None) or {}
    if "_dense_score" in payload:
        return payload["_dense_score"]
    return chunk.score


def is_confident(chunks: list[models.ScoredPoint], threshold: float | None = None) -> bool:
    """Returns True if any returned chunk meets the cosine confidence threshold.

    Uses raw `_dense_score` when present (hybrid mode) so BM25 lexical boosts cannot
    push unrelated out-of-domain queries past the anti-hallucination gate.
    """
    if not chunks:
        return False
    scores = [float(s) for c in chunks if (s := _chunk_confidence_score(c)) is not None]
    if not scores:
        return False
    limit = get_confidence_threshold() if threshold is None else threshold
    return max(scores) >= limit


def get_local_model() -> str | None:
    """Detects available models in the local Ollama instance."""
    try:
        resp = httpx.get(f"{get_ollama_host()}/api/tags", timeout=2.0)
        if resp.status_code == 200:
            installed = [m["name"] for m in resp.json().get("models", [])]
            for pref in PREFERRED_MODELS:
                for inst in installed:
                    if inst == pref or inst.startswith(pref):
                        return inst
            if installed:
                return installed[0]
    except Exception:
        pass
    return None


SYSTEM_INSTRUCTION = """You are a precise, factual assistant that answers questions using ONLY the provided reference excerpts.

Rules:
1. Answer the question using ONLY the facts explicitly stated in the context below. Do NOT assume, extrapolate, or bring in outside knowledge.
2. For every factual statement you make, add footnote citations like [1], [2] pointing to the source snippet used.
3. If the provided excerpts do not contain the answer, reply ONLY with: "I could not find sufficient information in the provided sources to answer this question."
4. Keep your explanation clear, simple, and direct.
"""


def build_context_block(chunks: list[models.ScoredPoint]) -> tuple[str, list[dict]]:
    """Builds numbered context snippets and citation metadata."""
    sources = []
    blocks = []
    for idx, c in enumerate(chunks, 1):
        payload = c.payload or {}
        title = payload.get("title", "Unknown")
        breadcrumb = payload.get("breadcrumb", "")
        url = payload.get("url", "")
        text = payload.get("text", "").strip()
        origin = payload.get("_source", "")

        source_label = breadcrumb if breadcrumb else title
        sources.append(
            {
                "index": idx,
                "title": source_label,
                "url": url,
                "score": c.score,
                "source": origin,
            }
        )
        prefix = f"[{origin.upper()}] " if origin else ""
        blocks.append(f"[{idx}] {prefix}Source: {source_label} ({url})\n{text}")
    return "\n\n".join(blocks), sources


class GenerationError(RuntimeError):
    """Raised when local LLM generation fails cleanly."""


def stream_answer(
    query: str,
    chunks: list[models.ScoredPoint],
    model: str | None = None,
) -> Iterator[str]:
    """Streams generated answer tokens using local Ollama with anti-hallucination guardrail."""
    if not is_confident(chunks):
        yield "I could not find sufficient information in the provided sources to answer this question."
        return

    selected_model = model or os.getenv("OLLAMA_MODEL") or get_local_model()
    if not selected_model:
        raise GenerationError(
            "No local Ollama model found. Start Ollama and run 'ollama run llama3.2:3b' (or set OLLAMA_MODEL)."
        )

    context_text, _ = build_context_block(chunks)
    prompt = f"{SYSTEM_INSTRUCTION}\n\nContext Excerpts:\n{context_text}\n\nQuestion: {query}\n\nAnswer:"

    payload = {
        "model": selected_model,
        "prompt": prompt,
        "stream": True,
        "options": {
            "temperature": 0.2,
        },
    }

    host = get_ollama_host()
    try:
        with httpx.stream(
            "POST",
            f"{host}/api/generate",
            json=payload,
            timeout=30.0,
        ) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if line:
                    data = json.loads(line)
                    token = data.get("response", "")
                    if token:
                        yield token
                    if data.get("done", False):
                        break
    except httpx.ConnectError:
        raise GenerationError(
            f"Could not connect to Ollama at {host}. Start Ollama or use `ser search` for retrieval without an LLM."
        ) from None
    except httpx.HTTPStatusError as exc:
        raise GenerationError(
            f"Ollama returned HTTP {exc.response.status_code} for model '{selected_model}'. "
            f"Check that '{selected_model}' is installed (`ollama list`)."
        ) from None
    except Exception as exc:
        raise GenerationError(f"Ollama generation failed: {exc}") from None


def generate_answer(
    query: str,
    chunks: list[models.ScoredPoint],
    model: str | None = None,
) -> tuple[str, list[dict]]:
    """Generates a complete answer string along with citation metadata."""
    _, sources = build_context_block(chunks)
    answer = "".join(stream_answer(query, chunks, model=model))
    return answer, sources
