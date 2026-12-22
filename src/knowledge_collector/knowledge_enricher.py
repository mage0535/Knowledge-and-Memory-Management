"""Local-first and web knowledge enrichment for generated notes."""

from __future__ import annotations

import os
from typing import Any

import requests


def _load_env_key(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    return ""


def _search_local_kb(queries: list[str], *, exclude_title: str = "", limit: int = 5) -> list[dict[str, Any]]:
    try:
        from notes_rag import search_notes
    except ImportError:
        return []

    hits: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    exclude_l = (exclude_title or "").strip().lower()
    for q in queries[:2]:
        try:
            rows = search_notes(q)
        except Exception:
            continue
        for row in rows:
            title = str(row.get("title") or "").strip()
            if not title or title.lower() == exclude_l or title.lower() in seen_titles:
                continue
            seen_titles.add(title.lower())
            hits.append(
                {
                    "title": title,
                    "source": row.get("source", "local_note"),
                    "url": row.get("url", ""),
                    "snippet": str(row.get("content") or "")[:240],
                    "score": float(row.get("score", 0.5) or 0.5),
                }
            )
            if len(hits) >= limit:
                return hits
    return hits


def _search_tavily(query: str, *, max_results: int = 4) -> list[dict[str, Any]]:
    api_key = _load_env_key("TAVILY_API_KEY")
    if not api_key:
        return []
    try:
        resp = requests.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": query,
                "max_results": max_results,
                "search_depth": "basic",
            },
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError):
        return []
    results = []
    for item in (data.get("results") or [])[:max_results]:
        results.append(
            {
                "title": str(item.get("title") or "")[:180],
                "url": str(item.get("url") or ""),
                "snippet": str(item.get("content") or "")[:300],
                "source": "tavily",
            }
        )
    return results


def _search_anysearch(query: str, *, max_results: int = 4) -> list[dict[str, Any]]:
    api_key = _load_env_key("ANYSEARCH_API_KEY")
    if not api_key:
        return []
    try:
        from knowledge_augmentation import AnySearchClient
        rows = AnySearchClient(api_key=api_key).search(query, max_results=max_results)
    except Exception:
        return []
    out = []
    for item in (rows or [])[:max_results]:
        if isinstance(item, dict):
            out.append(
                {
                    "title": str(item.get("title") or "")[:180],
                    "url": str(item.get("url") or ""),
                    "snippet": str(item.get("content") or item.get("snippet") or "")[:300],
                    "source": "anysearch",
                }
            )
    return out


def enrich_knowledge(
    title: str,
    keywords: list[str] | None = None,
    *,
    search_local: bool = True,
    search_web: bool = False,
    max_queries: int = 2,
) -> dict[str, Any]:
    """Retrieve related local notes and optional web background knowledge."""
    kws = [k.strip() for k in (keywords or ()) if k and k.strip()]
    queries = [title] if title else []
    if kws:
        queries.append(" ".join([title] + kws[:3]).strip())
    queries = [q for q in queries if q][:max_queries]

    local_related = _search_local_kb(queries, exclude_title=title) if search_local and queries else []
    wikilinks = [f"[[{item['title']}]]" for item in local_related]

    web_related: list[dict[str, Any]] = []
    if search_web and queries:
        seen_urls: set[str] = set()
        for q in queries[:1]:
            batch = _search_tavily(q) or _search_anysearch(q)
            for item in batch:
                u = item.get("url", "")
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    web_related.append(item)

    return {
        "queries": queries,
        "local_related": local_related,
        "wikilinks": wikilinks,
        "web_related": web_related[:5],
    }
