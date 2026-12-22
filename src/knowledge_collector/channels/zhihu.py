"""Zhihu (知乎专栏/问答) channel adapter with official JSON APIs and HTML fallback."""

from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, fail_content, register_adapter
from ._http import http_get

ZHIHU_BLOCK_MARKERS = ("安全验证", "unhuman", "40362", "您当前请求存在异常", "请您登录后查看更多")


class ZhihuAdapter(ChannelAdapter):
    platform = "zhihu"

    def can_handle(self, url_or_id: str) -> bool:
        host = urlparse((url_or_id or "").strip()).netloc.lower()
        return host == "zhihu.com" or host.endswith(".zhihu.com")

    def fetch(self, url_or_id: str) -> ChannelContent:
        cookie_file = (os.environ.get("KMM_ZHIHU_COOKIE_FILE") or "").strip() or None
        if (api_res := _fetch_zhihu_api(url_or_id, cookie_file)) is not None:
            return api_res
        try:
            _c, final_url, html = http_get(url_or_id, timeout=20, impersonate=True, cookies_file=cookie_file, headers={"Referer": "https://www.zhihu.com/"})
        except Exception as exc:
            return fail_content("zhihu", url_or_id, str(exc), title="Zhihu Article")
        if len(html) < 25000 and any(m in html for m in ZHIHU_BLOCK_MARKERS) and not re.search(r"Post-RichText|RichContent-inner|js-initialData", html):
            return fail_content("zhihu", final_url, "zhihu_verification_required", title="Zhihu Verification Required", blocked=True)

        soup = BeautifulSoup(html, "html.parser")
        if (init := _extract_from_initial_data(soup)):
            title, author, published_at, body_html = init
            text_body, outbound = _render_zhihu_html_body(body_html)
        else:
            t_el = soup.select_one("h1.Post-Title") or soup.select_one("h1.QuestionHeader-title") or soup.select_one("h1") or soup.title
            title = t_el.get_text(" ", strip=True) if t_el else "Zhihu Article"
            a_el = soup.select_one(".AuthorInfo-name") or soup.select_one(".UserLink-link")
            author, published_at = (a_el.get_text(" ", strip=True) if a_el else ""), ""
            if not (body_el := soup.select_one(".Post-RichText") or soup.select_one(".RichContent-inner") or soup.select_one("article")):
                blocked = any(m in soup.get_text(" ", strip=True) for m in ZHIHU_BLOCK_MARKERS)
                return fail_content("zhihu", final_url, "zhihu_verification_required" if blocked else "no Zhihu article body extracted", title="Zhihu Verification Required" if blocked else title, blocked=blocked)
            outbound, text_body = _collect_links(body_el), _html_to_clean_text(body_el)

        if not text_body or (len(text_body) < 120 and any(m in text_body for m in ZHIHU_BLOCK_MARKERS)):
            return fail_content("zhihu", final_url, "zhihu_verification_required_or_empty", title=title, blocked=True)
        return _build_zhihu_result(title=title, author=author, published_at=published_at, final_url=final_url, text_body=text_body, outbound=outbound)


def _build_zhihu_result(*, title: str, author: str, published_at: str, final_url: str, text_body: str, outbound: list[dict[str, str]], extra_meta: dict[str, Any] | None = None) -> ChannelContent:
    full_text = f"# {title}\n\nAuthor: {author}\nSource: {final_url}\n\n{text_body}".strip()
    return ChannelContent(source_platform="zhihu", source_url=final_url, title=title[:180], author=author, published_at=published_at, language="zh", content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": final_url}], extraction_quality="high", metadata={"outbound_links": outbound[:30], **(extra_meta or {})})


def _render_zhihu_html_body(body_html: str) -> tuple[str, list[dict[str, str]]]:
    soup = BeautifulSoup(body_html, "html.parser")
    return _html_to_clean_text(soup), _collect_links(soup)


def _fetch_api_json(api_url: str, clean_url: str, cookie_file: str | None) -> dict[str, Any] | None:
    try:
        payload = json.loads(http_get(api_url, timeout=18, impersonate="chrome", cookies_file=cookie_file, headers={"Accept": "application/json, text/plain, */*", "Referer": clean_url or "https://www.zhihu.com/"})[2])
        return payload if isinstance(payload, dict) and not payload.get("error") else None
    except Exception:
        return None


def _fetch_zhihu_api(url_or_id: str, cookie_file: str | None) -> ChannelContent | None:
    clean_url = (url_or_id or "").strip()
    if (m := re.search(r"zhuanlan\.zhihu\.com/p/(\d+)", clean_url)):
        if (pl := _fetch_api_json(f"https://zhuanlan.zhihu.com/api/articles/{m.group(1)}", clean_url, cookie_file)) and pl.get("content"):
            text_body, outbound = _render_zhihu_html_body(str(pl["content"]))
            if text_body:
                return _build_zhihu_result(title=str(pl.get("title") or "Zhihu Article").strip(), author=str(((pl.get("author") or {}).get("name")) or "").strip(), published_at=str(pl.get("created") or pl.get("updated") or ""), final_url=clean_url, text_body=text_body, outbound=outbound, extra_meta={"via": "zhihu-zhuanlan-api"})
        return None
    if (m := re.search(r"zhihu\.com/(?:question/\d+/)?answer/(\d+)", clean_url)):
        if (pl := _fetch_api_json(f"https://www.zhihu.com/api/v4/answers/{m.group(1)}?include=content,author,voteup_count,created_time,question.title,question.detail", clean_url, cookie_file)) and pl.get("content"):
            text_body, outbound = _render_zhihu_html_body(str(pl["content"]))
            if text_body:
                return _build_zhihu_result(title=str(((pl.get("question") or {}).get("title")) or "").strip() or "Zhihu Answer", author=str(((pl.get("author") or {}).get("name")) or "").strip(), published_at=str(pl.get("created_time") or ""), final_url=clean_url, text_body=text_body, outbound=outbound, extra_meta={"via": "zhihu-answer-api"})
        return None
    if (m := re.search(r"zhihu\.com/question/(\d+)", clean_url)):
        qid = m.group(1)
        pl = _fetch_api_json(f"https://www.zhihu.com/api/v4/questions/{qid}/answers?include=data[*].content,author,voteup_count,created_time,question.title,question.detail&limit=5&sort_by=default", clean_url, cookie_file)
        if isinstance(items := (pl or {}).get("data"), list) and items:
            q_obj = (items[0].get("question") or {}) if isinstance(items[0], dict) else {}
            sections, outbound, seen_u, top_author, published = [], [], set(), "", ""
            add_links = lambda ls: [outbound.append(i) or seen_u.add(i["url"]) for i in ls if i["url"] not in seen_u]
            if (qd := str(q_obj.get("detail") or "").strip()):
                qt, ql = _render_zhihu_html_body(qd)
                if qt:
                    sections.append(f"## 问题背景\n\n{qt}")
                    add_links(ql)
            for idx, item in enumerate(items[:5], 1):
                if isinstance(item, dict) and item.get("content"):
                    at, al = _render_zhihu_html_body(str(item["content"]))
                    if at:
                        add_links(al)
                        aa = str(((item.get("author") or {}).get("name")) or "匿名用户").strip()
                        if not top_author:
                            top_author, published = aa, str(item.get("created_time") or "")
                        sections.append(f"## 回答 {idx}（{aa}，赞同 {int(item.get('voteup_count') or 0)}）\n\n{at}")
            if sections:
                return _build_zhihu_result(title=str(q_obj.get("title") or f"Zhihu Question {qid}").strip(), author=top_author, published_at=published, final_url=clean_url, text_body="\n\n".join(sections), outbound=outbound, extra_meta={"via": "zhihu-question-api", "answer_count": len(sections)})
    return None


def _extract_from_initial_data(soup: BeautifulSoup) -> tuple[str, str, str, str] | None:
    if not (script := soup.select_one("script#js-initialData")) or not script.string:
        return None
    try:
        entities = (json.loads(script.string).get("initialState") or {}).get("entities") or {}
    except ValueError:
        return None
    for key, df, fb in (("articles", "created", "Zhihu Article"), ("answers", "createdTime", "Zhihu Answer")):
        if isinstance(g := entities.get(key), dict) and g and isinstance(item := next(iter(g.values())), dict) and item.get("content"):
            title = str(item.get("title") or ((item.get("question") or {}).get("title")) or "").strip() or fb
            return title, str(((item.get("author") or {}).get("name")) or "").strip(), str(item.get(df) or ""), str(item.get("content") or "")
    return None


def _collect_links(root: Any) -> list[dict[str, str]]:
    links, seen = [], set()
    for a in root.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if "link.zhihu.com/?target=" in href and (qs := parse_qs(urlparse(href).query)).get("target"):
            href = unquote(qs["target"][0])
        if href.startswith(("http://", "https://")) and href not in seen:
            seen.add(href)
            links.append({"url": href, "text": a.get_text(" ", strip=True)[:120]})
    return links


def _html_to_clean_text(root: Any) -> str:
    for tag in root(["script", "style", "noscript"]):
        tag.decompose()
    for pre in root.select("pre"):
        pre.replace_with(f"\n```\n{pre.get_text()}\n```\n")
    return re.sub(r"\n{3,}", "\n\n", root.get_text("\n", strip=True)).strip()


register_adapter(ZhihuAdapter())
