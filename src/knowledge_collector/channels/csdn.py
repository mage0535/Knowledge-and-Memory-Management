"""CSDN article channel adapter."""

from __future__ import annotations

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import http_get


class CsdnAdapter(ChannelAdapter):
    platform = "csdn"

    def can_handle(self, url_or_id: str) -> bool:
        return "csdn.net" in url_or_id

    def fetch(self, url_or_id: str) -> ChannelContent:
        try:
            _code, final_url, html = http_get(
                url_or_id,
                timeout=20,
                impersonate=True,
                headers={"Referer": "https://blog.csdn.net/"},
            )
        except Exception as exc:
            return ChannelContent(
                source_platform="csdn",
                source_url=url_or_id,
                title="CSDN Article",
                extraction_quality="failed",
                metadata={"error": str(exc)},
            )

        soup = BeautifulSoup(html, "html.parser")
        title = (soup.select_one("#articleContentId") or soup.select_one("h1") or soup.title)
        title_text = title.get_text(strip=True) if title else "CSDN Article"

        author_elem = soup.select_one(".follow-nickName") or soup.select_one(".name")
        author = author_elem.get_text(strip=True) if author_elem else ""

        main = soup.select_one("#content_views") or soup.select_one("article")
        if not main:
            return ChannelContent(
                source_platform="csdn",
                source_url=final_url or url_or_id,
                title=title_text,
                extraction_quality="failed",
                metadata={"error": "no CSDN article body found"},
            )

        outbound_links = []
        for a in main.find_all("a", href=True):
            href = str(a.get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                outbound_links.append({"url": href, "text": a.get_text(" ", strip=True)[:120]})
        for tag in main(["script", "style", "noscript", "aside", "nav", ".recommend-box", ".hide-article-box"]):
            tag.decompose()
        for tag in main.select("pre code"):
            tag.replace_with(f"```\n{tag.get_text()}\n```")
        for tag in main.select("code"):
            tag.replace_with(f"`{tag.get_text()}`")
        body = main.get_text("\n", strip=True)

        if not body:
            return ChannelContent(
                source_platform="csdn",
                source_url=final_url or url_or_id,
                title=title_text,
                extraction_quality="failed",
                metadata={"error": "empty CSDN article body"},
            )

        blocks = [{
            "type": "text",
            "text": f"# {title_text}\nAuthor: {author}\n\n{body}",
            "order": 0,
            "source_ref": url_or_id,
        }]

        return ChannelContent(
            source_platform="csdn",
            source_url=final_url or url_or_id,
            title=title_text,
            author=author,
            content_blocks=blocks,
            extraction_quality="high",
            metadata={"outbound_links": outbound_links[:25]},
        )


register_adapter(CsdnAdapter())
