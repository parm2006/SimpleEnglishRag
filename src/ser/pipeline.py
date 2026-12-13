from concurrent.futures import Future, ThreadPoolExecutor
import time
import uuid
from typing import Callable, Iterable, Optional

from qdrant_client import QdrantClient, models

from ser.db import (
    delete_document_points,
    get_collection_name,
    get_storage_client,
    get_storage_mode,
    init_collection,
    insert_points,
    is_cloud_configured,
    search_query,
)
from ser.embed import embed_query
from ser.hybrid import hybrid_search
from ser.ingest import Document
from ser.points import iter_chunks, iter_point_batches
from ser.rerank import rerank_points


def filter_unchanged_docs(
    docs: list[Document],
    client: QdrantClient,
    collection_name: Optional[str] = None,
) -> tuple[list[Document], int]:
    """Inspects Qdrant to skip re-embedding documents whose content_hash matches existing stored payload."""
    if not docs:
        return [], 0

    col = collection_name or get_collection_name()
    pt_to_doc: dict[str, Document] = {}
    for d in docs:
        if d.content_hash:
            pt_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{d.page_id}-0"))
            pt_to_doc[pt_id] = d

    if not pt_to_doc:
        return docs, 0

    try:
        if not client.collection_exists(col):
            return docs, 0
        existing_points = client.retrieve(
            collection_name=col,
            ids=list(pt_to_doc.keys()),
            with_payload=True,
            with_vectors=False,
        )
    except Exception:
        return docs, 0

    unchanged_page_ids: set[str] = set()
    for pt in existing_points:
        payload = pt.payload or {}
        stored_hash = payload.get("content_hash")
        matched_doc = pt_to_doc.get(str(pt.id))
        if matched_doc and stored_hash and stored_hash == matched_doc.content_hash:
            unchanged_page_ids.add(matched_doc.page_id)

    to_index = [d for d in docs if d.page_id not in unchanged_page_ids]
    skipped_count = len(unchanged_page_ids)
    return to_index, skipped_count


def index_documents(
    docs: Iterable[Document],
    client: QdrantClient,
    batch_size: int = 128,
    chunk_size: int = 1200,
    overlap: int = 200,
    on_progress: Optional[Callable[[int, float], None]] = None,
    collection_name: Optional[str] = None,
    quiet: bool = False,
    replace_existing: bool = True,
) -> int:
    """Indexes a stream of documents into Qdrant using pipelined background uploads."""
    col = collection_name or get_collection_name()

    if replace_existing and isinstance(docs, list):
        doc_ids = [d.page_id for d in docs if d and getattr(d, "page_id", None)]
        if doc_ids:
            delete_document_points(client, doc_ids, collection_name=col)

    chunk_stream = iter_chunks(docs, chunk_size=chunk_size, overlap=overlap)
    point_batches = iter_point_batches(chunk_stream, batch_size=batch_size)

    total_chunks = 0
    t0 = time.time()
    last_future: Optional[Future] = None

    with ThreadPoolExecutor(max_workers=2) as executor:
        for batch in point_batches:
            if last_future is not None:
                last_future.result()

            batch_len = len(batch)
            total_chunks += batch_len

            last_future = executor.submit(
                insert_points, client, batch, 5, col, quiet
            )

            elapsed = max(time.time() - t0, 0.001)
            rate = total_chunks / elapsed
            if on_progress:
                on_progress(total_chunks, rate)
            elif not quiet:
                print(
                    f"Indexed {total_chunks} chunks ({rate:.1f} chunks/sec) into '{col}'...",
                    flush=True,
                )

        if last_future is not None:
            last_future.result()

    return total_chunks


def ask(
    client: QdrantClient,
    query: str,
    k: int = 5,
    hybrid: bool = False,
    rerank: bool = False,
    collection_name: Optional[str] = None,
) -> list[models.ScoredPoint]:
    """Retrieves top-k chunks from Qdrant with optional hybrid search and 2nd-stage cross-encoder re-ranking."""
    col = collection_name or get_collection_name()
    query_vector = embed_query(query)
    if hybrid:
        candidates = hybrid_search(
            client,
            query=query,
            query_vector=query_vector,
            k=max(k, 15),
            collection_name=col,
        )
    else:
        candidates = search_query(
            client,
            query_vector=query_vector,
            k=max(k, 15),
            collection_name=col,
        )

    if rerank:
        return rerank_points(query, candidates, top_k=k)
    return candidates[:k]


def _tag_points(points: list[models.ScoredPoint], source_label: str) -> list[models.ScoredPoint]:
    tagged: list[models.ScoredPoint] = []
    for pt in points:
        payload = dict(pt.payload or {})
        payload["_source"] = source_label
        tagged.append(
            models.ScoredPoint(
                id=pt.id,
                version=pt.version,
                score=float(pt.score or 0.0),
                payload=payload,
                vector=pt.vector,
            )
        )
    return tagged


def _query_one_source(
    *,
    source_name: str,
    qdrant_client: QdrantClient,
    collection_name: str,
    query: str,
    query_vector: list[float],
    pool_k: int,
    hybrid: bool,
) -> list[models.ScoredPoint]:
    if source_name == "local":
        init_collection(qdrant_client, collection_name=collection_name)
    elif not qdrant_client.collection_exists(collection_name):
        return []

    if hybrid:
        pts = hybrid_search(
            qdrant_client,
            query=query,
            query_vector=query_vector,
            k=pool_k,
            collection_name=collection_name,
        )
    else:
        pts = search_query(
            qdrant_client,
            query_vector=query_vector,
            k=pool_k,
            collection_name=collection_name,
        )
    return _tag_points(pts, source_name)


def resolve_search_sources(scope: str = "all") -> list[tuple[str, QdrantClient, str]]:
    """Resolves active (source_label, client, collection_name) backends for a given scope."""
    mode = get_storage_mode()
    scope_norm = (scope or "all").strip().lower()
    if scope_norm not in ("all", "local", "cloud"):
        raise ValueError(f"Invalid scope '{scope}'. Expected 'all', 'local', or 'cloud'.")

    want_local = (mode in ("local", "both")) and scope_norm in ("all", "local")
    want_cloud = (mode in ("cloud", "both")) and scope_norm in ("all", "cloud")

    if scope_norm == "local":
        want_local = True
        want_cloud = False
    elif scope_norm == "cloud":
        want_cloud = True
        want_local = False

    sources: list[tuple[str, QdrantClient, str]] = []
    if want_local:
        sources.append(("local", get_storage_client("local"), get_collection_name("local")))
    if want_cloud:
        if is_cloud_configured():
            sources.append(
                ("cloud", get_storage_client("cloud", read_only=True), get_collection_name("cloud"))
            )
        elif scope_norm == "cloud":
            raise ValueError("QDRANT_URL is required to query cloud storage.")
    return sources


def federated_ask(
    query: str,
    k: int = 5,
    hybrid: bool = False,
    rerank: bool = False,
    scope: str = "all",
) -> tuple[list[models.ScoredPoint], list[str]]:
    """Queries configured local and/or cloud sources in parallel, merges, and optionally reranks.

    Returns (results, non_fatal_warnings). If one source fails (e.g., cloud 403/offline)
    while another succeeds, returns results from the healthy source plus a clean warning.
    If all sources fail, raises the exception from the failing source.
    """
    sources = resolve_search_sources(scope=scope)
    if not sources:
        return [], []

    query_vector = embed_query(query)
    pool_k = max(k, 15)

    merged: list[models.ScoredPoint] = []
    warnings: list[str] = []
    errors: list[tuple[str, Exception]] = []

    if len(sources) == 1:
        name, qclient, col = sources[0]
        merged = _query_one_source(
            source_name=name,
            qdrant_client=qclient,
            collection_name=col,
            query=query,
            query_vector=query_vector,
            pool_k=pool_k,
            hybrid=hybrid,
        )
    else:
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            futs = {
                pool.submit(
                    _query_one_source,
                    source_name=name,
                    qdrant_client=qclient,
                    collection_name=col,
                    query=query,
                    query_vector=query_vector,
                    pool_k=pool_k,
                    hybrid=hybrid,
                ): name
                for name, qclient, col in sources
            }
            for fut, name in futs.items():
                try:
                    merged.extend(fut.result())
                except Exception as exc:
                    errors.append((name, exc))

        if errors and not merged and len(errors) == len(sources):
            raise errors[0][1]

        for name, exc in errors:
            warnings.append(
                f"{name.capitalize()} source unavailable ({type(exc).__name__}); showing results from remaining sources."
            )

    if rerank and merged:
        return rerank_points(query, merged, top_k=k), warnings

    merged.sort(key=lambda pt: float(pt.score or 0.0), reverse=True)
    return merged[:k], warnings
