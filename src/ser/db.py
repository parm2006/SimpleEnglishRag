import atexit
import os
import sys
import time
import warnings
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from qdrant_client import QdrantClient, models

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(PROJECT_ROOT / ".env")
load_dotenv()

QDRANT_STORAGE = os.getenv("QDRANT_STORAGE", "local").lower()
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_PUBLIC_API_KEY = os.getenv("QDRANT_PUBLIC_API_KEY")

_raw_local_path = os.getenv("QDRANT_LOCAL_PATH", "data/qdrant_db")
QDRANT_LOCAL_PATH = (
    str(PROJECT_ROOT / _raw_local_path)
    if not os.path.isabs(_raw_local_path)
    else _raw_local_path
)
COLLECTION_NAME = os.getenv("QDRANT_COLLECTION", "simple_wiki")
LOCAL_COLLECTION_NAME = os.getenv("QDRANT_LOCAL_COLLECTION", "personal_docs")

_clients: dict[str, QdrantClient] = {}


def get_storage_mode() -> str:
    """Returns active storage mode: 'local', 'cloud', or 'both'."""
    return os.getenv("QDRANT_STORAGE", QDRANT_STORAGE).strip().lower()


def get_local_path() -> str:
    raw = os.getenv("QDRANT_LOCAL_PATH", _raw_local_path)
    return str(PROJECT_ROOT / raw) if not os.path.isabs(raw) else raw


def get_collection_name(storage: Optional[str] = None) -> str:
    """Returns the collection name for a given backend ('local' vs 'cloud')."""
    mode = get_storage_mode()
    backend = (storage or mode).lower()
    cloud_col = os.getenv("QDRANT_COLLECTION", COLLECTION_NAME)
    if backend == "local" and mode == "both":
        return os.getenv("QDRANT_LOCAL_COLLECTION", LOCAL_COLLECTION_NAME)
    return cloud_col


def get_cloud_api_key(*, read_only: bool = False) -> Optional[str]:
    """Resolves the Qdrant Cloud API key, ignoring placeholders and preferring a public read-only key."""
    pub = os.getenv("QDRANT_PUBLIC_API_KEY", QDRANT_PUBLIC_API_KEY or "").strip()
    priv = os.getenv("QDRANT_API_KEY", QDRANT_API_KEY or "").strip()
    if pub.startswith("your-"):
        pub = ""
    if priv.startswith("your-"):
        priv = ""
    if read_only and pub:
        return pub
    return priv or pub or None


def is_cloud_configured() -> bool:
    url = (os.getenv("QDRANT_URL", QDRANT_URL or "") or "").strip()
    return bool(url)


def get_storage_client(storage: str, *, read_only: bool = False) -> QdrantClient:
    """Returns a cached QdrantClient for a specific storage mode ('cloud', 'local', or 'memory')."""
    storage = storage.lower()
    if storage == "local":
        cache_key = f"local:{get_local_path()}"
    elif storage == "cloud":
        cache_key = f"cloud:{'ro' if read_only else 'rw'}"
    else:
        cache_key = storage

    if cache_key in _clients:
        return _clients[cache_key]

    if storage == "cloud":
        url = (os.getenv("QDRANT_URL", QDRANT_URL or "") or "").strip()
        if not url:
            raise ValueError("QDRANT_URL is required for cloud storage.")
        api_key = get_cloud_api_key(read_only=read_only)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            c = QdrantClient(
                url=url,
                api_key=api_key,
                timeout=60.0,
                check_compatibility=False,
            )
    elif storage == "local":
        local_path = get_local_path()
        os.makedirs(local_path, exist_ok=True)
        c = QdrantClient(path=local_path)
    elif storage == "memory":
        c = QdrantClient(":memory:")
    else:
        raise ValueError(f"Unknown storage type: {storage!r}. Use 'local', 'cloud', or 'both'.")

    _clients[cache_key] = c
    return c


def get_client() -> QdrantClient:
    """Returns the primary writable QdrantClient ('local' when mode is 'both' or 'local', else 'cloud')."""
    mode = get_storage_mode()
    if mode == "both":
        return get_storage_client("local")
    return get_storage_client(mode)


def reset_clients() -> None:
    """Closes and clears cached clients (useful for tests or config reloads)."""
    for c in list(_clients.values()):
        try:
            c.close()
        except Exception:
            pass
    _clients.clear()


atexit.register(reset_clients)


def __getattr__(name: str):
    if name == "client":
        return get_client()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def init_collection(client: QdrantClient, collection_name: Optional[str] = None) -> None:
    col = collection_name or get_collection_name()
    if not client.collection_exists(col):
        client.create_collection(
            collection_name=col,
            vectors_config=models.VectorParams(
                size=384,
                distance=models.Distance.COSINE,
                on_disk=True,
            ),
            quantization_config=models.ScalarQuantization(
                scalar=models.ScalarQuantizationConfig(
                    type=models.ScalarType.INT8,
                    quantile=0.99,
                    always_ram=True,
                )
            ),
            on_disk_payload=True,
            hnsw_config=models.HnswConfigDiff(
                m=16,
                ef_construct=100,
                on_disk=True,
            ),
        )
        # Create full-text payload indexes for hybrid search (server-only, harmless on local)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            try:
                client.create_payload_index(
                    collection_name=col,
                    field_name="title",
                    field_schema=models.TextIndexParams(
                        type=models.TextIndexType.TEXT,
                        tokenizer=models.TokenizerType.WORD,
                        lowercase=True,
                    ),
                )
                client.create_payload_index(
                    collection_name=col,
                    field_name="text",
                    field_schema=models.TextIndexParams(
                        type=models.TextIndexType.TEXT,
                        tokenizer=models.TokenizerType.WORD,
                        lowercase=True,
                        on_disk=True,
                    ),
                    wait=False,
                )
            except Exception:
                pass


def insert_points(
    client: QdrantClient,
    points: list[models.PointStruct],
    max_retries: int = 5,
    collection_name: Optional[str] = None,
    quiet: bool = False,
) -> None:
    col = collection_name or get_collection_name()
    for attempt in range(1, max_retries + 1):
        try:
            client.upsert(collection_name=col, points=points, wait=True)
            return
        except Exception as e:
            if attempt == max_retries:
                raise
            delay = min(2**attempt, 30)
            if not quiet:
                print(
                    f"[Warning] Upsert failed (attempt {attempt}/{max_retries}): {e}. Retrying in {delay}s...",
                    file=sys.stderr,
                )
            time.sleep(delay)


def delete_document_points(
    client: QdrantClient,
    doc_ids: list[str],
    collection_name: Optional[str] = None,
) -> int:
    """Deletes all chunks belonging to the given doc_ids. Returns deleted point count."""
    if not doc_ids:
        return 0
    col = collection_name or get_collection_name()
    if not client.collection_exists(col):
        return 0

    filt = models.Filter(
        must=[
            models.FieldCondition(
                key="doc_id",
                match=models.MatchAny(any=doc_ids),
            )
        ]
    )
    before = client.count(collection_name=col, count_filter=filt, exact=True).count
    if before == 0:
        return 0
    client.delete(
        collection_name=col,
        points_selector=models.FilterSelector(filter=filt),
        wait=True,
    )
    return int(before)


def list_documents(
    client: QdrantClient,
    collection_name: Optional[str] = None,
    max_points: int = 5000,
) -> list[dict]:
    """Lists distinct documents indexed in a collection with chunk counts."""
    col = collection_name or get_collection_name()
    if not client.collection_exists(col):
        return []

    docs: dict[str, dict] = {}
    offset = None
    scanned = 0
    while scanned < max_points:
        records, offset = client.scroll(
            collection_name=col,
            limit=min(256, max_points - scanned),
            with_payload=True,
            with_vectors=False,
            offset=offset,
        )
        if not records:
            break
        scanned += len(records)
        for rec in records:
            p = rec.payload or {}
            doc_id = str(p.get("doc_id") or p.get("url") or p.get("title") or rec.id)
            if doc_id not in docs:
                docs[doc_id] = {
                    "doc_id": doc_id,
                    "title": p.get("title", "Unknown"),
                    "url": p.get("url", ""),
                    "source_type": p.get("source_type", "unknown"),
                    "chunks": 0,
                }
            docs[doc_id]["chunks"] += 1
        if offset is None:
            break
    return sorted(docs.values(), key=lambda d: (d["title"].lower(), d["doc_id"]))


def find_matching_doc_ids(
    client: QdrantClient,
    target: str,
    collection_name: Optional[str] = None,
) -> list[dict]:
    """Finds documents matching a doc_id, exact title, filename, or URL (case-insensitive)."""
    needle = target.strip().strip("'\"").lower()
    if not needle:
        return []
    resolved_uri = ""
    try:
        resolved_uri = Path(target.strip().strip("'\"")).resolve().as_uri().lower()
    except Exception:
        pass

    docs = list_documents(client, collection_name=collection_name)
    matches = []
    for d in docs:
        url_l = (d.get("url") or "").lower()
        title_l = (d.get("title") or "").lower()
        doc_id_l = (d.get("doc_id") or "").lower()
        if (
            needle == doc_id_l
            or needle == title_l
            or needle == url_l
            or (resolved_uri and resolved_uri == url_l)
            or url_l.endswith("/" + needle.replace("\\", "/"))
        ):
            matches.append(d)
    return matches


def search_query(
    client: QdrantClient,
    query_vector: list[float],
    k: int = 5,
    collection_name: Optional[str] = None,
) -> list[models.ScoredPoint]:
    col = collection_name or get_collection_name()
    response = client.query_points(
        collection_name=col,
        query=query_vector,
        limit=k,
        with_payload=True,
    )
    return response.points
