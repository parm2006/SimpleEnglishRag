"""Hybrid Search Engine for SER.
Combines Dense Semantic Vectors (FastEmbed ONNX) with Lexical BM25 Scoring
and Qdrant Full-Text Title Matching via Reciprocal Rank Fusion (RRF).
"""

from typing import Optional
import numpy as np
from fastembed import SparseTextEmbedding
from qdrant_client import QdrantClient, models

from ser.db import get_collection_name, search_query

_bm25_instance: Optional[SparseTextEmbedding] = None


def get_bm25_model() -> SparseTextEmbedding:
    """Lazy-loads the FastEmbed BM25 sparse model singleton."""
    global _bm25_instance
    if _bm25_instance is None:
        _bm25_instance = SparseTextEmbedding("Qdrant/bm25")
    return _bm25_instance


def search_lexical_titles(
    client: QdrantClient,
    query: str,
    limit: int = 10,
    collection_name: Optional[str] = None,
) -> list[models.ScoredPoint]:
    """Retrieves candidate chunks matching exact query words in the article title."""
    col = collection_name or get_collection_name()
    try:
        response = client.query_points(
            collection_name=col,
            query_filter=models.Filter(
                should=[
                    models.FieldCondition(key="title", match=models.MatchText(text=query)),
                ]
            ),
            limit=limit,
            with_payload=True,
        )
        return response.points
    except Exception:
        return []


def hybrid_search(
    client: QdrantClient,
    query: str,
    query_vector: list[float],
    k: int = 15,
    w_dense: float = 0.6,
    w_bm25: float = 0.4,
    rrf_k: int = 60,
    collection_name: Optional[str] = None,
) -> list[models.ScoredPoint]:
    """Performs hybrid retrieval fusing dense vector search with BM25 lexical scoring via RRF.

    Ranks candidates by RRF, while calibrating returned `score` onto [0.0, 1.0]
    (preserving dense similarity + BM25 boost) so confidence thresholds remain consistent.
    """
    col = collection_name or get_collection_name()

    # 1. Fetch dense candidates
    dense_candidates = search_query(client, query_vector=query_vector, k=max(k, 15), collection_name=col)

    # 2. Fetch lexical title matches
    lexical_candidates = search_lexical_titles(client, query=query, limit=10, collection_name=col)

    # 3. Deduplicate candidate pool
    candidates_dict: dict[str, models.ScoredPoint] = {}
    dense_rank_map: dict[str, int] = {}
    dense_score_map: dict[str, float] = {}
    lexical_ids: set[str] = set()

    for rank, point in enumerate(dense_candidates, 1):
        pid = str(point.id)
        candidates_dict[pid] = point
        dense_rank_map[pid] = rank
        dense_score_map[pid] = float(point.score or 0.0)

    for point in lexical_candidates:
        pid = str(point.id)
        lexical_ids.add(pid)
        if pid not in candidates_dict:
            candidates_dict[pid] = point

    all_candidates = list(candidates_dict.values())
    if not all_candidates:
        return []

    # 4. Compute BM25 scores on the candidate pool
    bm25 = get_bm25_model()
    q_sparse = list(bm25.embed([query]))[0]
    q_dict = dict(zip(q_sparse.indices, q_sparse.values))

    candidate_texts = [
        f"{p.payload.get('title', '')} {p.payload.get('breadcrumb', '')}\n{p.payload.get('text', '')}"
        if p.payload
        else ""
        for p in all_candidates
    ]

    doc_sparses = list(bm25.embed(candidate_texts))

    bm25_scores: list[float] = []
    for d_vec in doc_sparses:
        d_dict = dict(zip(d_vec.indices, d_vec.values))
        score = sum(q_dict[i] * d_dict[i] for i in set(q_dict) & set(d_dict))
        bm25_scores.append(float(score))

    # Rank by BM25 (1-based rank)
    bm25_order = np.argsort(bm25_scores)[::-1]
    bm25_rank_map: dict[str, int] = {}
    bm25_score_map: dict[str, float] = {}
    for r, idx in enumerate(bm25_order, 1):
        pid = str(all_candidates[idx].id)
        bm25_rank_map[pid] = r
        bm25_score_map[pid] = bm25_scores[idx]

    max_bm25 = max(bm25_scores) if bm25_scores else 0.0

    # 5. Reciprocal Rank Fusion (RRF) for ordering + calibrated [0, 1] confidence score
    scored_items: list[tuple[float, models.ScoredPoint]] = []
    max_dense_rank = len(dense_candidates) + 10
    max_bm25_rank = len(all_candidates) + 10

    for p in all_candidates:
        p_id = str(p.id)
        r_dense = dense_rank_map.get(p_id, max_dense_rank)
        r_bm25 = bm25_rank_map.get(p_id, max_bm25_rank)
        rrf_score = (w_dense / (rrf_k + r_dense)) + (w_bm25 / (rrf_k + r_bm25))

        d_score = dense_score_map.get(p_id, 0.0)
        b_score = bm25_score_map.get(p_id, 0.0)
        norm_bm25 = (b_score / max_bm25) if max_bm25 > 0 else 0.0

        if d_score > 0:
            calibrated = min(1.0, d_score + (0.12 * norm_bm25 if b_score > 0 else 0.0))
        elif p_id in lexical_ids and b_score > 0:
            calibrated = min(0.75, 0.45 + 0.30 * norm_bm25)
        else:
            calibrated = 0.0

        payload = dict(p.payload or {})
        payload["_rrf_score"] = float(rrf_score)
        payload["_dense_score"] = float(d_score)

        scored_items.append(
            (
                float(rrf_score),
                models.ScoredPoint(
                    id=p.id,
                    version=p.version,
                    score=float(calibrated),
                    payload=payload,
                    vector=p.vector,
                ),
            )
        )

    scored_items.sort(key=lambda item: item[0], reverse=True)
    return [pt for _, pt in scored_items[:k]]
