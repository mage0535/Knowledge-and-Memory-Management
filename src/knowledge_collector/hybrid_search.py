"""Optional hybrid retrieval with vector search (Qdrant) and thread-safe RRF fusion."""

from __future__ import annotations

import os
import threading

QDRANT_URL = os.environ.get("KMM_QDRANT_URL", "")
QDRANT_COLLECTION = os.environ.get("KMM_QDRANT_COLLECTION", "kmm_notes")
_EMBED_LOCK = threading.Lock()
_EMBED_MODELS: dict[str, object] = {}


def _ensure_qdrant():
    try:
        from qdrant_client import QdrantClient
        return QdrantClient(url=QDRANT_URL) if QDRANT_URL else QdrantClient(path=":memory:")
    except ImportError:
        return None


def _get_sentence_transformer(model_name: str):
    with _EMBED_LOCK:
        if model_name not in _EMBED_MODELS:
            from sentence_transformers import SentenceTransformer
            _EMBED_MODELS[model_name] = SentenceTransformer(model_name)
        return _EMBED_MODELS[model_name]


def _embed_query(query: str) -> list[float] | None:
    fn = os.environ.get("KMM_EMBED_FN", "")
    if fn == "openai":
        import openai
        return openai.OpenAI().embeddings.create(input=[query], model="text-embedding-3-small").data[0].embedding
    if fn == "sentence_transformers":
        return _get_sentence_transformer(os.environ.get("KMM_EMBED_MODEL", "all-MiniLM-L6-v2")).encode([query]).tolist()[0]
    return None


def vector_search(query: str, limit: int = 10, score_threshold: float = 0.5) -> list[dict]:
    if (client := _ensure_qdrant()) is None:
        return []
    try:
        if not (emb := _embed_query(query)):
            return []
        hits = client.search(collection_name=QDRANT_COLLECTION, query_vector=emb, limit=limit, score_threshold=score_threshold)
    except Exception:
        return []
    return [
        {"source": "qdrant", "title": h.payload.get("title", str(h.id)), "content": (h.payload.get("content") or h.payload.get("text", ""))[:240], "score": round(h.score, 4) if h.score else 0.0, "url": h.payload.get("url", str(h.id)), "id": str(h.id)}
        for h in hits
    ]


def rrf_fusion(results_a: list[dict], results_b: list[dict], k: int = 60) -> list[dict]:
    scores: dict[str, tuple[dict, float]] = {}
    for batch in (results_a, results_b):
        for rank, item in enumerate(batch):
            if key := (item.get("id") or item.get("url") or item.get("title", "")):
                scores[key] = (item, scores.get(key, (item, 0.0))[1] + 1.0 / (k + rank + 1))
    return [item for item, _ in sorted(scores.values(), key=lambda x: x[1], reverse=True)]


def hybrid_search(lexical_results: list[dict], query: str, limit: int = 10) -> list[dict]:
    vec = vector_search(query, limit=limit)
    return rrf_fusion(lexical_results, vec)[:limit] if vec else lexical_results
