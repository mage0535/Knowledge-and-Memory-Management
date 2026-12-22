"""Article collection with real URL discovery and channel routing."""

from __future__ import annotations

from html import unescape
import json
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

import requests
from bs4 import BeautifulSoup

from runtime_support import CollectionResult
from .note_generator import generate_note
from .web import collect_web, fetch_url_material


CHANNEL_SOURCES = {"hackernews", "wechat", "reddit", "csdn", "xiaohongshu"}
SITE_FILTERS = {
    "wechat": "site:mp.weixin.qq.com",
    "reddit": "site:reddit.com",
    "csdn": "site:csdn.net",
    "xiaohongshu": "site:xiaohongshu.com OR site:xhslink.com",
    "hackernews": "site:news.ycombinator.com",
}


class ArticleCollector:
    """Collect article content from direct URLs, channels, and keyword discovery."""

    def collect(self, source: str, keyword: str) -> CollectionResult:
        if keyword.startswith("http://") or keyword.startswith("https://"):
            return self._collect_from_url(source, keyword)

        discovered_url = self._discover_url(source, keyword)
        if discovered_url:
            result = self._collect_from_url(source, discovered_url)
            result.metadata.setdefault("search_query", keyword)
            result.metadata.setdefault("discovered_url", discovered_url)
            return result

        title = f"{source}: {keyword}"
        body = (
            f"Source: {source}\n"
            f"Keyword: {keyword}\n\n"
            "No external article URL could be discovered for this query in the public runtime. "
            "The search request was preserved as a structured note for later retry."
        )
        note = generate_note(
            {
                "title": title,
                "content": body,
                "source_type": "article",
                "source_ref": keyword,
                "metadata": {"source": source, "discovery": "unresolved"},
            },
            template="article",
        )
        return CollectionResult(
            source_type="article",
            title=title,
            content_preview=body[:500],
            note_path=note["note_path"],
            gbrain_slug=note["note_id"],
            metadata={"source": source, "discovery": "unresolved"},
        )

    def _collect_from_url(self, source: str, url: str) -> CollectionResult:
        if source in CHANNEL_SOURCES:
            extracted = _collect_channel_material(source, url)
            if extracted:
                note = generate_note(
                    {
                        "title": extracted["title"],
                        "content": extracted["content"],
                        "content_blocks": extracted.get("content_blocks", []),
                        "source_type": "article",
                        "source_ref": url,
                        "metadata": extracted["metadata"] | {"source": source},
                    },
                    template="article",
                )
                return CollectionResult(
                    source_type="article",
                    title=extracted["title"],
                    content_preview=extracted["content"][:500],
                    url=url,
                    note_path=note["note_path"],
                    gbrain_slug=note["note_id"],
                    extractor=extracted["extractor"],
                    metadata=extracted["metadata"] | {"source": source},
                )

        result = collect_web(url, strategy="auto")
        result.source_type = "article"
        result.metadata["source"] = source
        return result

    def _discover_url(self, source: str, keyword: str) -> str | None:
        if source == "hackernews":
            url = _search_hackernews(keyword)
            if url:
                return url
        return _search_duckduckgo(source, keyword)


def _collect_channel_material(source: str, url: str) -> dict | None:
    try:
        from .channels import collect_from_channel
    except ImportError:
        return None
    try:
        channel_content = collect_from_channel(source, url)
    except Exception:
        return None
    if not channel_content or not channel_content.content_blocks:
        return None
    text = "\n\n".join(block.get("text", "") for block in channel_content.content_blocks if block.get("text")).strip()
    if not text:
        return None
    return {
        "title": channel_content.title,
        "content": text,
        "content_blocks": channel_content.content_blocks,
        "extractor": f"channel:{source}",
        "metadata": {
            "platform": channel_content.source_platform,
            "author": channel_content.author,
            "published_at": channel_content.published_at,
            "extraction_quality": channel_content.extraction_quality,
        },
    }


def _search_hackernews(keyword: str) -> str | None:
    try:
        response = requests.get(
            "https://hn.algolia.com/api/v1/search",
            params={"query": keyword, "tags": "story", "hitsPerPage": 1},
            timeout=15,
            headers={"User-Agent": "KMM/0.2.0"},
        )
        response.raise_for_status()
        data = response.json()
    except Exception:
        return None
    hits = data.get("hits") or []
    if not hits:
        return None
    hit = hits[0]
    return hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID', '')}"


def _search_duckduckgo(source: str, keyword: str) -> str | None:
    query = keyword
    site_filter = SITE_FILTERS.get(source)
    if site_filter:
        query = f"{keyword} {site_filter}"
    url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
    try:
        response = requests.get(url, timeout=20, headers={"User-Agent": "KMM/0.2.0", "Referer": "https://duckduckgo.com/"})
        response.raise_for_status()
    except Exception:
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    for anchor in soup.select("a.result__a, a[data-testid='result-title-a'], .result__body a"):
        href = anchor.get("href", "").strip()
        resolved = _normalize_search_href(href)
        if resolved and resolved.startswith(("http://", "https://")):
            return resolved
    return None


def _normalize_search_href(href: str) -> str:
    if not href:
        return ""
    if href.startswith("//"):
        return f"https:{href}"
    if "duckduckgo.com/l/?" in href:
        parsed = urlparse(href)
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        return unquote(target)
    return unescape(href)


def collect_article(source: str, keyword: str) -> CollectionResult:
    return ArticleCollector().collect(source, keyword)
