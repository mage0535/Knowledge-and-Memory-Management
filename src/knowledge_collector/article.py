"""Article collection with SSRF-safe URL discovery and channel routing."""

from __future__ import annotations

from html import unescape
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from bs4 import BeautifulSoup

from runtime_support import CollectionResult
from .channels._http import http_get, http_get_json, validate_public_url
from .note_generator import generate_note
from .web import fetch_url_material

CHANNEL_SOURCES = {"hackernews", "wechat", "reddit", "csdn", "xiaohongshu"}
SITE_FILTERS = {"wechat": "site:mp.weixin.qq.com", "reddit": "site:reddit.com", "csdn": "site:csdn.net", "xiaohongshu": "site:xiaohongshu.com OR site:xhslink.com", "hackernews": "site:news.ycombinator.com"}


class ArticleCollector:
    def collect(self, source: str, keyword: str) -> CollectionResult:
        if keyword.startswith(("http://", "https://")):
            return self._collect_from_url(source, keyword)
        if (url := self._discover_url(source, keyword)):
            return self._collect_from_url(source, url, search_query=keyword)
        title = f"{source}: {keyword}"
        body = f"Source: {source}\nKeyword: {keyword}\n\nNo external article URL could be discovered for this query in the public runtime. The search request was preserved as a structured note for later retry."
        note = generate_note({"title": title, "content": body, "source_type": "article", "source_ref": keyword, "metadata": {"source": source, "discovery": "unresolved"}}, template="article")
        return CollectionResult(source_type="article", title=title, content_preview=body[:500], note_path=note["note_path"], gbrain_slug=note["note_id"], metadata={"source": source, "discovery": "unresolved"})

    def _collect_from_url(self, source: str, url: str, search_query: str = "") -> CollectionResult:
        validate_public_url(url, check_dns=False)
        extra = {"source": source, **({"search_query": search_query, "discovered_url": url} if search_query else {})}
        ext = (source in CHANNEL_SOURCES and _collect_channel_material(source, url)) or fetch_url_material(url, strategy="auto")
        meta = dict(ext.get("metadata") or {}) | extra
        note = generate_note({"title": ext["title"], "content": ext["content"], "content_blocks": ext.get("content_blocks", []), "source_type": "article", "source_ref": url, "metadata": meta}, template="article")
        return CollectionResult(source_type="article", title=ext["title"], content_preview=ext["content"][:500], url=url, note_path=note["note_path"], gbrain_slug=note["note_id"], extractor=ext["extractor"], metadata=meta)

    def _discover_url(self, source: str, keyword: str) -> str | None:
        return (_search_hackernews(keyword) if source == "hackernews" else None) or _search_duckduckgo(source, keyword)


def _collect_channel_material(source: str, url: str) -> dict | None:
    try:
        from .channels import collect_from_channel
        cc = collect_from_channel(source, url)
    except Exception:
        return None
    text = "\n\n".join(b.get("text", "") for b in (getattr(cc, "content_blocks", None) or ()) if b.get("text")).strip()
    if not cc or not text:
        return None
    return {"title": cc.title, "content": text, "content_blocks": cc.content_blocks, "extractor": f"channel:{source}", "metadata": {"platform": cc.source_platform, "author": cc.author, "published_at": cc.published_at, "extraction_quality": cc.extraction_quality}}


def _search_hackernews(keyword: str) -> str | None:
    try:
        data = http_get_json(f"https://hn.algolia.com/api/v1/search?query={quote_plus(keyword)}&tags=story&hitsPerPage=1", timeout=15)
        if hit := (data.get("hits") or [None])[0]:
            return hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID', '')}"
    except Exception:
        pass
    return None


def _search_duckduckgo(source: str, keyword: str) -> str | None:
    q = f"{keyword} {SITE_FILTERS[source]}" if source in SITE_FILTERS else keyword
    try:
        html = http_get(f"https://html.duckduckgo.com/html/?q={quote_plus(q)}", timeout=20, headers={"Referer": "https://duckduckgo.com/"})[2]
    except Exception:
        return None
    for a in BeautifulSoup(html, "html.parser").select("a.result__a, a[data-testid='result-title-a'], .result__body a"):
        if (resolved := _normalize_search_href(a.get("href", "").strip())).startswith(("http://", "https://")):
            return resolved
    return None


def _normalize_search_href(href: str) -> str:
    h = unescape((href or "").strip())
    if h.startswith("//"):
        h = f"https:{h}"
    if "duckduckgo.com/l/?" in h:
        return unquote(parse_qs(urlparse(h).query).get("uddg", [""])[0])
    return h


def collect_article(source: str, keyword: str) -> CollectionResult:
    return ArticleCollector().collect(source, keyword)
