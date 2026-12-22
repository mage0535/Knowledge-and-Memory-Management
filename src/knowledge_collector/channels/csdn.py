"""CSDN article channel adapter."""

from __future__ import annotations

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, fail_content, register_adapter
from ._http import http_get


class CsdnAdapter(ChannelAdapter):
    platform = "csdn"

    def can_handle(self, url_or_id: str) -> bool:
        return "csdn.net" in url_or_id

    def fetch(self, url_or_id: str) -> ChannelContent:
        try:
            _c, final_url, html = http_get(url_or_id, timeout=20, impersonate=True, headers={"Referer": "https://blog.csdn.net/"})
        except Exception as exc:
            return fail_content("csdn", url_or_id, str(exc), title="CSDN Article")
        soup = BeautifulSoup(html, "html.parser")
        t_el, a_el = (soup.select_one("#articleContentId") or soup.select_one("h1") or soup.title), (soup.select_one(".follow-nickName") or soup.select_one(".name"))
        title, author = (t_el.get_text(strip=True) if t_el else "CSDN Article"), (a_el.get_text(strip=True) if a_el else "")
        if not (main := soup.select_one("#content_views") or soup.select_one("article")):
            return fail_content("csdn", final_url or url_or_id, "no CSDN article body found", title=title)
        links = [{"url": h, "text": a.get_text(" ", strip=True)[:120]} for a in main.find_all("a", href=True) if (h := str(a.get("href") or "").strip()).startswith(("http://", "https://"))]
        for tag in main(["script", "style", "noscript", "aside", "nav", ".recommend-box", ".hide-article-box"]):
            tag.decompose()
        for tag in main.select("pre code"):
            tag.replace_with(f"```\n{tag.get_text()}\n```")
        for tag in main.select("code"):
            tag.replace_with(f"`{tag.get_text()}`")
        if not (body := main.get_text("\n", strip=True)):
            return fail_content("csdn", final_url or url_or_id, "empty CSDN article body", title=title)
        return ChannelContent(source_platform="csdn", source_url=final_url or url_or_id, title=title, author=author, content_blocks=[{"type": "text", "text": f"# {title}\nAuthor: {author}\n\n{body}", "order": 0, "source_ref": url_or_id}], extraction_quality="high", metadata={"outbound_links": links[:25]})


register_adapter(CsdnAdapter())
