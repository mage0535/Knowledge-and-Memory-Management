"""Reddit structured thread & subreddit channel adapter.

Supports optional Reddit OAuth2 app credentials, authenticated cookies
(with old.reddit.com HTML parsing), JSON/Atom fallbacks, and dual public
archive fallbacks (Arctic Shift + PullPush) while respecting NO_PROXY/proxies.
"""

from __future__ import annotations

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

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import API_HEADERS, extract_markdown_links, http_get


ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}
_OAUTH_LOCK = threading.Lock()
_OAUTH_CACHE: dict[str, Any] = {}
_HTML_BLOCK_MARKERS = (
    "you've been blocked",
    "blocked by network security",
    "whoa there, pardner",
    "prove your humanity",
)


def _reddit_user_agent() -> str:
    return (
        (os.environ.get("KMM_REDDIT_USER_AGENT") or "").strip()
        or "linux:kmm-knowledge-collector:v0.3 (by /u/kmm_reader)"
    )


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if isinstance(val, str):
            m = re.search(r"-?\d+", val.replace(",", ""))
            return int(m.group(0)) if m else default
        return int(val)
    except (TypeError, ValueError):
        return default


def _subreddit_from_url(url: str) -> str:
    m = re.search(r"/r/([A-Za-z0-9_]+)(?:/(?:hot|new|top|rising|controversial))?/?$", url.rstrip("/"), re.IGNORECASE)
    return m.group(1) if m else ""


def _resolve_reddit_proxy(*, authenticated: bool) -> str | None:
    explicit = (os.environ.get("KMM_REDDIT_PROXY") or "").strip()
    if explicit:
        return "" if explicit.lower() == "direct" else explicit
    if authenticated:
        video_proxy = (os.environ.get("KMM_VIDEO_PROXY") or "").strip()
        if video_proxy:
            return video_proxy
    return None


def _proxy_dict(proxy: str | None) -> tuple[bool, dict[str, str] | None]:
    if proxy is None:
        return False, None
    cleaned = proxy.strip()
    if not cleaned:
        return True, None
    return False, {"http": cleaned, "https": cleaned}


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
    expires_in = max(60, _safe_int(payload.get("expires_in"), 3600))
    return bearer_val, time.time() + expires_in


def _get_oauth_token(client_id: str, client_sec: str, user_agent: str, proxy: str | None) -> str:
    now = time.time()
    with _OAUTH_LOCK:
        if (
            _OAUTH_CACHE.get("client_id") == client_id
            and _OAUTH_CACHE.get("access_cred")
            and float(_OAUTH_CACHE.get("expires_at") or 0) > now + 30
        ):
            return str(_OAUTH_CACHE["access_cred"])
    bearer_val, expires_at = _post_reddit_oauth_token(client_id, client_sec, user_agent, proxy)
    with _OAUTH_LOCK:
        _OAUTH_CACHE["client_id"] = client_id
        _OAUTH_CACHE["access_cred"] = bearer_val
        _OAUTH_CACHE["expires_at"] = expires_at
    return bearer_val


def _archive_get(target_url: str, *, timeout: int = 8) -> tuple[int, str, str]:
    api_headers = dict(API_HEADERS)
    try:
        return http_get(target_url, timeout=timeout, headers=api_headers, proxy="")
    except Exception as first_exc:
        fallback_proxy = (os.environ.get("KMM_VIDEO_PROXY") or "").strip()
        if fallback_proxy:
            return http_get(target_url, timeout=timeout, headers=api_headers, proxy=fallback_proxy)
        raise first_exc


class RedditAdapter(ChannelAdapter):
    platform = "reddit"

    def can_handle(self, url_or_id: str) -> bool:
        return (
            "reddit.com" in url_or_id
            or url_or_id.startswith("r/")
            or url_or_id.startswith("/r/")
        )

    def fetch(self, url_or_id: str, max_comments: int = 30) -> ChannelContent:
        post_url = url_or_id.strip()
        if not post_url.startswith("http"):
            post_url = f"https://www.reddit.com{post_url}" if post_url.startswith("/") else f"https://www.reddit.com/r/{post_url}"

        parsed = urlparse(post_url)
        clean_base = urlunparse(parsed._replace(query="", fragment="")).rstrip("/")

        errors: list[str] = []
        cookie_file = (os.environ.get("KMM_REDDIT_COOKIE_FILE") or "").strip() or None
        client_id = (os.environ.get("REDDIT_CLIENT_ID") or "").strip()
        client_sec = (os.environ.get("REDDIT_CLIENT_SECRET") or "").strip()
        has_oauth = bool(client_id and client_sec)
        reddit_proxy = _resolve_reddit_proxy(authenticated=bool(cookie_file or has_oauth))

        # 1. Optional Reddit OAuth2 script app (when REDDIT_CLIENT_ID & REDDIT_CLIENT_SECRET exist)
        if has_oauth:
            try:
                parsed_oauth = self._fetch_oauth(
                    clean_base,
                    post_url,
                    max_comments,
                    client_id=client_id,
                    client_sec=client_sec,
                    proxy=reddit_proxy,
                )
                if parsed_oauth is not None:
                    return parsed_oauth
            except Exception as exc:
                errors.append(f"oauth: {exc}")

        # 2. Reddit .json endpoints (supports threads & subreddit Listings)
        json_headers: dict[str, str] = {"Accept": "application/json"}
        if not cookie_file:
            json_headers["User-Agent"] = "Mozilla/5.0 (compatible; KMM-Collector/0.3)"
        for candidate in (f"{clean_base}.json", clean_base.replace("www.reddit.com", "old.reddit.com") + ".json"):
            try:
                req_kw: dict[str, Any] = {
                    "timeout": 18,
                    "impersonate": True,
                    "cookies_file": cookie_file,
                    "headers": json_headers,
                }
                if reddit_proxy is not None:
                    req_kw["proxy"] = reddit_proxy
                _code, _final, text = http_get(candidate, **req_kw)
                data = json.loads(text)
                parsed_json = self._parse_json_thread(data, post_url, max_comments) or self._parse_json_listing(
                    data, post_url
                )
                if parsed_json is not None:
                    return parsed_json
            except Exception as exc:
                errors.append(f"json({candidate}): {exc}")

        # 3. Authenticated old.reddit.com HTML fallback when cookies are configured
        if cookie_file:
            try:
                parsed_html = self._fetch_old_reddit_html(
                    clean_base,
                    post_url,
                    max_comments,
                    cookie_file=cookie_file,
                    proxy=reddit_proxy,
                )
                if parsed_html is not None:
                    return parsed_html
            except Exception as exc:
                errors.append(f"old_html: {exc}")

        # 4. Atom RSS feed fallback (preserved for cached/compatible endpoints & unit mocks)
        for rss_url in (f"{clean_base}.rss", clean_base.replace("www.reddit.com", "old.reddit.com") + ".rss"):
            try:
                req_kw = {
                    "timeout": 18,
                    "impersonate": True,
                    "cookies_file": cookie_file,
                    "headers": {"User-Agent": "Mozilla/5.0 (compatible; KMM-Collector/0.3)", "Accept": "application/atom+xml,application/xml"},
                }
                if reddit_proxy is not None:
                    req_kw["proxy"] = reddit_proxy
                _code, _final, xml_text = http_get(rss_url, **req_kw)
                parsed_rss = self._parse_atom_feed(xml_text, post_url, max_comments)
                if parsed_rss is not None:
                    return parsed_rss
            except Exception as exc:
                errors.append(f"rss({rss_url}): {exc}")

        # 5. Cookie-less live web extraction via AnySearch extract (automatically bypassed if post is removed/empty)
        try:
            parsed_anysearch = self._fetch_anysearch_extract(post_url)
            if parsed_anysearch is not None:
                return parsed_anysearch
        except Exception as exc:
            errors.append(f"anysearch-extract: {exc}")

        # 6. Primary archive fallback: Arctic Shift (direct proxy="" first, comments/tree -> search)
        try:
            parsed_arctic = self._fetch_arctic_shift(clean_base, post_url, max_comments)
            if parsed_arctic is not None:
                return parsed_arctic
        except Exception as exc:
            errors.append(f"arctic-shift: {exc}")

        # 7. Secondary archive fallback: PullPush (strict 8s timeout)
        try:
            parsed_pullpush = self._fetch_pullpush(clean_base, post_url, max_comments)
            if parsed_pullpush is not None:
                return parsed_pullpush
        except Exception as exc:
            errors.append(f"pullpush: {exc}")

        return ChannelContent(
            source_platform="reddit",
            source_url=post_url,
            title="Reddit Thread",
            extraction_quality="failed",
            metadata={"error": "; ".join(errors) or "reddit fetch failed", "blocked": True},
        )

    def _fetch_anysearch_extract(self, post_url: str) -> ChannelContent | None:
        anysearch_cred = (os.environ.get("ANYSEARCH_API_KEY") or "").strip()
        if not anysearch_cred:
            return None
        try:
            from knowledge_augmentation import AnySearchClient
        except ImportError:
            from ...knowledge_augmentation import AnySearchClient  # type: ignore[no-redef]

        endpoint = (os.environ.get("ANYSEARCH_ENDPOINT") or "").strip()
        client = AnySearchClient(api_key=anysearch_cred, endpoint=endpoint) if endpoint else AnySearchClient(api_key=anysearch_cred)
        detail = client.extract_detail(post_url)
        raw_title = str(detail.get("title") or "").strip()
        raw_content = str(detail.get("content") or "").strip()
        if not raw_content:
            return None

        combined_head = f"{raw_title}\n{raw_content[:600]}".lower()
        if (
            "removed by moderator" in combined_head
            or "welcome to reddit" in raw_title.lower()
            or raw_title.strip().lower() == "[deleted]"
            or any(m in combined_head for m in _HTML_BLOCK_MARKERS)
        ):
            return None

        cleaned = _clean_anysearch_reddit_markdown(raw_content)
        if len(cleaned) < 120:
            return None

        sub_m = re.search(r"/r/([A-Za-z0-9_]+)", post_url, re.IGNORECASE)
        subreddit = sub_m.group(1) if sub_m else ""
        is_thread = "/comments/" in post_url
        title = raw_title
        if not is_thread and subreddit and (not title or title.lower() in (subreddit.lower(), "reddit")):
            suffix = post_url.rstrip("/").rsplit("/", 1)[-1] or "feed"
            title = f"r/{subreddit}" if suffix.lower() == subreddit.lower() else f"r/{subreddit} ({suffix})"
        elif not title or title.lower() == subreddit.lower():
            h_match = re.search(r"^#\s+(.+)$", cleaned, re.MULTILINE)
            title = h_match.group(1).strip() if h_match else (f"r/{subreddit}" if subreddit else "Reddit")
        title = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", title)
        title = re.sub(r"\s+", " ", title).strip()

        excluded_hosts = ("reddit.com", "redditmedia.com", "redditstatic.com", "redd.it")
        outbound = [
            link
            for link in extract_markdown_links(cleaned)
            if not any(
                (urlparse(link["url"]).hostname or "").lower() == h
                or (urlparse(link["url"]).hostname or "").lower().endswith(f".{h}")
                for h in excluded_hosts
            )
        ]

        return ChannelContent(
            source_platform="reddit",
            source_url=post_url,
            title=title[:180],
            author="",
            published_at="",
            language="en",
            content_blocks=[
                {
                    "type": "text",
                    "text": f"# {title}\nSource: {post_url}\n\n{cleaned}".strip(),
                    "order": 0,
                    "source_ref": post_url,
                }
            ],
            extraction_quality="high" if is_thread else "medium",
            metadata={
                "subreddit": subreddit,
                "via": "anysearch-extract",
                "outbound_links": outbound[:25],
            },
        )

    def _fetch_oauth(
        self,
        clean_base: str,
        post_url: str,
        max_comments: int,
        *,
        client_id: str,
        client_sec: str,
        proxy: str | None,
    ) -> ChannelContent | None:
        ua = _reddit_user_agent()
        bearer_val = _get_oauth_token(client_id, client_sec, ua, proxy)
        req_path = urlparse(clean_base).path or "/"
        oauth_url = f"https://oauth.reddit.com{req_path}.json?limit={max(25, max_comments)}"
        _code, _final, text = http_get(
            oauth_url,
            timeout=18,
            headers={
                "Authorization": f"Bearer {bearer_val}",
                "User-Agent": ua,
                "Accept": "application/json",
            },
            proxy=proxy,
        )
        data = json.loads(text)
        return self._parse_json_thread(data, post_url, max_comments, via="oauth") or self._parse_json_listing(
            data, post_url, via="oauth-subreddit"
        )

    def _fetch_old_reddit_html(
        self,
        clean_base: str,
        post_url: str,
        max_comments: int,
        *,
        cookie_file: str,
        proxy: str | None,
    ) -> ChannelContent | None:
        old_url = clean_base.replace("www.reddit.com", "old.reddit.com").replace("sh.reddit.com", "old.reddit.com")
        if not old_url.endswith("/"):
            old_url += "/"
        _code, _final, html = http_get(
            old_url,
            timeout=18,
            impersonate="chrome",
            cookies_file=cookie_file,
            headers={"Referer": "https://old.reddit.com/"},
            proxy=proxy,
        )
        return self._parse_old_reddit_html(html, post_url, max_comments)

    def _parse_old_reddit_html(self, html: str, post_url: str, max_comments: int) -> ChannelContent | None:
        if not html:
            return None
        soup = BeautifulSoup(html, "html.parser")
        page_title = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
        body_lower = soup.get_text(" ", strip=True)[:1500].lower()
        if "blocked" in page_title or "welcome to reddit" in page_title or any(m in body_lower for m in _HTML_BLOCK_MARKERS):
            return None

        things = [el for el in soup.select("div#siteTable div.thing, div.thing.link") if "promoted" not in (el.get("class") or [])]
        if not things:
            return None

        is_thread = "/comments/" in post_url or soup.select_one("div.commentarea") is not None
        if is_thread:
            link_el = things[0]
            title_el = link_el.select_one("a.title")
            title = title_el.get_text(" ", strip=True) if title_el else "reddit-thread"
            expando_el = link_el.select_one("div.expando div.md")
            selftext = expando_el.get_text("\n", strip=True) if expando_el else ""
            ts_raw = link_el.get("data-timestamp")
            post_data = {
                "title": title,
                "author": str(link_el.get("data-author") or ""),
                "subreddit": str(link_el.get("data-subreddit") or _subreddit_from_url(post_url) or ""),
                "selftext": selftext,
                "url": str(link_el.get("data-url") or ""),
                "score": _safe_int(link_el.get("data-score"), 0),
                "num_comments": _safe_int(link_el.get("data-comments-count"), 0),
                "created_utc": (float(ts_raw) / 1000.0) if str(ts_raw or "").isdigit() else None,
            }
            comments_list: list[dict[str, Any]] = []
            for cel in soup.select("div.commentarea div.thing.comment"):
                if len(comments_list) >= max_comments:
                    break
                classes = cel.get("class") or []
                if "stickied" in classes or "deleted" in classes:
                    continue
                md_el = cel.select_one("div.usertext-body div.md")
                c_body = md_el.get_text("\n", strip=True) if md_el else ""
                if not c_body or c_body in ("[deleted]", "[removed]"):
                    continue
                author_el = cel.select_one("p.tagline a.author")
                score_el = cel.select_one("span.score.unvoted") or cel.select_one("span.score")
                depth = len(cel.find_parents("div", class_="comment"))
                comments_list.append(
                    {
                        "author": str(cel.get("data-author") or (author_el.get_text(strip=True) if author_el else "")),
                        "body": c_body,
                        "score": _safe_int(score_el.get_text(strip=True) if score_el else 0, 0),
                        "depth": depth,
                    }
                )
            return self._build_thread_result(post_data, comments_list, post_url, via="old-reddit-html")

        rows: list[dict[str, Any]] = []
        sub_name = _subreddit_from_url(post_url)
        for el in things[:10]:
            title_el = el.select_one("a.title")
            ptitle = title_el.get_text(" ", strip=True) if title_el else ""
            if not ptitle:
                continue
            if not sub_name:
                sub_name = str(el.get("data-subreddit") or "")
            ts_raw = el.get("data-timestamp")
            rows.append(
                {
                    "title": ptitle,
                    "author": str(el.get("data-author") or "unknown"),
                    "score": _safe_int(el.get("data-score"), 0),
                    "permalink": str(el.get("data-permalink") or ""),
                    "url": str(el.get("data-url") or ""),
                    "selftext": "",
                    "created_utc": (float(ts_raw) / 1000.0) if str(ts_raw or "").isdigit() else None,
                }
            )
        return self._build_subreddit_result(rows, sub_name or "reddit", post_url, via="old-reddit-html")

    def _build_thread_result(
        self,
        post_data: dict,
        top_comments: list[dict],
        post_url: str,
        *,
        via: str | None = None,
    ) -> ChannelContent:
        title = str(post_data.get("title") or "reddit-thread")
        author = str(post_data.get("author") or "")
        subreddit = str(post_data.get("subreddit") or "")
        body = str(post_data.get("selftext") or "")
        link_url = str(post_data.get("url") or "")
        score = post_data.get("score", 0)
        num_comments = post_data.get("num_comments", 0)
        published_at = _format_utc(post_data.get("created_utc"))

        outbound_links: list[dict[str, str]] = []
        if link_url.startswith(("http://", "https://")) and "reddit.com" not in urlparse(link_url).netloc.lower():
            outbound_links.append({"url": link_url, "text": title[:120]})
            body = f"Linked URL: {link_url}\n\n{body}".strip()
        outbound_links.extend(extract_markdown_links(body))

        blocks = [{
            "type": "text",
            "text": f"# {title}\nr/{subreddit} | u/{author} | Score: {score} | Comments: {num_comments}\n\n{body}".strip(),
            "order": 0,
            "source_ref": post_url,
        }]

        for i, comment in enumerate(top_comments):
            if comment.get("body"):
                blocks.append({
                    "type": "comment",
                    "text": f"**u/{comment.get('author', 'unknown')}** ({comment.get('score', 0)} pts): {comment['body'][:500]}",
                    "order": i + 1,
                    "metadata": {"score": comment.get("score", 0)},
                })

        meta: dict = {
            "subreddit": subreddit,
            "score": score,
            "num_comments": num_comments,
            "comment_count": len(top_comments),
            "outbound_links": outbound_links[:25],
        }
        if via:
            meta["via"] = via

        return ChannelContent(
            source_platform="reddit",
            source_url=post_url,
            title=title,
            author=f"u/{author}" if author else "",
            published_at=published_at,
            language="en",
            content_blocks=blocks,
            extraction_quality="high",
            metadata=meta,
        )

    def _build_subreddit_result(
        self,
        rows: list[dict[str, Any]],
        subreddit: str,
        post_url: str,
        *,
        via: str,
    ) -> ChannelContent | None:
        if not rows:
            return None
        outbound_links: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        summary_lines = [f"# r/{subreddit} Recent Posts"]
        for idx, item in enumerate(rows[:10], 1):
            if not isinstance(item, dict):
                continue
            ptitle = str(item.get("title") or "").strip()
            if not ptitle:
                continue
            pauthor = str(item.get("author") or "unknown")
            pscore = item.get("score", 0)
            permalink = str(item.get("permalink") or "")
            full_link = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink
            ext_url = str(item.get("url") or "").strip()
            selftext = str(item.get("selftext") or "").strip()
            line = f"{idx}. **{ptitle}** (u/{pauthor}, score {pscore})"
            if full_link:
                line += f" — {full_link}"
            if ext_url.startswith(("http://", "https://")) and "reddit.com" not in urlparse(ext_url).netloc.lower():
                if ext_url not in seen_urls:
                    seen_urls.add(ext_url)
                    outbound_links.append({"url": ext_url, "text": ptitle[:120]})
                line += f"\n   Link: {ext_url}"
            if selftext and selftext not in ("[deleted]", "[removed]"):
                line += f"\n   {selftext[:280]}"
            summary_lines.append(line)
        if len(summary_lines) <= 1:
            return None
        first_ts = next(
            (r.get("created_utc") for r in rows[:10] if isinstance(r, dict) and r.get("title") and r.get("created_utc")),
            None,
        )
        return ChannelContent(
            source_platform="reddit",
            source_url=post_url,
            title=f"r/{subreddit} Recent Posts",
            author="",
            published_at=_format_utc(first_ts),
            language="en",
            content_blocks=[{"type": "text", "text": "\n\n".join(summary_lines), "order": 0, "source_ref": post_url}],
            extraction_quality="medium",
            metadata={
                "subreddit": subreddit,
                "via": via,
                "post_count": len(summary_lines) - 1,
                "outbound_links": outbound_links[:25],
            },
        )

    def _parse_json_thread(
        self,
        data: object,
        post_url: str,
        max_comments: int,
        *,
        via: str | None = None,
    ) -> ChannelContent | None:
        try:
            post_data = data[0]["data"]["children"][0]["data"]  # type: ignore[index]
            comments_data = data[1]["data"]["children"]  # type: ignore[index]
        except (IndexError, KeyError, TypeError):
            return None
        top_comments = _extract_comments(comments_data, max_comments)
        return self._build_thread_result(post_data, top_comments, post_url, via=via)

    def _parse_json_listing(
        self,
        data: object,
        post_url: str,
        *,
        via: str = "reddit-json-listing",
    ) -> ChannelContent | None:
        if not isinstance(data, dict) or data.get("kind") != "Listing":
            return None
        children = (data.get("data") or {}).get("children")
        if not isinstance(children, list) or not children:
            return None
        rows = [
            c["data"]
            for c in children
            if isinstance(c, dict) and isinstance(c.get("data"), dict) and c.get("kind") in (None, "t3")
        ]
        if not rows:
            return None
        sub = _subreddit_from_url(post_url) or str(rows[0].get("subreddit") or "reddit")
        return self._build_subreddit_result(rows, sub, post_url, via=via)

    def _fetch_arctic_shift(self, clean_base: str, post_url: str, max_comments: int) -> ChannelContent | None:
        comment_m = re.search(r"/comments/([A-Za-z0-9]+)", clean_base)
        if comment_m:
            post_id = comment_m.group(1)
            _code, _final, raw_post = _archive_get(
                f"https://arctic-shift.photon-reddit.com/api/posts/ids?ids={post_id}",
                timeout=15,
            )
            post_payload = json.loads(raw_post)
            rows = post_payload.get("data") if isinstance(post_payload, dict) else None
            if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
                return None
            post_data = rows[0]

            comments_list: list[dict[str, Any]] = []
            try:
                _tcode, _tfinal, raw_tree = _archive_get(
                    f"https://arctic-shift.photon-reddit.com/api/comments/tree?link_id={post_id}&limit={max(1, min(max_comments, 50))}",
                    timeout=8,
                )
                tpayload = json.loads(raw_tree)
                comments_list = _flatten_arctic_tree(tpayload.get("data") if isinstance(tpayload, dict) else [], max_comments)
            except Exception:
                comments_list = []

            if not comments_list:
                try:
                    _ccode, _cfinal, raw_comments = _archive_get(
                        f"https://arctic-shift.photon-reddit.com/api/comments/search?link_id=t3_{post_id}&limit={max(1, min(max_comments, 50))}",
                        timeout=8,
                    )
                    cpayload = json.loads(raw_comments)
                    crows = cpayload.get("data") if isinstance(cpayload, dict) else None
                    comments_list = _flatten_arctic_tree(crows, max_comments)
                except Exception:
                    comments_list = []
            return self._build_thread_result(post_data, comments_list, post_url, via="arctic-shift")

        subreddit = _subreddit_from_url(clean_base)
        if subreddit:
            _code, _final, raw_list = _archive_get(
                f"https://arctic-shift.photon-reddit.com/api/posts/search?subreddit={subreddit}&limit=10",
                timeout=8,
            )
            list_payload = json.loads(raw_list)
            rows = list_payload.get("data") if isinstance(list_payload, dict) else None
            if not isinstance(rows, list) or not rows:
                return None
            return self._build_subreddit_result(rows, subreddit, post_url, via="arctic-shift-subreddit")
        return None

    def _fetch_pullpush(self, clean_base: str, post_url: str, max_comments: int) -> ChannelContent | None:
        comment_m = re.search(r"/comments/([A-Za-z0-9]+)", clean_base)
        if comment_m:
            post_id = comment_m.group(1)
            _code, _final, raw_post = _archive_get(
                f"https://api.pullpush.io/reddit/search/submission/?ids={post_id}",
                timeout=8,
            )
            post_payload = json.loads(raw_post)
            rows = post_payload.get("data") if isinstance(post_payload, dict) else None
            if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
                return None
            post_data = rows[0]
            comments_list: list[dict[str, Any]] = []
            try:
                _ccode, _cfinal, raw_comments = _archive_get(
                    f"https://api.pullpush.io/reddit/search/comment/?link_id={post_id}&size={max(1, min(max_comments, 50))}",
                    timeout=8,
                )
                cpayload = json.loads(raw_comments)
                comments_list = _flatten_arctic_tree(cpayload.get("data") if isinstance(cpayload, dict) else [], max_comments)
            except Exception:
                comments_list = []
            return self._build_thread_result(post_data, comments_list, post_url, via="pullpush")

        subreddit = _subreddit_from_url(clean_base)
        if subreddit:
            _code, _final, raw_list = _archive_get(
                f"https://api.pullpush.io/reddit/search/submission/?subreddit={subreddit}&sort=desc&size=10",
                timeout=8,
            )
            list_payload = json.loads(raw_list)
            rows = list_payload.get("data") if isinstance(list_payload, dict) else None
            if not isinstance(rows, list) or not rows:
                return None
            return self._build_subreddit_result(rows, subreddit, post_url, via="pullpush-subreddit")
        return None

    def _parse_atom_feed(self, xml_text: str, post_url: str, max_comments: int) -> ChannelContent | None:
        if not xml_text or "<feed" not in xml_text:
            return None
        root = ET.fromstring(xml_text)
        entries = root.findall("atom:entry", ATOM_NS)
        if not entries:
            return None

        feed_title = (root.findtext("atom:title", default="", namespaces=ATOM_NS) or "").strip()
        blocks: list[dict] = []
        outbound_links: list[dict[str, str]] = []
        post_author = ""
        published_at = ""

        for idx, entry in enumerate(entries[: max_comments + 1]):
            entry_author = (entry.findtext("atom:author/atom:name", default="", namespaces=ATOM_NS) or "").strip()
            entry_title = (entry.findtext("atom:title", default="", namespaces=ATOM_NS) or "").strip()
            entry_updated = (entry.findtext("atom:updated", default="", namespaces=ATOM_NS) or "").strip()
            raw_html = entry.findtext("atom:content", default="", namespaces=ATOM_NS) or ""
            soup = BeautifulSoup(raw_html, "html.parser")
            for a in soup.find_all("a", href=True):
                href = str(a.get("href") or "").strip()
                if href.startswith(("http://", "https://")) and "reddit.com" not in urlparse(href).netloc.lower():
                    outbound_links.append({"url": href, "text": a.get_text(" ", strip=True)[:120]})
            text = soup.get_text("\n", strip=True)
            if idx == 0:
                post_author = entry_author
                published_at = entry_updated
                header = f"# {entry_title or feed_title or 'Reddit Thread'}\nAuthor: {entry_author}\n\n{text}".strip()
                blocks.append({"type": "text", "text": header, "order": 0, "source_ref": post_url})
            else:
                blocks.append({"type": "comment", "text": f"**{entry_author}**: {text[:500]}", "order": idx})

        return ChannelContent(
            source_platform="reddit",
            source_url=post_url,
            title=(feed_title or "Reddit Thread")[:180],
            author=post_author,
            published_at=published_at,
            language="en",
            content_blocks=blocks,
            extraction_quality="medium",
            metadata={"via": "rss", "outbound_links": outbound_links[:25]},
        )


_REDDIT_UI_CHROME_LINES = {
    "open sort options",
    "best",
    "hot",
    "new",
    "top",
    "rising",
    "today",
    "now",
    "this week",
    "this month",
    "this year",
    "all time",
    "change post view",
    "card",
    "compact",
    "open comment sort options",
    "controversial",
    "old",
    "q&a",
    "sort by:",
    "learn more",
}
_REDDIT_CHROME_LINK_RE = re.compile(r"^\[(?:Feed|About|Best|Hot|New|Top|Rising|Now|Today|This Week|This Month|This Year|All Time|Card|Compact|Controversial|Old|Q&A)\]\(https://www\.reddit\.com/r/[^)]+\)$")


def _clean_anysearch_reddit_markdown(raw_md: str) -> str:
    text = re.sub(r"\[Skip to main content\]\([^)]+\)\s*[^\n]*", "", raw_md or "")
    text = re.sub(r"\[!\[[^\]]*\]\(https://styles\.redditmedia\.com/[^)]+\)\]\([^)]+\)", "", text)
    text = re.sub(r"!\[[^\]]*\]\(https://(?:styles|emoji)\.redditmedia\.com/[^)]+\)", "", text)
    text = re.sub(r"\[!\[[^\]]*avatar[^\]]*\]\([^)]+\)[^\]]*\]\([^)]+\)", "", text, flags=re.IGNORECASE)

    out_lines: list[str] = []
    in_ad = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out_lines.append("")
            continue
        if "• [Ad](" in stripped:
            in_ad = True
            continue
        if in_ad:
            if stripped.startswith(("# ", "## ", "### ", "Sort by:", "[![")) or stripped == "# Comments Section":
                in_ad = False
            else:
                continue
        if stripped.lower() in _REDDIT_UI_CHROME_LINES:
            continue
        if _REDDIT_CHROME_LINK_RE.match(stripped):
            continue
        if re.match(r"^\[?\s*\\?\s*Go to [^\]]+\]\(https://www\.reddit\.com/r/[^)]+\)$", stripped):
            continue
        if stripped.startswith("![Thumbnail image:") and "reddit.com" in raw_md[:200] and len(out_lines) > 0 and out_lines[-1] == "":
            continue
        out_lines.append(line)

    cleaned = "\n".join(out_lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _flatten_arctic_tree(nodes: Any, max_count: int, depth: int = 0) -> list[dict[str, Any]]:
    if not isinstance(nodes, list):
        return []
    comments: list[dict[str, Any]] = []
    for node in nodes:
        if len(comments) >= max_count:
            break
        if not isinstance(node, dict):
            continue
        kind = node.get("kind")
        if kind is not None and kind != "t1":
            continue
        data = node.get("data") if (kind == "t1" and isinstance(node.get("data"), dict)) else node
        if not isinstance(data, dict):
            continue
        body = data.get("body")
        if data.get("stickied") or body in (None, "", "[deleted]", "[removed]"):
            continue
        comments.append({
            "author": data.get("author", ""),
            "body": str(body),
            "score": data.get("score", 0),
            "depth": depth,
        })
        replies = data.get("replies")
        if isinstance(replies, list):
            comments.extend(_flatten_arctic_tree(replies, max_count - len(comments), depth + 1))
        elif isinstance(replies, dict):
            nested = ((replies.get("data") or {}).get("children")) if isinstance(replies.get("data"), dict) else replies.get("children")
            if isinstance(nested, list):
                comments.extend(_flatten_arctic_tree(nested, max_count - len(comments), depth + 1))
    return comments


def _extract_comments(children: list[dict], max_count: int, depth: int = 0) -> list[dict]:
    return _flatten_arctic_tree(children, max_count, depth)


def _format_utc(ts: float | None) -> str:
    if not ts:
        return ""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


register_adapter(RedditAdapter())
