"""Hacker News API channel adapter."""

from __future__ import annotations

from datetime import datetime, timezone
import re

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import extract_markdown_links, http_get_json

HN_BASE = "https://hacker-news.firebaseio.com/v0"


class HackerNewsAdapter(ChannelAdapter):
    platform = "hackernews"

    def can_handle(self, url_or_id: str) -> bool:
        return "news.ycombinator.com" in url_or_id or url_or_id.replace("/", "").isdigit()

    def fetch(self, url_or_id: str, max_comments: int = 20) -> ChannelContent:
        item_id = self._extract_id(url_or_id)
        if not (story := self._fetch_json(f"{HN_BASE}/item/{item_id}.json")):
            raise ValueError(f"HN story not found: {item_id}")
        title, author, score, url, desc = story.get("title") or f"hn-{item_id}", story.get("by", ""), story.get("score", 0), story.get("url", ""), story.get("descendants", 0)
        body = (f"{story.get('text') or ''}\n\nSource: {url}".strip() if url else (story.get("text") or ""))
        outbound = [{"url": url, "text": str(title)[:120]}] if url else []
        comments = [{"by": k.get("by", ""), "text": (k.get("text") or "")[:400]} for kid in story.get("kids", [])[:max_comments] if (k := self._fetch_json(f"{HN_BASE}/item/{kid}.json")) and not k.get("deleted")]
        blocks = [{"type": "text", "text": f"# {title}\n\nAuthor: {author} | Score: {score} | Comments: {desc}\n\n{body}".strip(), "order": 0}]
        for i, c in enumerate(comments):
            blocks.append({"type": "comment", "text": f"**{c['by']}**: {c['text']}", "order": i + 1, "source_ref": f"hn:{item_id}#c{i}"})
            outbound.extend(extract_markdown_links(c["text"]))
        ts = story.get("time")
        return ChannelContent(
            source_platform="hackernews", source_url=url or f"https://news.ycombinator.com/item?id={item_id}", title=title, author=author,
            published_at=datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else "", language="en",
            content_blocks=blocks, extraction_quality="high",
            metadata={"item_id": item_id, "score": score, "descendants": desc, "comment_count": len(comments), "outbound_links": outbound[:25]},
        )

    @staticmethod
    def _extract_id(raw: str) -> str:
        return m.group(1) if (m := re.search(r"(?:id=)?(\d+)", raw)) else raw.strip()

    @staticmethod
    def _fetch_json(url: str) -> dict | None:
        try:
            data = http_get_json(url, timeout=12)
            return data if isinstance(data, dict) else None
        except Exception:
            return None


register_adapter(HackerNewsAdapter())
