"""arXiv academic paper channel adapter.

Uses arXiv's Atom API for clean metadata + abstract, then opportunistically
fetches arXiv HTML5 rendering (/html/<id>) for full sections when available.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import extract_markdown_links, http_get


ARXIV_ID_RE = re.compile(r"arxiv\.org/(?:abs|pdf|html)/([^?#\s]+)", re.IGNORECASE)
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


class ArxivAdapter(ChannelAdapter):
    platform = "arxiv"

    def can_handle(self, url_or_id: str) -> bool:
        parsed = urlparse((url_or_id or "").strip())
        host = parsed.netloc.lower()
        return (host == "arxiv.org" or host.endswith(".arxiv.org")) and bool(ARXIV_ID_RE.search(url_or_id))

    def fetch(self, url_or_id: str) -> ChannelContent:
        match = ARXIV_ID_RE.search(url_or_id or "")
        if not match:
            return ChannelContent(
                source_platform="arxiv",
                source_url=url_or_id,
                title="arXiv Paper",
                extraction_quality="failed",
                metadata={"error": "invalid arXiv URL"},
            )
        arxiv_id = re.sub(r"\.pdf$", "", match.group(1).strip("/"), flags=re.IGNORECASE)
        api_url = f"https://export.arxiv.org/api/query?id_list={arxiv_id}"
        try:
            _code, _final, xml_text = http_get(api_url, timeout=20)
            root = ET.fromstring(xml_text)
        except Exception as exc:
            return ChannelContent(
                source_platform="arxiv",
                source_url=url_or_id,
                title=f"arXiv:{arxiv_id}",
                extraction_quality="failed",
                metadata={"error": str(exc)},
            )

        entry = root.find("atom:entry", ATOM_NS)
        if entry is None:
            return ChannelContent(
                source_platform="arxiv",
                source_url=url_or_id,
                title=f"arXiv:{arxiv_id}",
                extraction_quality="failed",
                metadata={"error": "arXiv entry not found"},
            )

        title = re.sub(r"\s+", " ", (entry.findtext("atom:title", default="", namespaces=ATOM_NS) or "")).strip()
        summary = re.sub(r"\s+", " ", (entry.findtext("atom:summary", default="", namespaces=ATOM_NS) or "")).strip()
        published = (entry.findtext("atom:published", default="", namespaces=ATOM_NS) or "").strip()
        authors = [
            (a.findtext("atom:name", default="", namespaces=ATOM_NS) or "").strip()
            for a in entry.findall("atom:author", ATOM_NS)
        ]
        authors = [a for a in authors if a]
        categories = [c.attrib.get("term", "") for c in entry.findall("atom:category", ATOM_NS) if c.attrib.get("term")]
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}"
        abs_url = f"https://arxiv.org/abs/{arxiv_id}"

        outbound_links: list[dict[str, str]] = [{"url": pdf_url, "text": f"PDF ({arxiv_id})"}]
        for link_el in entry.findall("atom:link", ATOM_NS):
            href = (link_el.attrib.get("href") or "").strip()
            if href.startswith(("http://", "https://")) and href not in {abs_url, pdf_url}:
                outbound_links.append({"url": href, "text": link_el.attrib.get("title") or "Link"})

        # Opportunistically enrich from arXiv HTML5 paper view when available.
        html_sections = self._fetch_html_sections(arxiv_id)

        parts = [
            f"# {title or arxiv_id}",
            f"Authors: {', '.join(authors)}" if authors else "",
            f"Published: {published} | Categories: {', '.join(categories)}" if (published or categories) else "",
            f"Abstract Page: {abs_url} | PDF: {pdf_url}",
            f"\n## Abstract\n\n{summary}" if summary else "",
            f"\n## Paper Sections\n\n{html_sections}" if html_sections else "",
        ]
        full_text = "\n\n".join(p for p in parts if p).strip()
        outbound_links.extend(extract_markdown_links(summary + "\n" + html_sections))

        return ChannelContent(
            source_platform="arxiv",
            source_url=abs_url,
            title=title or f"arXiv:{arxiv_id}",
            author=", ".join(authors[:8]),
            published_at=published,
            language="en",
            content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": abs_url}],
            extraction_quality="high" if (summary or html_sections) else "low",
            metadata={
                "arxiv_id": arxiv_id,
                "categories": categories,
                "pdf_url": pdf_url,
                "outbound_links": outbound_links[:25],
            },
        )

    @staticmethod
    def _fetch_html_sections(arxiv_id: str, max_chars: int = 16000) -> str:
        try:
            _code, _final, html = http_get(f"https://arxiv.org/html/{arxiv_id}", timeout=12)
        except Exception:
            return ""
        soup = BeautifulSoup(html, "html.parser")
        main = soup.select_one("article.ltx_document") or soup.select_one(".ltx_page_main")
        if not main:
            return ""
        for tag in main(["script", "style", "nav"]):
            tag.decompose()
        chunks: list[str] = []
        total = 0
        for el in main.select("h2, h3, p"):
            txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
            if not txt or len(txt) < 12:
                continue
            prefix = "### " if el.name in {"h2", "h3"} else ""
            piece = f"{prefix}{txt}"
            chunks.append(piece)
            total += len(piece)
            if total >= max_chars:
                break
        return "\n\n".join(chunks).strip()


register_adapter(ArxivAdapter())
