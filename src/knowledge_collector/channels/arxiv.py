"""arXiv academic paper channel adapter (Atom API + opportunistic HTML5 full sections)."""

from __future__ import annotations

import re
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, fail_content, register_adapter
from ._http import extract_markdown_links, http_get

ARXIV_ID_RE = re.compile(r"arxiv\.org/(?:abs|pdf|html)/([^?#\s]+)", re.IGNORECASE)
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


class ArxivAdapter(ChannelAdapter):
    platform = "arxiv"

    def can_handle(self, url_or_id: str) -> bool:
        host = urlparse((url_or_id or "").strip()).netloc.lower()
        return (host == "arxiv.org" or host.endswith(".arxiv.org")) and bool(ARXIV_ID_RE.search(url_or_id))

    def fetch(self, url_or_id: str) -> ChannelContent:
        if not (m := ARXIV_ID_RE.search(url_or_id or "")):
            return fail_content("arxiv", url_or_id, "invalid arXiv URL", title="arXiv Paper")
        arxiv_id = re.sub(r"\.pdf$", "", m.group(1).strip("/"), flags=re.IGNORECASE)
        try:
            root = ET.fromstring(http_get(f"https://export.arxiv.org/api/query?id_list={arxiv_id}", timeout=20)[2])
        except Exception as exc:
            return fail_content("arxiv", url_or_id, str(exc), title=f"arXiv:{arxiv_id}")
        if (entry := root.find("atom:entry", ATOM_NS)) is None:
            return fail_content("arxiv", url_or_id, "arXiv entry not found", title=f"arXiv:{arxiv_id}")

        txt = lambda tag: re.sub(r"\s+", " ", entry.findtext(tag, default="", namespaces=ATOM_NS) or "").strip()
        title, summary, published = txt("atom:title"), txt("atom:summary"), (entry.findtext("atom:published", default="", namespaces=ATOM_NS) or "").strip()
        authors = [n for a in entry.findall("atom:author", ATOM_NS) if (n := (a.findtext("atom:name", default="", namespaces=ATOM_NS) or "").strip())]
        cats = [c.attrib["term"] for c in entry.findall("atom:category", ATOM_NS) if c.attrib.get("term")]
        pdf_url, abs_url = f"https://arxiv.org/pdf/{arxiv_id}", f"https://arxiv.org/abs/{arxiv_id}"
        outbound = [{"url": pdf_url, "text": f"PDF ({arxiv_id})"}] + [
            {"url": h, "text": el.attrib.get("title") or "Link"}
            for el in entry.findall("atom:link", ATOM_NS)
            if (h := (el.attrib.get("href") or "").strip()).startswith(("http://", "https://")) and h not in {abs_url, pdf_url}
        ]
        sections = self._fetch_html_sections(arxiv_id)
        parts = [f"# {title or arxiv_id}", f"Authors: {', '.join(authors)}" if authors else "", f"Published: {published} | Categories: {', '.join(cats)}" if (published or cats) else "", f"Abstract Page: {abs_url} | PDF: {pdf_url}", f"\n## Abstract\n\n{summary}" if summary else "", f"\n## Paper Sections\n\n{sections}" if sections else ""]
        return ChannelContent(
            source_platform="arxiv", source_url=abs_url, title=title or f"arXiv:{arxiv_id}", author=", ".join(authors[:8]), published_at=published, language="en",
            content_blocks=[{"type": "text", "text": "\n\n".join(p for p in parts if p).strip(), "order": 0, "source_ref": abs_url}],
            extraction_quality="high" if (summary or sections) else "low",
            metadata={"arxiv_id": arxiv_id, "categories": cats, "pdf_url": pdf_url, "outbound_links": (outbound + extract_markdown_links(summary + "\n" + sections))[:25]},
        )

    @staticmethod
    def _fetch_html_sections(arxiv_id: str, max_chars: int = 16000) -> str:
        try:
            html = http_get(f"https://arxiv.org/html/{arxiv_id}", timeout=12)[2]
        except Exception:
            return ""
        soup = BeautifulSoup(html, "html.parser")
        if not (main := soup.select_one("article.ltx_document") or soup.select_one(".ltx_page_main")):
            return ""
        for tag in main(["script", "style", "nav"]):
            tag.decompose()
        chunks, total = [], 0
        for el in main.select("h2, h3, p"):
            if len(t := re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()) >= 12:
                piece = f"{'### ' if el.name in {'h2', 'h3'} else ''}{t}"
                chunks.append(piece)
                total += len(piece)
                if total >= max_chars:
                    break
        return "\n\n".join(chunks).strip()


register_adapter(ArxivAdapter())
