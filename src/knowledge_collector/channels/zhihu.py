"""Zhihu (知乎专栏/问答) channel adapter.

Supports direct CN fetch with optional Chrome TLS impersonation and optional
user-provided cookie file (KMM_ZHIHU_COOKIE_FILE). Refuses to archive Zhihu
anti-bot verification shells cleanly.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import http_get


ZHIHU_BLOCK_MARKERS = (
    "安全验证",
    "unhuman",
    "40362",
    "您当前请求存在异常",
    "请您登录后查看更多",
)


class ZhihuAdapter(ChannelAdapter):
    platform = "zhihu"

    def can_handle(self, url_or_id: str) -> bool:
        parsed = urlparse((url_or_id or "").strip())
        host = parsed.netloc.lower()
        return host == "zhihu.com" or host.endswith(".zhihu.com")

    def fetch(self, url_or_id: str) -> ChannelContent:
        cookie_file = (os.environ.get("KMM_ZHIHU_COOKIE_FILE") or "").strip() or None
        try:
            _code, final_url, html = http_get(
                url_or_id,
                timeout=20,
                impersonate=True,
                cookies_file=cookie_file,
                headers={"Referer": "https://www.zhihu.com/"},
            )
        except Exception as exc:
            return ChannelContent(
                source_platform="zhihu",
                source_url=url_or_id,
                title="Zhihu Article",
                extraction_quality="failed",
                metadata={"error": str(exc)},
            )

        if any(marker in html for marker in ZHIHU_BLOCK_MARKERS) and len(html) < 25000:
            if not re.search(r"Post-RichText|RichContent-inner|js-initialData", html):
                return ChannelContent(
                    source_platform="zhihu",
                    source_url=final_url,
                    title="Zhihu Verification Required",
                    extraction_quality="failed",
                    metadata={"error": "zhihu_verification_required", "blocked": True},
                )

        soup = BeautifulSoup(html, "html.parser")
        parsed_initial = _extract_from_initial_data(soup)
        if parsed_initial:
            title, author, published_at, body_html = parsed_initial
            content_soup = BeautifulSoup(body_html, "html.parser")
            outbound = _collect_links(content_soup)
            text_body = _html_to_clean_text(content_soup)
        else:
            title_el = (
                soup.select_one("h1.Post-Title")
                or soup.select_one("h1.QuestionHeader-title")
                or soup.select_one("h1")
                or soup.title
            )
            title = title_el.get_text(" ", strip=True) if title_el else "Zhihu Article"
            author_el = soup.select_one(".AuthorInfo-name") or soup.select_one(".UserLink-link")
            author = author_el.get_text(" ", strip=True) if author_el else ""
            published_at = ""
            body_el = soup.select_one(".Post-RichText") or soup.select_one(".RichContent-inner") or soup.select_one("article")
            if not body_el:
                if any(marker in soup.get_text(" ", strip=True) for marker in ZHIHU_BLOCK_MARKERS):
                    return ChannelContent(
                        source_platform="zhihu",
                        source_url=final_url,
                        title="Zhihu Verification Required",
                        extraction_quality="failed",
                        metadata={"error": "zhihu_verification_required", "blocked": True},
                    )
                return ChannelContent(
                    source_platform="zhihu",
                    source_url=final_url,
                    title=title,
                    extraction_quality="failed",
                    metadata={"error": "no Zhihu article body extracted"},
                )
            outbound = _collect_links(body_el)
            text_body = _html_to_clean_text(body_el)

        if not text_body or (len(text_body) < 120 and any(m in text_body for m in ZHIHU_BLOCK_MARKERS)):
            return ChannelContent(
                source_platform="zhihu",
                source_url=final_url,
                title=title,
                extraction_quality="failed",
                metadata={"error": "zhihu_verification_required_or_empty", "blocked": True},
            )

        full_text = f"# {title}\n\nAuthor: {author}\nSource: {final_url}\n\n{text_body}".strip()
        return ChannelContent(
            source_platform="zhihu",
            source_url=final_url,
            title=title[:180],
            author=author,
            published_at=published_at,
            language="zh",
            content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": final_url}],
            extraction_quality="high",
            metadata={"outbound_links": outbound[:30]},
        )


def _extract_from_initial_data(soup: BeautifulSoup) -> tuple[str, str, str, str] | None:
    script = soup.select_one("script#js-initialData")
    if not script or not script.string:
        return None
    try:
        data = json.loads(script.string)
    except ValueError:
        return None
    entities = ((data.get("initialState") or {}).get("entities") or {})
    articles = entities.get("articles") or {}
    if isinstance(articles, dict) and articles:
        art = next(iter(articles.values()))
        if isinstance(art, dict) and art.get("content"):
            author_name = ((art.get("author") or {}).get("name")) or ""
            return (
                str(art.get("title") or "Zhihu Article").strip(),
                str(author_name).strip(),
                str(art.get("created") or ""),
                str(art.get("content") or ""),
            )
    answers = entities.get("answers") or {}
    if isinstance(answers, dict) and answers:
        ans = next(iter(answers.values()))
        if isinstance(ans, dict) and ans.get("content"):
            q = ans.get("question") or {}
            title = str(q.get("title") or "").strip() or "Zhihu Answer"
            author_name = ((ans.get("author") or {}).get("name")) or ""
            return (
                title,
                str(author_name).strip(),
                str(ans.get("createdTime") or ""),
                str(ans.get("content") or ""),
            )
    return None


def _collect_links(root: Any) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for a in root.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if "link.zhihu.com/?target=" in href:
            from urllib.parse import parse_qs, unquote

            qs = parse_qs(urlparse(href).query)
            if qs.get("target"):
                href = unquote(qs["target"][0])
        if href.startswith(("http://", "https://")) and href not in seen:
            seen.add(href)
            links.append({"url": href, "text": a.get_text(" ", strip=True)[:120]})
    return links


def _html_to_clean_text(root: Any) -> str:
    for tag in root(["script", "style", "noscript"]):
        tag.decompose()
    for code_pre in root.select("pre"):
        code_pre.replace_with(f"\n```\n{code_pre.get_text()}\n```\n")
    return re.sub(r"\n{3,}", "\n\n", root.get_text("\n", strip=True)).strip()


register_adapter(ZhihuAdapter())
