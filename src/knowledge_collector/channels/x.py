"""X (Twitter) & X Long Article channel adapter."""

from __future__ import annotations

import inspect
import re
from typing import Any
from urllib.parse import urlparse

import requests

from . import ChannelAdapter, ChannelContent, fail_content, register_adapter
from ._http import _has_env_proxy, extract_markdown_links, http_get_json

_RETRYABLE_NET_ERRORS = (
    requests.exceptions.Timeout,
    requests.exceptions.ProxyError,
    requests.exceptions.ConnectionError,
    TimeoutError,
    ConnectionError,
)


def _call_get_json(url: str, *, timeout: int, proxy: str | None = None) -> Any:
    if proxy is None:
        return http_get_json(url, timeout=timeout)
    try:
        params = inspect.signature(http_get_json).parameters
        accepts_proxy = "proxy" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        accepts_proxy = False
    return http_get_json(url, timeout=timeout, proxy=proxy) if accepts_proxy else http_get_json(url, timeout=timeout)


def _fetch_x_json(url: str, *, primary_timeout: int = 12, retry_timeout: int = 10) -> Any:
    """Fetch X API JSON with one proxy-socket retry and a direct fallback when env proxy stalls."""
    try:
        return _call_get_json(url, timeout=primary_timeout)
    except _RETRYABLE_NET_ERRORS:
        try:
            return _call_get_json(url, timeout=retry_timeout)
        except _RETRYABLE_NET_ERRORS:
            if _has_env_proxy(url):
                return _call_get_json(url, timeout=retry_timeout, proxy="")
            raise

STATUS_URL_RE = re.compile(r"(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter|fxtwitter|vxtwitter)\.com/(?:([A-Za-z0-9_]{1,30})/)?status/(\d+)", re.IGNORECASE)
X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com", "fxtwitter.com", "www.fxtwitter.com", "vxtwitter.com", "www.vxtwitter.com"}


class XAdapter(ChannelAdapter):
    platform = "x"

    def can_handle(self, url_or_id: str) -> bool:
        raw = (url_or_id or "").strip()
        host = urlparse(raw if "://" in raw else f"https://{raw}").netloc.lower() if raw else ""
        return host in X_HOSTS and bool(STATUS_URL_RE.search(raw))

    def fetch(self, url_or_id: str) -> ChannelContent:
        if not (m := STATUS_URL_RE.search(url_or_id or "")):
            return fail_content("x", url_or_id, "invalid X status URL", title="X Post")
        screen_name, tweet_id = m.group(1) or "i", m.group(2)
        errors: list[str] = []
        for fn in (self._fetch_fxtwitter, self._fetch_vxtwitter):
            if (payload := fn(screen_name, tweet_id, errors)) is not None:
                return payload
        return fail_content("x", url_or_id, "; ".join(errors) or "failed to fetch X status", title=f"X Status {tweet_id}")

    def _fetch_fxtwitter(self, screen_name: str, tweet_id: str, errors: list[str]) -> ChannelContent | None:
        try:
            data = _fetch_x_json(f"https://api.fxtwitter.com/{screen_name}/status/{tweet_id}")
        except Exception as exc:
            errors.append(f"fxtwitter: {exc}")
            return None
        tweet = data.get("tweet") if isinstance(data, dict) else None
        if not isinstance(tweet, dict):
            errors.append("fxtwitter: missing tweet object")
            return None

        author_obj = tweet.get("author") or {}
        name, handle = str(author_obj.get("name") or "").strip(), str(author_obj.get("screen_name") or screen_name).strip()
        author = f"{name} (@{handle})" if name else f"@{handle}"
        canonical, created_at = str(tweet.get("url") or f"https://x.com/{handle}/status/{tweet_id}"), str(tweet.get("created_at") or "")
        base_meta = {"tweet_id": tweet_id, "likes": tweet.get("likes", 0), "retweets": tweet.get("retweets", 0), "views": tweet.get("views", 0)}
        links, images = [], []

        if isinstance(art := tweet.get("article"), dict) and isinstance(art.get("content"), dict):
            title = str(art.get("title") or "").strip() or f"X Article by @{handle}"
            media_map = _build_article_media_map(art.get("media_entities") or [])
            art_images: list[dict[str, Any]] = []
            if (cover := ((art.get("cover_media") or {}).get("media_info") or {}).get("original_img_url")):
                cmi = (art.get("cover_media") or {}).get("media_info") or {}
                art_images.append({"url": str(cover), "caption": f"{title} 封面", "width": int(cmi.get("original_img_width") or 0), "height": int(cmi.get("original_img_height") or 0)})
            art_md, art_links = _render_draftjs_article(art["content"], media_map=media_map, collected_images=art_images)
            links.extend(art_links)
            images.extend(dict.fromkeys(item["url"] for item in art_images if item.get("url")))
            intro = str(tweet.get("text") or "").strip()
            intro_line = f"{intro}\n\n" if intro and intro not in art_md else ""
            full_text = f"# {title}\n\nAuthor: {author} | Published: {created_at}\nSource: {canonical}\n\n{intro_line}{art_md}".strip()
            return ChannelContent(
                source_platform="x", source_url=canonical, title=title, author=author, published_at=created_at,
                language=str(tweet.get("lang") or "unknown"),
                content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": canonical}],
                image_assets=images, extraction_quality="high" if art_md else "medium",
                metadata={**base_meta, "is_article": True, "image_entries": art_images, "outbound_links": _dedup_links(links + extract_markdown_links(full_text))},
            )

        raw_text = str(tweet.get("text") or "").strip()
        first = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), "")
        title = (first[:90] + ("..." if len(first) > 90 else "")) if first else f"X Post by @{handle}"
        parts = [f"# {title}\n\nAuthor: {author} | Published: {created_at}\nSource: {canonical}"] + ([raw_text] if raw_text else [])
        if isinstance(q := tweet.get("quote"), dict) and q.get("text"):
            qa = ((q.get("author") or {}).get("screen_name")) or "unknown"
            parts.append(f"\n> Quoted @{qa}: {q['text']}")
            if q.get("url"):
                links.append({"url": str(q["url"]), "text": f"Quoted @{qa}"})
        media = tweet.get("media") or {}
        tweet_image_entries: list[dict[str, Any]] = []
        for idx, p in enumerate(media.get("photos") or (), 1):
            if isinstance(p, dict) and p.get("url"):
                purl = str(p["url"])
                images.append(purl)
                tweet_image_entries.append({"url": purl, "caption": f"配图{idx}", "width": int(p.get("width") or 0), "height": int(p.get("height") or 0)})
                parts.append(f"![配图{idx}]({purl})")
        links.extend({"url": str(v["url"]), "text": "Embedded video"} for v in (media.get("videos") or ()) if isinstance(v, dict) and v.get("url"))
        body_text = "\n\n".join(parts).strip()
        return ChannelContent(
            source_platform="x", source_url=canonical, title=title, author=author, published_at=created_at,
            language=str(tweet.get("lang") or "unknown"),
            content_blocks=[{"type": "text", "text": body_text, "order": 0, "source_ref": canonical}],
            image_assets=images, extraction_quality="high" if raw_text else "low",
            metadata={**base_meta, "is_article": False, "image_entries": tweet_image_entries, "outbound_links": _dedup_links(links + extract_markdown_links(body_text))},
        )

    def _fetch_vxtwitter(self, screen_name: str, tweet_id: str, errors: list[str]) -> ChannelContent | None:
        try:
            data = _fetch_x_json(f"https://api.vxtwitter.com/{screen_name}/status/{tweet_id}")
        except Exception as exc:
            errors.append(f"vxtwitter: {exc}")
            return None
        if not isinstance(data, dict) or not (data.get("text") or data.get("article")):
            errors.append("vxtwitter: empty payload")
            return None
        handle, name = str(data.get("user_screen_name") or screen_name).strip(), str(data.get("user_name") or "").strip()
        author = f"{name} (@{handle})" if name else f"@{handle}"
        text = str(data.get("text") or "").strip()
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        title = str((data.get("article") or {}).get("title") or first[:90] or f"X Post by @{handle}")
        canonical = str(data.get("tweetURL") or f"https://x.com/{handle}/status/{tweet_id}")
        full_text = f"# {title}\n\nAuthor: {author}\nSource: {canonical}\n\n{text}".strip()
        return ChannelContent(
            source_platform="x", source_url=canonical, title=title, author=author, published_at=str(data.get("date") or ""),
            content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": canonical}],
            extraction_quality="high" if text else "low",
            metadata={"tweet_id": tweet_id, "outbound_links": _dedup_links(extract_markdown_links(full_text))},
        )


def _normalize_entity_map(raw_map: Any) -> dict[str, dict[str, Any]]:
    if isinstance(raw_map, dict):
        return {str(k): v for k, v in raw_map.items() if isinstance(v, dict)}
    if isinstance(raw_map, list):
        return {str(i["key"]): i["value"] for i in raw_map if isinstance(i, dict) and i.get("key") is not None and isinstance(i.get("value"), dict)}
    return {}


def _apply_inline_links(text: str, entity_ranges: list[Any], entity_map: dict[str, dict[str, Any]]) -> str:
    if not text or not entity_ranges or not entity_map:
        return text
    spans = []
    for er in entity_ranges:
        if not isinstance(er, dict):
            continue
        ent = entity_map.get(str(er.get("key"))) or {}
        url = str(((ent.get("data") or {}).get("url")) or "").strip()
        off, ln = int(er.get("offset") or 0), int(er.get("length") or 0)
        if str(ent.get("type") or "").upper() == "LINK" and url.startswith(("http://", "https://")) and 0 <= off < len(text) and ln > 0 and off + ln <= len(text):
            spans.append((off, off + ln, url))
    res, prev = text, len(text) + 1
    for start, end, url in sorted(spans, key=lambda s: s[0], reverse=True):
        if end <= prev and (anchor := res[start:end]).strip() and url not in anchor:
            res, prev = f"{res[:start]}[{anchor}]({url}){res[end:]}", start
    return res


def _build_article_media_map(media_entities: list[Any]) -> dict[str, dict[str, Any]]:
    mmap: dict[str, dict[str, Any]] = {}
    for item in media_entities or ():
        if not isinstance(item, dict) or not (mid := str(item.get("media_id") or "").strip()):
            continue
        mi = item.get("media_info") or {}
        url = str(mi.get("original_img_url") or ((mi.get("preview_image") or {}).get("original_img_url")) or "").strip()
        if url.startswith(("http://", "https://")):
            mmap[mid] = {
                "url": url,
                "width": int(mi.get("original_img_width") or 0),
                "height": int(mi.get("original_img_height") or 0),
                "typename": str(mi.get("__typename") or ""),
            }
    return mmap


def _render_draftjs_article(
    content: dict[str, Any],
    media_map: dict[str, dict[str, Any]] | None = None,
    collected_images: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    emap = _normalize_entity_map(content.get("entityMap"))
    mmap = media_map or {}
    links = [{"url": u, "text": ""} for ent in emap.values() if (u := str(((ent.get("data") or {}).get("url")) or "").strip()).startswith(("http://", "https://"))]
    out, oidx, img_num = [], 0, 0
    seen_img_urls = {str(x.get("url")) for x in (collected_images or ()) if isinstance(x, dict) and x.get("url")}
    for b in content.get("blocks") or []:
        if not isinstance(b, dict):
            continue
        bt, raw = str(b.get("type") or "unstyled"), str(b.get("text") or "")
        txt = _apply_inline_links(raw, b.get("entityRanges") or [], emap).strip()
        if bt == "atomic":
            oidx = 0
            for er in b.get("entityRanges") or ():
                if not isinstance(er, dict):
                    continue
                ent = emap.get(str(er.get("key"))) or {}
                etype = str(ent.get("type") or "").upper()
                d = ent.get("data") or {}
                if etype == "DIVIDER":
                    out.append("---")
                    continue
                if d.get("markdown"):
                    out.append(str(d["markdown"]).strip())
                cap = re.sub(r"[\[\]\r\n]+", " ", str(d.get("caption") or "")).strip()[:80]
                if etype == "MEDIA" and isinstance(items := d.get("mediaItems"), list):
                    for mi in items:
                        if not isinstance(mi, dict):
                            continue
                        mid = str(mi.get("mediaId") or mi.get("media_id") or "").strip()
                        if (m_info := mmap.get(mid)) is not None:
                            img_num += 1
                            label = cap or f"图{img_num}"
                            out.append(f"![{label}]({m_info['url']})")
                            if collected_images is not None and m_info["url"] not in seen_img_urls:
                                seen_img_urls.add(m_info["url"])
                                collected_images.append({"url": m_info["url"], "caption": cap, "width": m_info["width"], "height": m_info["height"]})
                elif cap and not d.get("markdown"):
                    out.append(f"_{cap}_")
            continue
        if not txt:
            oidx = 0
            continue
        if bt == "ordered-list-item":
            oidx += 1
            out.append(f"{oidx}. {txt}")
            continue
        oidx = 0
        fmt = {"header-one": f"# {txt}", "header-two": f"## {txt}", "header-three": f"### {txt}", "unordered-list-item": f"- {txt}", "code-block": f"```\n{raw.rstrip()}\n```"}
        out.append("\n".join(f"> {ln}" for ln in txt.splitlines()) if bt == "blockquote" else fmt.get(bt, txt))
    return "\n\n".join(out).strip(), links


def _dedup_links(links: list[dict[str, str]], limit: int = 35) -> list[dict[str, str]]:
    seen, out = set(), []
    for item in links:
        if (u := str(item.get("url") or "").strip().rstrip(".,;:")) and u not in seen:
            seen.add(u)
            out.append({"url": u, "text": str(item.get("text") or "")[:120]})
            if len(out) >= limit:
                break
    return out


register_adapter(XAdapter())
