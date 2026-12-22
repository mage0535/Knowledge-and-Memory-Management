"""Reddit structured thread channel adapter.

Uses requests/curl_cffi (supporting SOCKS5 proxies) across Reddit JSON and Atom
RSS endpoints while capturing outbound links and failing cleanly on blocks.
"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import urlparse, urlunparse
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import API_HEADERS, extract_markdown_links, http_get


ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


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
        for candidate in (f"{clean_base}.json", clean_base.replace("www.reddit.com", "old.reddit.com") + ".json"):
            try:
                _code, _final, text = http_get(
                    candidate,
                    timeout=18,
                    impersonate=True,
                    cookies_file=cookie_file,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; KMM-Collector/0.3)", "Accept": "application/json"},
                )
                data = json.loads(text)
                parsed_json = self._parse_json_thread(data, post_url, max_comments)
                if parsed_json is not None:
                    return parsed_json
            except Exception as exc:
                errors.append(f"json({candidate}): {exc}")

        # Fallback: Atom RSS feed (often succeeds even when .json returns 403)
        for rss_url in (f"{clean_base}.rss", clean_base.replace("www.reddit.com", "old.reddit.com") + ".rss"):
            try:
                _code, _final, xml_text = http_get(
                    rss_url,
                    timeout=18,
                    impersonate=True,
                    cookies_file=cookie_file,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; KMM-Collector/0.3)", "Accept": "application/atom+xml,application/xml"},
                )
                parsed_rss = self._parse_atom_feed(xml_text, post_url, max_comments)
                if parsed_rss is not None:
                    return parsed_rss
            except Exception as exc:
                errors.append(f"rss({rss_url}): {exc}")

        # Fallback: Arctic Shift public archive API (works when reddit.com returns 403)
        try:
            parsed_arctic = self._fetch_arctic_shift(clean_base, post_url, max_comments)
            if parsed_arctic is not None:
                return parsed_arctic
        except Exception as exc:
            errors.append(f"arctic-shift: {exc}")

        return ChannelContent(
            source_platform="reddit",
            source_url=post_url,
            title="Reddit Thread",
            extraction_quality="failed",
            metadata={"error": "; ".join(errors) or "reddit fetch failed", "blocked": True},
        )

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

    def _parse_json_thread(self, data: object, post_url: str, max_comments: int) -> ChannelContent | None:
        try:
            post_data = data[0]["data"]["children"][0]["data"]  # type: ignore[index]
            comments_data = data[1]["data"]["children"]  # type: ignore[index]
        except (IndexError, KeyError, TypeError):
            return None
        top_comments = _extract_comments(comments_data, max_comments)
        return self._build_thread_result(post_data, top_comments, post_url)

    def _fetch_arctic_shift(self, clean_base: str, post_url: str, max_comments: int) -> ChannelContent | None:
        api_headers = dict(API_HEADERS)

        def _arctic_get(target_url: str) -> tuple[int, str, str]:
            try:
                return http_get(target_url, timeout=15, headers=api_headers, proxy="")
            except Exception as first_exc:
                fallback_proxy = (os.environ.get("KMM_VIDEO_PROXY") or "").strip()
                if fallback_proxy:
                    return http_get(target_url, timeout=15, headers=api_headers, proxy=fallback_proxy)
                raise first_exc

        comment_m = re.search(r"/comments/([A-Za-z0-9]+)", clean_base)
        if comment_m:
            post_id = comment_m.group(1)
            _code, _final, raw_post = _arctic_get(
                f"https://arctic-shift.photon-reddit.com/api/posts/ids?ids={post_id}",
            )
            post_payload = json.loads(raw_post)
            rows = post_payload.get("data") if isinstance(post_payload, dict) else None
            if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
                return None
            post_data = rows[0]

            comments_list: list[dict] = []
            try:
                _ccode, _cfinal, raw_comments = _arctic_get(
                    f"https://arctic-shift.photon-reddit.com/api/comments/search?link_id=t3_{post_id}&limit={max(1, min(max_comments, 50))}",
                )
                cpayload = json.loads(raw_comments)
                crows = cpayload.get("data") if isinstance(cpayload, dict) else None
                if isinstance(crows, list):
                    for item in crows:
                        if len(comments_list) >= max_comments:
                            break
                        if not isinstance(item, dict):
                            continue
                        if item.get("stickied") or item.get("body") in (None, "[deleted]", "[removed]"):
                            continue
                        comments_list.append({
                            "author": item.get("author", ""),
                            "body": item.get("body", ""),
                            "score": item.get("score", 0),
                            "depth": 0,
                        })
            except Exception:
                pass
            return self._build_thread_result(post_data, comments_list, post_url, via="arctic-shift")

        sub_m = re.search(r"/r/([A-Za-z0-9_]+)(?:/(?:hot|new|top|rising|controversial))?/?$", clean_base, re.IGNORECASE)
        if sub_m:
            subreddit = sub_m.group(1)
            _code, _final, raw_list = _arctic_get(
                f"https://arctic-shift.photon-reddit.com/api/posts/search?subreddit={subreddit}&limit=10",
            )
            list_payload = json.loads(raw_list)
            rows = list_payload.get("data") if isinstance(list_payload, dict) else None
            if not isinstance(rows, list) or not rows:
                return None
            blocks: list[dict] = []
            outbound_links: list[dict[str, str]] = []
            seen_urls: set[str] = set()
            summary_lines = [f"# r/{subreddit} Recent Posts"]
            for idx, item in enumerate(rows[:10], 1):
                if not isinstance(item, dict):
                    continue
                ptitle = str(item.get("title") or "").strip()
                pauthor = str(item.get("author") or "unknown")
                pscore = item.get("score", 0)
                permalink = str(item.get("permalink") or "")
                full_link = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else ""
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
            blocks.append({
                "type": "text",
                "text": "\n\n".join(summary_lines),
                "order": 0,
                "source_ref": post_url,
            })
            return ChannelContent(
                source_platform="reddit",
                source_url=post_url,
                title=f"r/{subreddit} Recent Posts",
                author="",
                published_at=_format_utc(rows[0].get("created_utc")) if isinstance(rows[0], dict) else "",
                language="en",
                content_blocks=blocks,
                extraction_quality="medium",
                metadata={
                    "subreddit": subreddit,
                    "via": "arctic-shift-subreddit",
                    "post_count": len(rows[:10]),
                    "outbound_links": outbound_links[:25],
                },
            )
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


def _extract_comments(children: list[dict], max_count: int, depth: int = 0) -> list[dict]:
    comments = []
    for child in children:
        if len(comments) >= max_count:
            break
        if child.get("kind") != "t1":
            continue
        data = child.get("data", {})
        if data.get("stickied") or data.get("body") in (None, "[deleted]", "[removed]"):
            continue
        comments.append({
            "author": data.get("author", ""),
            "body": data.get("body", ""),
            "score": data.get("score", 0),
            "depth": depth,
        })
        if "replies" in data and isinstance(data["replies"], dict):
            nested = data["replies"]["data"]["children"]
            comments.extend(_extract_comments(nested, max_count - len(comments), depth + 1))
    return comments


def _format_utc(ts: float | None) -> str:
    if not ts:
        return ""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


register_adapter(RedditAdapter())
