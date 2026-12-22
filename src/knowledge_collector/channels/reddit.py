"""Reddit structured thread & subreddit channel adapter (cookie-less & optional OAuth/cookies)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse, urlunparse
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
import requests

from . import ChannelAdapter, ChannelContent, fail_content, register_adapter
from ._http import API_HEADERS, extract_markdown_links, http_get, validate_public_url

ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}
_OAUTH_LOCK = threading.Lock()
_OAUTH_CACHE: dict[str, Any] = {}
_HTML_BLOCK_MARKERS = ("you've been blocked", "blocked by network security", "whoa there, pardner", "prove your humanity")
_REDDIT_HOSTS = frozenset({"reddit.com", "www.reddit.com", "old.reddit.com", "np.reddit.com", "new.reddit.com", "sh.reddit.com", "m.reddit.com", "redd.it"})
_UI_CHROME_LINES = frozenset({
    "open sort options", "best", "hot", "new", "top", "rising", "today", "now", "this week", "this month",
    "this year", "all time", "change post view", "card", "compact", "open comment sort options",
    "controversial", "old", "q&a", "sort by:", "learn more",
})
_CHROME_LINK_RE = re.compile(r"^\[(?:Feed|About|Best|Hot|New|Top|Rising|Now|Today|This Week|This Month|This Year|All Time|Card|Compact|Controversial|Old|Q&A)\]\(https://www\.reddit\.com/r/[^)]+\)$")


def _reddit_user_agent() -> str:
    return (os.environ.get("KMM_REDDIT_USER_AGENT") or "").strip() or "linux:kmm-knowledge-collector:v0.4 (by /u/kmm_reader)"


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if isinstance(val, str):
            m = re.search(r"-?\d+", val.replace(",", ""))
            return int(m.group(0)) if m else default
        return int(val)
    except (TypeError, ValueError):
        return default


def _subreddit_from_url(url: str) -> str:
    m = re.search(r"/r/([A-Za-z0-9_]+)(?:/(?:hot|new|top|rising|controversial))?/?$", (url or "").rstrip("/"), re.IGNORECASE)
    return m.group(1) if m else ""


def _resolve_reddit_proxy(*, authenticated: bool) -> str | None:
    if explicit := (os.environ.get("KMM_REDDIT_PROXY") or "").strip():
        return "" if explicit.lower() == "direct" else explicit
    if authenticated and (vp := (os.environ.get("KMM_VIDEO_PROXY") or "").strip()):
        return vp
    return None


def _proxy_dict(proxy: str | None) -> tuple[bool, dict[str, str] | None]:
    if proxy is None:
        return False, None
    c = proxy.strip()
    return (True, None) if not c else (False, {"http": c, "https": c})


def _post_reddit_oauth_token(client_id: str, client_sec: str, user_agent: str, proxy: str | None) -> tuple[str, float]:
    force_direct, proxies = _proxy_dict(proxy)
    with requests.Session() as sess:
        if force_direct:
            sess.trust_env = False
        resp = sess.post(
            "https://www.reddit.com/api/v1/access_token",
            auth=(client_id, client_sec),
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": user_agent},
            proxies=proxies,
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
    bearer_val = str(payload.get("access_token") or "").strip()
    if not bearer_val:
        raise RuntimeError("reddit oauth response missing access_token")
    return bearer_val, time.time() + max(60, _safe_int(payload.get("expires_in"), 3600))


def _get_oauth_token(client_id: str, client_sec: str, user_agent: str, proxy: str | None) -> str:
    now = time.time()
    with _OAUTH_LOCK:
        if _OAUTH_CACHE.get("client_id") == client_id and _OAUTH_CACHE.get("access_cred") and float(_OAUTH_CACHE.get("expires_at") or 0) > now + 30:
            return str(_OAUTH_CACHE["access_cred"])
        bearer_val, expires_at = _post_reddit_oauth_token(client_id, client_sec, user_agent, proxy)
        _OAUTH_CACHE.update({"client_id": client_id, "access_cred": bearer_val, "expires_at": expires_at})
        return bearer_val


def _archive_get(target_url: str, *, timeout: int = 8) -> tuple[int, str, str]:
    api_headers = dict(API_HEADERS)
    try:
        return http_get(target_url, timeout=timeout, headers=api_headers, proxy="")
    except Exception as first_exc:
        if fb := (os.environ.get("KMM_VIDEO_PROXY") or "").strip():
            return http_get(target_url, timeout=timeout, headers=api_headers, proxy=fb)
        raise first_exc


def _is_non_reddit_http(url: str) -> bool:
    if not url.startswith(("http://", "https://")):
        return False
    host = (urlparse(url).hostname or "").lower()
    return not any(host == d or host.endswith(f".{d}") for d in ("reddit.com", "redditmedia.com", "redditstatic.com", "redd.it"))


def _normalize_reddit_input(url_or_id: str) -> str:
    raw = url_or_id.strip()
    if not raw.startswith(("http://", "https://")):
        if raw.startswith("/r/") or raw.startswith("r/"):
            return f"https://www.reddit.com/r/{re.sub(r'^/?(?:r/)+', '', raw).lstrip('/')}"
        return f"https://www.reddit.com{raw}" if raw.startswith("/") else f"https://www.reddit.com/r/{raw}"
    p = urlparse(raw)
    if (p.hostname or "").lower() == "redd.it" and p.path.strip("/"):
        return f"https://www.reddit.com/comments/{p.path.strip('/')}"
    cleaned_path = re.sub(r"/r/(?:r/)+", "/r/", p.path)
    return urlunparse(p._replace(path=cleaned_path))


class RedditAdapter(ChannelAdapter):
    platform = "reddit"

    def can_handle(self, url_or_id: str) -> bool:
        raw = (url_or_id or "").strip()
        if not raw:
            return False
        if re.match(r"^/?r/[A-Za-z0-9_]{2,}(?:/.*)?$", raw):
            return True
        host = (urlparse(raw).hostname or "").lower().rstrip(".")
        return host in _REDDIT_HOSTS or host.endswith((".reddit.com", ".redd.it"))

    def fetch(self, url_or_id: str, max_comments: int = 30) -> ChannelContent:
        post_url = _normalize_reddit_input(url_or_id)
        validate_public_url(post_url, check_dns=False)
        clean_base = urlunparse(urlparse(post_url)._replace(query="", fragment="")).rstrip("/")

        errors: list[str] = []
        cookie_file = (os.environ.get("KMM_REDDIT_COOKIE_FILE") or "").strip() or None
        cid, csec = (os.environ.get("REDDIT_CLIENT_ID") or "").strip(), (os.environ.get("REDDIT_CLIENT_SECRET") or "").strip()
        has_oauth = bool(cid and csec)
        reddit_proxy = _resolve_reddit_proxy(authenticated=bool(cookie_file or has_oauth))

        strategies = [
            *((("oauth", lambda: self._fetch_oauth(clean_base, post_url, max_comments, client_id=cid, client_sec=csec, proxy=reddit_proxy)),) if has_oauth else ()),
            ("json", lambda: self._fetch_suffix(clean_base, ".json", {"Accept": "application/json", **({} if cookie_file else {"User-Agent": "Mozilla/5.0 (compatible; KMM-Collector/0.4)"})}, cookie_file, reddit_proxy, errors, lambda txt: (d := json.loads(txt)) and (self._parse_json_thread(d, post_url, max_comments) or self._parse_json_listing(d, post_url)))),
            *((("old_html", lambda: self._fetch_old_reddit_html(clean_base, post_url, max_comments, cookie_file=cookie_file, proxy=reddit_proxy)),) if cookie_file else ()),
            ("rss", lambda: self._fetch_suffix(clean_base, ".rss", {"User-Agent": "Mozilla/5.0 (compatible; KMM-Collector/0.4)", "Accept": "application/atom+xml,application/xml"}, cookie_file, reddit_proxy, errors, lambda txt: self._parse_atom_feed(txt, post_url, max_comments))),
            ("anysearch-extract", lambda: self._fetch_anysearch_extract(post_url)),
            ("arctic-shift", lambda: self._fetch_archive_source("arctic-shift", clean_base, post_url, max_comments)),
            ("pullpush", lambda: self._fetch_archive_source("pullpush", clean_base, post_url, max_comments)),
        ]
        for name, step in strategies:
            try:
                if (res := step()) is not None:
                    return res
            except Exception as exc:
                errors.append(f"{name}: {exc}")
        return fail_content("reddit", post_url, "; ".join(errors) or "reddit fetch failed", title="Reddit Thread", blocked=True)

    def _fetch_suffix(self, clean_base: str, suffix: str, hdrs: dict[str, str], cookie_file: str | None, proxy: str | None, errors: list[str], parser: Any) -> ChannelContent | None:
        for candidate in (f"{clean_base}{suffix}", clean_base.replace("www.reddit.com", "old.reddit.com") + suffix):
            try:
                kw = {"timeout": 18, "impersonate": True, "cookies_file": cookie_file, "headers": hdrs, **({"proxy": proxy} if proxy is not None else {})}
                if (res := parser(http_get(candidate, **kw)[2])) is not None:
                    return res
            except Exception as exc:
                errors.append(f"{suffix[1:]}({candidate}): {exc}")
        return None

    def _fetch_anysearch_extract(self, post_url: str) -> ChannelContent | None:
        if not (cred := (os.environ.get("ANYSEARCH_API_KEY") or "").strip()):
            return None
        try:
            from knowledge_augmentation import AnySearchClient
        except ImportError:
            from ...knowledge_augmentation import AnySearchClient  # type: ignore[no-redef]

        endpoint = (os.environ.get("ANYSEARCH_ENDPOINT") or "").strip()
        client = AnySearchClient(api_key=cred, endpoint=endpoint) if endpoint else AnySearchClient(api_key=cred)
        detail = client.extract_detail(post_url)
        raw_title, raw_content = str(detail.get("title") or "").strip(), str(detail.get("content") or "").strip()
        if not raw_content:
            return None
        head = f"{raw_title}\n{raw_content[:600]}".lower()
        if "removed by moderator" in head or "welcome to reddit" in raw_title.lower() or raw_title.lower() == "[deleted]" or any(m in head for m in _HTML_BLOCK_MARKERS):
            return None
        cleaned = _clean_anysearch_reddit_markdown(raw_content)
        if len(cleaned) < 120:
            return None

        sub_m = re.search(r"/r/([A-Za-z0-9_]+)", post_url, re.IGNORECASE)
        sub, is_thread = (sub_m.group(1) if sub_m else ""), ("/comments/" in post_url)
        title = raw_title
        if not is_thread and sub and (not title or title.lower() in (sub.lower(), "reddit")):
            suffix = post_url.rstrip("/").rsplit("/", 1)[-1] or "feed"
            title = f"r/{sub}" if suffix.lower() == sub.lower() else f"r/{sub} ({suffix})"
        elif not title or title.lower() == sub.lower():
            hm = re.search(r"^#\s+(.+)$", cleaned, re.MULTILINE)
            title = hm.group(1).strip() if hm else (f"r/{sub}" if sub else "Reddit")
        title = re.sub(r"\s+", " ", re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", title)).strip()
        outbound = [l for l in extract_markdown_links(cleaned) if _is_non_reddit_http(l["url"])]
        return ChannelContent(
            source_platform="reddit", source_url=post_url, title=title[:180], author="", published_at="", language="en",
            content_blocks=[{"type": "text", "text": f"# {title}\nSource: {post_url}\n\n{cleaned}".strip(), "order": 0, "source_ref": post_url}],
            extraction_quality="high" if is_thread else "medium",
            metadata={"subreddit": sub, "via": "anysearch-extract", "outbound_links": outbound[:25]},
        )

    def _fetch_oauth(self, clean_base: str, post_url: str, max_comments: int, *, client_id: str, client_sec: str, proxy: str | None) -> ChannelContent | None:
        ua = _reddit_user_agent()
        bearer = _get_oauth_token(client_id, client_sec, ua, proxy)
        req_path = urlparse(clean_base).path or "/"
        data = json.loads(http_get(
            f"https://oauth.reddit.com{req_path}.json?limit={max(25, max_comments)}", timeout=18,
            headers={"Authorization": f"Bearer {bearer}", "User-Agent": ua, "Accept": "application/json"}, proxy=proxy,
        )[2])
        return self._parse_json_thread(data, post_url, max_comments, via="oauth") or self._parse_json_listing(data, post_url, via="oauth-subreddit")

    def _fetch_old_reddit_html(self, clean_base: str, post_url: str, max_comments: int, *, cookie_file: str, proxy: str | None) -> ChannelContent | None:
        old_url = clean_base.replace("www.reddit.com", "old.reddit.com").replace("sh.reddit.com", "old.reddit.com").rstrip("/") + "/"
        html_txt = http_get(old_url, timeout=18, impersonate="chrome", cookies_file=cookie_file, headers={"Referer": "https://old.reddit.com/"}, proxy=proxy)[2]
        return self._parse_old_reddit_html(html_txt, post_url, max_comments)

    def _parse_old_reddit_html(self, html: str, post_url: str, max_comments: int) -> ChannelContent | None:
        if not html:
            return None
        soup = BeautifulSoup(html, "html.parser")
        ptitle_low = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
        body_low = soup.get_text(" ", strip=True)[:1500].lower()
        if "blocked" in ptitle_low or "welcome to reddit" in ptitle_low or any(m in body_low for m in _HTML_BLOCK_MARKERS):
            return None
        things = [el for el in soup.select("div#siteTable div.thing, div.thing.link") if "promoted" not in (el.get("class") or [])]
        if not things:
            return None

        if "/comments/" in post_url or soup.select_one("div.commentarea") is not None:
            el, ts_raw = things[0], things[0].get("data-timestamp")
            post_data = {
                "title": (el.select_one("a.title").get_text(" ", strip=True) if el.select_one("a.title") else "reddit-thread"),
                "author": str(el.get("data-author") or ""), "subreddit": str(el.get("data-subreddit") or _subreddit_from_url(post_url) or ""),
                "selftext": (el.select_one("div.expando div.md").get_text("\n", strip=True) if el.select_one("div.expando div.md") else ""),
                "url": str(el.get("data-url") or ""), "score": _safe_int(el.get("data-score"), 0),
                "num_comments": _safe_int(el.get("data-comments-count"), 0), "created_utc": (float(ts_raw) / 1000.0) if str(ts_raw or "").isdigit() else None,
            }
            comments: list[dict[str, Any]] = []
            for cel in soup.select("div.commentarea div.thing.comment"):
                if len(comments) >= max_comments:
                    break
                cls = cel.get("class") or []
                md_el = None if ("stickied" in cls or "deleted" in cls) else cel.select_one("div.usertext-body div.md")
                c_body = md_el.get_text("\n", strip=True) if md_el else ""
                if c_body and c_body not in ("[deleted]", "[removed]"):
                    a_el, s_el = cel.select_one("p.tagline a.author"), cel.select_one("span.score.unvoted") or cel.select_one("span.score")
                    comments.append({"author": str(cel.get("data-author") or (a_el.get_text(strip=True) if a_el else "")), "body": c_body, "score": _safe_int(s_el.get_text(strip=True) if s_el else 0, 0), "depth": len(cel.find_parents("div", class_="comment"))})
            return self._build_thread_result(post_data, comments, post_url, via="old-reddit-html")

        rows, sub = [], _subreddit_from_url(post_url)
        for el in things[:10]:
            if (t_el := el.select_one("a.title")) and (pt := t_el.get_text(" ", strip=True)):
                sub = sub or str(el.get("data-subreddit") or "")
                ts_raw = el.get("data-timestamp")
                rows.append({"title": pt, "author": str(el.get("data-author") or "unknown"), "score": _safe_int(el.get("data-score"), 0), "permalink": str(el.get("data-permalink") or ""), "url": str(el.get("data-url") or ""), "selftext": "", "created_utc": (float(ts_raw) / 1000.0) if str(ts_raw or "").isdigit() else None})
        return self._build_subreddit_result(rows, sub or "reddit", post_url, via="old-reddit-html")

    def _build_thread_result(self, post_data: dict, top_comments: list[dict], post_url: str, *, via: str | None = None) -> ChannelContent:
        published_at = _format_utc(post_data.get("created_utc"))
        title, author, sub = str(post_data.get("title") or "reddit-thread"), str(post_data.get("author") or ""), str(post_data.get("subreddit") or "")
        body, link_url = str(post_data.get("selftext") or ""), str(post_data.get("url") or "")
        score, num_comments = post_data.get("score", 0), post_data.get("num_comments", 0)
        outbound = [{"url": link_url, "text": title[:120]}] if _is_non_reddit_http(link_url) else []
        body = f"Linked URL: {link_url}\n\n{body}".strip() if outbound else body
        outbound.extend(extract_markdown_links(body))
        blocks = [{"type": "text", "text": f"# {title}\nr/{sub} | u/{author} | Score: {score} | Comments: {num_comments}\n\n{body}".strip(), "order": 0, "source_ref": post_url}]
        blocks.extend({"type": "comment", "text": f"**u/{c.get('author', 'unknown')}** ({c.get('score', 0)} pts): {c['body'][:500]}", "order": i + 1, "metadata": {"score": c.get("score", 0)}} for i, c in enumerate(top_comments) if c.get("body"))
        meta = {"subreddit": sub, "score": score, "num_comments": num_comments, "comment_count": len(top_comments), "outbound_links": outbound[:25], **({"via": via} if via else {})}
        return ChannelContent(source_platform="reddit", source_url=post_url, title=title, author=f"u/{author}" if author else "", published_at=published_at, language="en", content_blocks=blocks, extraction_quality="high", metadata=meta)

    def _build_subreddit_result(self, rows: list[dict[str, Any]], subreddit: str, post_url: str, *, via: str) -> ChannelContent | None:
        if not rows:
            return None
        outbound, seen_urls, lines = [], set(), [f"# r/{subreddit} Recent Posts"]
        for idx, item in enumerate(rows[:10], 1):
            if not isinstance(item, dict) or not (pt := str(item.get("title") or "").strip()):
                continue
            permalink, ext_url = str(item.get("permalink") or ""), str(item.get("url") or "").strip()
            full_link = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink
            line = f"{idx}. **{pt}** (u/{item.get('author') or 'unknown'}, score {item.get('score', 0)})" + (f" — {full_link}" if full_link else "")
            if _is_non_reddit_http(ext_url):
                if ext_url not in seen_urls:
                    seen_urls.add(ext_url)
                    outbound.append({"url": ext_url, "text": pt[:120]})
                line += f"\n   Link: {ext_url}"
            if (st := str(item.get("selftext") or "").strip()) and st not in ("[deleted]", "[removed]"):
                line += f"\n   {st[:280]}"
            lines.append(line)
        if len(lines) <= 1:
            return None
        first_ts = next((r.get("created_utc") for r in rows[:10] if isinstance(r, dict) and r.get("title") and r.get("created_utc")), None)
        return ChannelContent(
            source_platform="reddit", source_url=post_url, title=f"r/{subreddit} Recent Posts", author="", published_at=_format_utc(first_ts),
            language="en", content_blocks=[{"type": "text", "text": "\n\n".join(lines), "order": 0, "source_ref": post_url}],
            extraction_quality="medium", metadata={"subreddit": subreddit, "via": via, "post_count": len(lines) - 1, "outbound_links": outbound[:25]},
        )

    def _parse_json_thread(self, data: object, post_url: str, max_comments: int, *, via: str | None = None) -> ChannelContent | None:
        try:
            post_data, comments_data = data[0]["data"]["children"][0]["data"], data[1]["data"]["children"]  # type: ignore[index]
        except (IndexError, KeyError, TypeError):
            return None
        return self._build_thread_result(post_data, _extract_comments(comments_data, max_comments), post_url, via=via)

    def _parse_json_listing(self, data: object, post_url: str, *, via: str = "reddit-json-listing") -> ChannelContent | None:
        if not isinstance(data, dict) or data.get("kind") != "Listing":
            return None
        children = (data.get("data") or {}).get("children")
        if not isinstance(children, list) or not children:
            return None
        rows = [c["data"] for c in children if isinstance(c, dict) and isinstance(c.get("data"), dict) and c.get("kind") in (None, "t3")]
        return self._build_subreddit_result(rows, _subreddit_from_url(post_url) or str(rows[0].get("subreddit") or "reddit"), post_url, via=via) if rows else None

    def _fetch_arctic_shift(self, clean_base: str, post_url: str, max_comments: int) -> ChannelContent | None:
        return self._fetch_archive_source("arctic-shift", clean_base, post_url, max_comments)

    def _fetch_pullpush(self, clean_base: str, post_url: str, max_comments: int) -> ChannelContent | None:
        return self._fetch_archive_source("pullpush", clean_base, post_url, max_comments)

    def _fetch_archive_source(self, source: str, clean_base: str, post_url: str, max_comments: int) -> ChannelContent | None:
        lim, is_as = max(1, min(max_comments, 50)), source == "arctic-shift"
        if m := re.search(r"/comments/([A-Za-z0-9]+)", clean_base):
            pid = m.group(1)
            post_api = f"https://arctic-shift.photon-reddit.com/api/posts/ids?ids={pid}" if is_as else f"https://api.pullpush.io/reddit/search/submission/?ids={pid}"
            rows = (json.loads(_archive_get(post_api, timeout=15 if is_as else 8)[2]) or {}).get("data")
            if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
                return None
            c_urls = (f"https://arctic-shift.photon-reddit.com/api/comments/tree?link_id={pid}&limit={lim}", f"https://arctic-shift.photon-reddit.com/api/comments/search?link_id=t3_{pid}&limit={lim}") if is_as else (f"https://api.pullpush.io/reddit/search/comment/?link_id={pid}&size={lim}",)
            comments = []
            for cu in c_urls:
                try:
                    if comments := _flatten_arctic_tree((json.loads(_archive_get(cu, timeout=8)[2]) or {}).get("data") or [], max_comments):
                        break
                except Exception:
                    continue
            return self._build_thread_result(rows[0], comments, post_url, via=source)
        if sub := _subreddit_from_url(clean_base):
            list_api = f"https://arctic-shift.photon-reddit.com/api/posts/search?subreddit={sub}&limit=10" if is_as else f"https://api.pullpush.io/reddit/search/submission/?subreddit={sub}&sort=desc&size=10"
            rows = (json.loads(_archive_get(list_api, timeout=8)[2]) or {}).get("data")
            return self._build_subreddit_result(rows, sub, post_url, via=f"{source}-subreddit") if isinstance(rows, list) and rows else None
        return None

    def _parse_atom_feed(self, xml_text: str, post_url: str, max_comments: int) -> ChannelContent | None:
        if not xml_text or "<feed" not in xml_text:
            return None
        root = ET.fromstring(xml_text)
        if not (entries := root.findall("atom:entry", ATOM_NS)):
            return None
        feed_title = (root.findtext("atom:title", default="", namespaces=ATOM_NS) or "").strip()
        blocks, outbound, post_author, published_at = [], [], "", ""
        for idx, entry in enumerate(entries[: max_comments + 1]):
            author = (entry.findtext("atom:author/atom:name", default="", namespaces=ATOM_NS) or "").strip()
            etitle = (entry.findtext("atom:title", default="", namespaces=ATOM_NS) or "").strip()
            eupd = (entry.findtext("atom:updated", default="", namespaces=ATOM_NS) or "").strip()
            soup = BeautifulSoup(entry.findtext("atom:content", default="", namespaces=ATOM_NS) or "", "html.parser")
            for a in soup.find_all("a", href=True):
                if _is_non_reddit_http(href := str(a.get("href") or "").strip()):
                    outbound.append({"url": href, "text": a.get_text(" ", strip=True)[:120]})
            text = soup.get_text("\n", strip=True)
            if idx == 0:
                post_author, published_at = author, eupd
                blocks.append({"type": "text", "text": f"# {etitle or feed_title or 'Reddit Thread'}\nAuthor: {author}\n\n{text}".strip(), "order": 0, "source_ref": post_url})
            else:
                blocks.append({"type": "comment", "text": f"**{author}**: {text[:500]}", "order": idx})
        return ChannelContent(source_platform="reddit", source_url=post_url, title=(feed_title or "Reddit Thread")[:180], author=post_author, published_at=published_at, language="en", content_blocks=blocks, extraction_quality="medium", metadata={"via": "rss", "outbound_links": outbound[:25]})


def _clean_anysearch_reddit_markdown(raw_md: str) -> str:
    text = re.sub(r"\[Skip to main content\]\([^)]+\)\s*[^\n]*", "", raw_md or "")
    text = re.sub(r"\[!\[[^\]]*\]\(https://styles\.redditmedia\.com/[^)]+\)\]\([^)]+\)", "", text)
    text = re.sub(r"!\[[^\]]*\]\(https://(?:styles|emoji)\.redditmedia\.com/[^)]+\)", "", text)
    text = re.sub(r"\[!\[[^\]]*avatar[^\]]*\]\([^)]+\)[^\]]*\]\([^)]+\)", "", text, flags=re.IGNORECASE)
    out, in_ad = [], False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append("")
            continue
        if "• [Ad](" in s:
            in_ad = True
            continue
        if in_ad:
            if s.startswith(("# ", "## ", "### ", "Sort by:", "[![")) or s == "# Comments Section":
                in_ad = False
            else:
                continue
        if s.lower() in _UI_CHROME_LINES or _CHROME_LINK_RE.match(s) or re.match(r"^\[?\s*\\?\s*Go to [^\]]+\]\(https://www\.reddit\.com/r/[^)]+\)$", s):
            continue
        if s.startswith("![Thumbnail image:") and "reddit.com" in (raw_md or "")[:200] and out and out[-1] == "":
            continue
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _flatten_arctic_tree(nodes: Any, max_count: int, depth: int = 0) -> list[dict[str, Any]]:
    if not isinstance(nodes, list):
        return []
    comments: list[dict[str, Any]] = []
    for node in nodes:
        if len(comments) >= max_count:
            break
        if not isinstance(node, dict) or node.get("kind") not in (None, "t1"):
            continue
        data = node.get("data") if (node.get("kind") == "t1" and isinstance(node.get("data"), dict)) else node
        if not isinstance(data, dict) or data.get("stickied") or data.get("body") in (None, "", "[deleted]", "[removed]"):
            continue
        comments.append({"author": data.get("author", ""), "body": str(data["body"]), "score": data.get("score", 0), "depth": depth})
        replies = data.get("replies")
        nested = replies if isinstance(replies, list) else (((replies.get("data") or {}).get("children") if isinstance(replies.get("data"), dict) else replies.get("children")) if isinstance(replies, dict) else None)
        if isinstance(nested, list):
            comments.extend(_flatten_arctic_tree(nested, max_count - len(comments), depth + 1))
    return comments


def _extract_comments(children: list[dict], max_count: int, depth: int = 0) -> list[dict]:
    return _flatten_arctic_tree(children, max_count, depth)


def _format_utc(ts: float | None) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else ""


register_adapter(RedditAdapter())
