"""Optional reranker integration (Jina AI API + local lexical fallback)."""

from __future__ import annotations

import json
import os
from urllib.error import URLError
from urllib.request import Request, urlopen

RERANKER_API_KEY = os.environ.get("KMM_RERANKER_API_KEY", "")
RERANKER_MODEL = os.environ.get("KMM_RERANKER_MODEL", "jina-reranker-v2-base-multilingual")
RERANKER_URL = "https://api.jina.ai/v1/rerank"


def rerank(query: str, documents: list[dict], top_n: int | None = None) -> list[dict]:
    if not RERANKER_API_KEY:
        return _localfallback_rerank(query, documents)
    payload = json.dumps({"model": RERANKER_MODEL, "query": query, "documents": [d.get("content", d.get("title", ""))[:512] for d in documents], "top_n": top_n or len(documents)}).encode("utf-8")
    try:
        with urlopen(Request(RERANKER_URL, data=payload, headers={"Content-Type": "application/json", "Authorization": f"Bearer {RERANKER_API_KEY}"}), timeout=10) as r:
            results = json.loads(r.read().decode("utf-8")).get("results", [])
    except (URLError, TimeoutError, json.JSONDecodeError):
        return _localfallback_rerank(query, documents)
    out = []
    for item in results:
        if (idx := item.get("index", 0)) < len(documents):
            doc = dict(documents[idx])
            doc["rerank_score"], doc["retrieval_score"] = round(item.get("relevance_score", 0), 4), doc.pop("score", 0)
            out.append(doc)
    return out


def _localfallback_rerank(query: str, documents: list[dict]) -> list[dict]:
    terms, out = query.lower().split(), []
    for src in documents:
        doc = dict(src)
        content = (doc.get("content") or doc.get("title", "")).lower()
        hits = sum(1 for w in terms if w in content)
        orig = doc.pop("score", 0.5)
        doc["rerank_score"], doc["retrieval_score"] = orig * (1 + 0.2 * hits), orig
        out.append(doc)
    return sorted(out, key=lambda d: d.get("rerank_score", 0), reverse=True)
