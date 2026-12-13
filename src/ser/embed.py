from typing import Iterable, Optional
from fastembed import TextEmbedding

_model: Optional[TextEmbedding] = None


def get_embedding_model() -> TextEmbedding:
    """Lazy-loads the FastEmbed ONNX model singleton on first embedding call."""
    global _model
    if _model is None:
        _model = TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
    return _model


def embed_query(query: str) -> list[float]:
    return list(get_embedding_model().embed([query]))[0].tolist()


def embed_chunks(texts: Iterable[str]):
    return get_embedding_model().embed(texts)
