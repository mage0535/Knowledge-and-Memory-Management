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
        api_result = _fetch_zhihu_api(url_or_id, cookie_file)
        if api_result is not None:
            return api_result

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

        return _build_zhihu_result(
            title=title,
            author=author,
            published_at=published_at,
            final_url=final_url,
            text_body=text_body,
            outbound=outbound,
        )


def _build_zhihu_result(
    *,
    title: str,
    author: str,
    published_at: str,
    final_url: str,
    text_body: str,
    outbound: list[dict[str, str]],
    extra_meta: dict[str, Any] | None = None,
) -> ChannelContent:
    full_text = f"# {title}\n\nAuthor: {author}\nSource: {final_url}\n\n{text_body}".strip()
    meta: dict[str, Any] = {"outbound_links": outbound[:30]}
    if extra_meta:
        meta.update(extra_meta)
    return ChannelContent(
        source_platform="zhihu",
        source_url=final_url,
        title=title[:180],
        author=author,
        published_at=published_at,
        language="zh",
        content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": final_url}],
        extraction_quality="high",
        metadata=meta,
    )


def _render_zhihu_html_body(body_html: str) -> tuple[str, list[dict[str, str]]]:
    soup = BeautifulSoup(body_html, "html.parser")
    return _html_to_clean_text(soup), _collect_links(soup)


def _merge_links(links: list[dict[str, str]], extra: list[dict[str, str]]) -> None:
    seen = {item["url"] for item in links}
    for item in extra:
        if item["url"] not in seen:
            seen.add(item["url"])
            links.append(item)


def _fetch_zhihu_api(url_or_id: str, cookie_file: str | None) -> ChannelContent | None:
    """Fetch Zhihu zhuanlan article, answer, or question answers via authenticated JSON API."""
    clean_url = (url_or_id or "").strip()
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": clean_url or "https://www.zhihu.com/",
    }

    p_match = re.search(r"zhuanlan\.zhihu\.com/p/(\d+)", clean_url)
    if p_match:
        article_id = p_match.group(1)
        try:
            _code, _final, raw = http_get(
                f"https://zhuanlan.zhihu.com/api/articles/{article_id}",
                timeout=18,
                impersonate="chrome",
                cookies_file=cookie_file,
                headers=headers,
            )
            payload = json.loads(raw)
        except Exception:
            return None
        if isinstance(payload, dict) and payload.get("content") and not payload.get("error"):
            text_body, outbound = _render_zhihu_html_body(str(payload["content"]))
            if text_body:
                author = str(((payload.get("author") or {}).get("name")) or "").strip()
                title = str(payload.get("title") or "Zhihu Article").strip()
                published = str(payload.get("created") or payload.get("updated") or "")
                return _build_zhihu_result(
                    title=title,
                    author=author,
                    published_at=published,
                    final_url=clean_url,
                    text_body=text_body,
                    outbound=outbound,
                    extra_meta={"via": "zhihu-zhuanlan-api"},
                )
        return None

    ans_match = re.search(r"zhihu\.com/(?:question/\d+/)?answer/(\d+)", clean_url)
    if ans_match:
        ans_id = ans_match.group(1)
        api_url = (
            f"https://www.zhihu.com/api/v4/answers/{ans_id}"
            "?include=content,author,voteup_count,created_time,question.title,question.detail"
        )
        try:
            _code, _final, raw = http_get(
                api_url,
                timeout=18,
                impersonate="chrome",
                cookies_file=cookie_file,
                headers=headers,
            )
            payload = json.loads(raw)
        except Exception:
            return None
        if isinstance(payload, dict) and payload.get("content") and not payload.get("error"):
            text_body, outbound = _render_zhihu_html_body(str(payload["content"]))
            if text_body:
                q_title = str(((payload.get("question") or {}).get("title")) or "").strip()
                title = q_title or "Zhihu Answer"
                author = str(((payload.get("author") or {}).get("name")) or "").strip()
                published = str(payload.get("created_time") or "")
                return _build_zhihu_result(
                    title=title,
                    author=author,
                    published_at=published,
                    final_url=clean_url,
                    text_body=text_body,
                    outbound=outbound,
                    extra_meta={"via": "zhihu-answer-api"},
                )
        return None

    q_match = re.search(r"zhihu\.com/question/(\d+)", clean_url)
    if q_match:
        qid = q_match.group(1)
        api_url = (
            f"https://www.zhihu.com/api/v4/questions/{qid}/answers"
            "?include=data[*].content,author,voteup_count,created_time,question.title,question.detail"
            "&limit=5&sort_by=default"
        )
        try:
            _code, _final, raw = http_get(
                api_url,
                timeout=18,
                impersonate="chrome",
                cookies_file=cookie_file,
                headers=headers,
            )
            payload = json.loads(raw)
        except Exception:
            return None
        items = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(items, list) and items and not payload.get("error"):
            q_obj = (items[0].get("question") or {}) if isinstance(items[0], dict) else {}
            title = str(q_obj.get("title") or f"Zhihu Question {qid}").strip()
            sections: list[str] = []
            outbound: list[dict[str, str]] = []
            top_author = ""
            published = ""
            q_detail = str(q_obj.get("detail") or "").strip()
            if q_detail:
                q_text, q_links = _render_zhihu_html_body(q_detail)
                if q_text:
                    sections.append(f"## 问题背景\n\n{q_text}")
                    _merge_links(outbound, q_links)
            for idx, item in enumerate(items[:5], 1):
                if not isinstance(item, dict) or not item.get("content"):
                    continue
                ans_text, ans_links = _render_zhihu_html_body(str(item["content"]))
                if not ans_text:
                    continue
                _merge_links(outbound, ans_links)
                ans_author = str(((item.get("author") or {}).get("name")) or "匿名用户").strip()
                votes = int(item.get("voteup_count") or 0)
                if not top_author:
                    top_author = ans_author
                    published = str(item.get("created_time") or "")
                sections.append(f"## 回答 {idx}（{ans_author}，赞同 {votes}）\n\n{ans_text}")
            if sections:
                return _build_zhihu_result(
                    title=title,
                    author=top_author,
                    published_at=published,
                    final_url=clean_url,
                    text_body="\n\n".join(sections),
                    outbound=outbound,
                    extra_meta={"via": "zhihu-question-api", "answer_count": len(sections)},
                )
    return None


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
