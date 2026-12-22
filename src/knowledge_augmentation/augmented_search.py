"""Augmented Search — FTS5 local-first search with automatic AnySearch vertical fallback."""

from __future__ import annotations

import logging
from typing import Optional

from .anysearch_client import AnySearchClient, AnySearchError
from .config import AugmentationConfig, load_config
from notes_rag import search_notes as search_kmm_notes


logger = logging.getLogger("kmm.augmentation.search")


class AugmentedSearch:
    """搜索增广器 — 本地 FTS5/RAG 优先 + web 回落"""

    def __init__(self, config: Optional[AugmentationConfig] = None):
        self.cfg = config or load_config()
        self._anysearch: Optional[AnySearchClient] = None

    def search(
        self,
        query: str,
        domain: str = "",
        domains: Optional[list[str]] = None,
        local_only: bool = False,
        web_only: bool = False,
    ) -> dict:
        if self.cfg.local_first is False and not local_only and not web_only:
            return {"query": query, "source": "web", "local_weight": 0.0, "results": self._search_web(query, domain, domains), "augmented": True}
        if web_only:
            return self._search_web(query, domain, domains)

        local_results = self._search_local(query)
        local_weight = self._score_local(local_results)
        if local_weight >= self.cfg.fallback_threshold or local_only:
            return {"query": query, "source": "local", "local_weight": local_weight, "results": local_results, "augmented": False}

        web_results = self._search_web(query, domain, domains, local_hint=local_results)
        return {"query": query, "source": "web" if not local_results else "hybrid", "local_weight": local_weight, "results": local_results + web_results, "augmented": True}

    def list_domains(self) -> list[dict]:
        try:
            return self._get_anysearch().list_domains()
        except AnySearchError as e:
            logger.warning("list_domains failed: %s", e)
            return []

    def _get_anysearch(self) -> AnySearchClient:
        if self._anysearch is None:
            self._anysearch = AnySearchClient(api_key=self.cfg.anysearch_api_key, endpoint=self.cfg.anysearch_endpoint)
        return self._anysearch

    def _search_local(self, query: str) -> list[dict]:
        results = [
            {
                "source": row.get("source", "local_note"),
                "title": row.get("title", ""),
                "content": row.get("content", "")[:300],
                "score": row.get("score", 0.5),
                "url": row.get("url", ""),
            }
            for row in search_kmm_notes(query)[: self.cfg.max_local_results]
        ]
        results.sort(key=lambda r: r.get("score", 0), reverse=True)
        return results[: self.cfg.max_local_results]

    def _score_local(self, results: list[dict]) -> float:
        return max((r.get("score", 0) for r in results), default=0.0)

    def _search_web(self, query: str, domain: str = "", domains: Optional[list[str]] = None, local_hint: Optional[list] = None) -> list[dict]:
        client = self._get_anysearch()
        results = []
        try:
            mapped = self.cfg.domain_mapping.get(domain, domain) if domain else ""
            for d in domains or ([mapped] if domain else [""]):
                for item in client.search(query=query, domain=d, max_results=self.cfg.max_web_results) or []:
                    if isinstance(item, dict):
                        title, content, url = item.get("title", item.get("name", "")), item.get("content", item.get("description", "")), item.get("url", item.get("link", ""))
                    else:
                        title, content, url = "", str(item)[:300], ""
                    results.append({"source": f"anysearch/{d}" if d else "anysearch", "title": title[:200], "content": (content or "")[:500], "score": 0.7, "url": url, "domain": d})
        except AnySearchError as e:
            logger.warning("AnySearch web search failed: %s", e)
        return results[: self.cfg.max_web_results]
