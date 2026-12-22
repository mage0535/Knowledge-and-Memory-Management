"""Juejin (稀土掘金) technical article channel adapter."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, fail_content, register_adapter
from ._http import extract_html_fragment, extract_markdown_links, http_get, http_post_json

JUEJIN_ID_RE = re.compile(r"juejin\.cn/(?:post|spost)/([A-Za-z0-9]+)")


class JuejinAdapter(ChannelAdapter):
    platform = "juejin"

    def can_handle(self, url_or_id: str) -> bool:
        host = urlparse((url_or_id or "").strip()).netloc.lower()
        return (host == "juejin.cn" or host.endswith(".juejin.cn")) and bool(JUEJIN_ID_RE.search(url_or_id))

    def fetch(self, url_or_id: str) -> ChannelContent:
        m = JUEJIN_ID_RE.search(url_or_id or "")
        aid = m.group(1) if m else ""
        if aid:
            try:
                api = http_post_json("https://api.juejin.cn/content_api/v1/article/detail", json_body={"article_id": aid}, timeout=15, headers={"Referer": url_or_id})
                pl = api.get("data") if isinstance(api, dict) else None
                info = (pl or {}).get("article_info") if isinstance(pl, dict) else None
                if isinstance(info, dict) and (info.get("mark_content") or info.get("content")):
                    title = str(info.get("title") or "Juejin Article").strip()
                    author = str(((pl or {}).get("author_user_info") or {}).get("user_name") or "").strip()
                    mark = str(info.get("mark_content") or "").strip()
                    if mark:
                        images = list(dict.fromkeys(re.findall(r"!\[[^\]]*\]\((https?://[^)\s]+)\)", mark)))
                        links = extract_markdown_links(mark)
                    else:
                        mark, links, images = extract_html_fragment(BeautifulSoup(str(info["content"]), "html.parser"), link_limit=30)
                    text = f"# {title}\n\nAuthor: {author}\nSource: {url_or_id}\n\n{mark}".strip()
                    return ChannelContent(source_platform="juejin", source_url=url_or_id, title=title[:180], author=author, language="zh", content_blocks=[{"type": "text", "text": text, "order": 0, "source_ref": url_or_id}], image_assets=images, extraction_quality="high", metadata={"article_id": aid, "outbound_links": links})
            except Exception:
                pass
        try:
            _c, final_url, html = http_get(url_or_id, timeout=20, impersonate=True)
        except Exception as exc:
            return fail_content("juejin", url_or_id, str(exc), title="Juejin Article")
        soup = BeautifulSoup(html, "html.parser")
        t_el = soup.select_one("h1.article-title") or soup.select_one("h1") or soup.title
        title = t_el.get_text(" ", strip=True) if t_el else "Juejin Article"
        a_el = soup.select_one(".author-name .name") or soup.select_one(".username")
        author = a_el.get_text(" ", strip=True) if a_el else ""
        if not (body_el := soup.select_one(".markdown-body") or soup.select_one(".article-content") or soup.select_one("article")):
            return fail_content("juejin", final_url, "no Juejin article body found", title=title)
        body, links, images = extract_html_fragment(body_el, link_limit=30)
        return ChannelContent(source_platform="juejin", source_url=final_url, title=title[:180], author=author, language="zh", content_blocks=[{"type": "text", "text": f"# {title}\n\nAuthor: {author}\nSource: {final_url}\n\n{body}".strip(), "order": 0, "source_ref": final_url}], image_assets=images, extraction_quality="high" if body else "low", metadata={"article_id": aid, "outbound_links": links[:30]})


register_adapter(JuejinAdapter())
