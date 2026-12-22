"""Local-first and web knowledge enrichment for generated notes."""

from __future__ import annotations

import os
from typing import Any

from .channels._http import get_pooled_session, is_no_proxy_host


def _search_local_kb(
    queries: list[str],
    *,
    exclude_title: str = "",
    exclude_titles: Any = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    try:
        from notes_rag import search_notes
    except ImportError:
        return []
    excl = (exclude_title or "").strip().lower()
    excluded = {
        str(x).strip().lower()
        for x in ([excl] if excl else []) + list(exclude_titles or ())
        if str(x).strip()
    }
    hits, seen = [], set()
    for q in queries[:2]:
        try:
            rows = search_notes(q)
        except Exception:
            continue
        for r in rows:
            t = str(r.get("title") or "").strip()
            if not t or t.lower() in (excluded | seen):
                continue
            seen.add(t.lower())
            hits.append({"title": t, "source": r.get("source", "local_note"), "url": r.get("url", ""), "snippet": str(r.get("content") or "")[:240], "score": float(r.get("score", 0.5) or 0.5)})
            if len(hits) >= limit:
                return hits
    return hits


def _web_items(rows: list[Any], source: str, limit: int) -> list[dict[str, Any]]:
    return [{"title": str(i.get("title") or "")[:180], "url": str(i.get("url") or ""), "snippet": str(i.get("content") or i.get("snippet") or "")[:300], "source": source} for i in (rows or [])[:limit] if isinstance(i, dict)]


def _search_tavily(query: str, *, max_results: int = 4) -> list[dict[str, Any]]:
    if not (key := os.environ.get("TAVILY_API_KEY", "").strip()):
        return []
    try:
        url = "https://api.tavily.com/search"
        resp = get_pooled_session(force_direct=is_no_proxy_host(url)).post(url, json={"api_key": key, "query": query, "max_results": max_results, "search_depth": "basic"}, headers={"Content-Type": "application/json"}, timeout=15)
        resp.raise_for_status()
        return _web_items(resp.json().get("results") or [], "tavily", max_results)
    except Exception:
        return []


def _search_anysearch(query: str, *, max_results: int = 4) -> list[dict[str, Any]]:
    if not (key := os.environ.get("ANYSEARCH_API_KEY", "").strip()):
        return []
    try:
        from knowledge_augmentation import AnySearchClient
        return _web_items(AnySearchClient(api_key=key).search(query, max_results=max_results), "anysearch", max_results)
    except Exception:
        return []


def enrich_knowledge(
    title: str,
    keywords: list[str] | None = None,
    *,
    exclude_titles: Any = None,
    search_local: bool = True,
    search_web: bool = False,
    max_queries: int = 2,
) -> dict[str, Any]:
    kws = [k.strip() for k in (keywords or ()) if k and k.strip()]
    queries = [q for q in ([title] if title else []) + ([" ".join([title, *kws[:3]]).strip()] if kws else []) if q][:max_queries]
    local = (
        _search_local_kb(queries, exclude_title=title, exclude_titles=exclude_titles)
        if search_local and queries
        else []
    )
    web, seen = [], set()
    if search_web and queries:
        for item in (_search_tavily(queries[0]) or _search_anysearch(queries[0])):
            if (u := item.get("url", "")) and u not in seen:
                seen.add(u)
                web.append(item)
    return {"queries": queries, "local_related": local, "wikilinks": [f"[[{i['title']}]]" for i in local], "web_related": web[:5]}
