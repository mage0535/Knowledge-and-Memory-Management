"""Juejin (稀土掘金) technical article channel adapter."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import extract_markdown_links, http_get, http_post_json


JUEJIN_ID_RE = re.compile(r"juejin\.cn/(?:post|spost)/([A-Za-z0-9]+)")


class JuejinAdapter(ChannelAdapter):
    platform = "juejin"

    def can_handle(self, url_or_id: str) -> bool:
        parsed = urlparse((url_or_id or "").strip())
        host = parsed.netloc.lower()
        return (host == "juejin.cn" or host.endswith(".juejin.cn")) and bool(JUEJIN_ID_RE.search(url_or_id))

    def fetch(self, url_or_id: str) -> ChannelContent:
        match = JUEJIN_ID_RE.search(url_or_id or "")
        article_id = match.group(1) if match else ""

        if article_id:
            try:
                api_data = http_post_json(
                    "https://api.juejin.cn/content_api/v1/article/detail",
                    json_body={"article_id": article_id},
                    timeout=15,
                    headers={"Referer": url_or_id},
                )
                payload = api_data.get("data") if isinstance(api_data, dict) else None
                info = (payload or {}).get("article_info") if isinstance(payload, dict) else None
                author_info = (payload or {}).get("author_user_info") if isinstance(payload, dict) else None
                if isinstance(info, dict) and (info.get("mark_content") or info.get("content")):
                    title = str(info.get("title") or "Juejin Article").strip()
                    author = str((author_info or {}).get("user_name") or "").strip()
                    mark = str(info.get("mark_content") or "").strip()
                    if not mark and info.get("content"):
                        mark = BeautifulSoup(str(info["content"]), "html.parser").get_text("\n", strip=True)
                    full_text = f"# {title}\n\nAuthor: {author}\nSource: {url_or_id}\n\n{mark}".strip()
                    return ChannelContent(
                        source_platform="juejin",
                        source_url=url_or_id,
                        title=title[:180],
                        author=author,
                        language="zh",
                        content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": url_or_id}],
                        extraction_quality="high",
                        metadata={
                            "article_id": article_id,
                            "outbound_links": extract_markdown_links(mark),
                        },
                    )
            except Exception:
                pass

        # Fallback: direct HTML page parsing
        try:
            _code, final_url, html = http_get(url_or_id, timeout=20, impersonate=True)
        except Exception as exc:
            return ChannelContent(
                source_platform="juejin",
                source_url=url_or_id,
                title="Juejin Article",
                extraction_quality="failed",
                metadata={"error": str(exc)},
            )

        soup = BeautifulSoup(html, "html.parser")
        title_el = soup.select_one("h1.article-title") or soup.select_one("h1") or soup.title
        title = title_el.get_text(" ", strip=True) if title_el else "Juejin Article"
        author_el = soup.select_one(".author-name .name") or soup.select_one(".username")
        author = author_el.get_text(" ", strip=True) if author_el else ""
        body_el = soup.select_one(".markdown-body") or soup.select_one(".article-content") or soup.select_one("article")
        if not body_el:
            return ChannelContent(
                source_platform="juejin",
                source_url=final_url,
                title=title,
                extraction_quality="failed",
                metadata={"error": "no Juejin article body found"},
            )
        links = [
            {"url": str(a.get("href")), "text": a.get_text(" ", strip=True)[:120]}
            for a in body_el.find_all("a", href=True)
            if str(a.get("href") or "").startswith(("http://", "https://"))
        ]
        body = body_el.get_text("\n", strip=True)
        full_text = f"# {title}\n\nAuthor: {author}\nSource: {final_url}\n\n{body}".strip()
        return ChannelContent(
            source_platform="juejin",
            source_url=final_url,
            title=title[:180],
            author=author,
            language="zh",
            content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": final_url}],
            extraction_quality="high" if body else "low",
            metadata={"article_id": article_id, "outbound_links": links[:30]},
        )


register_adapter(JuejinAdapter())
