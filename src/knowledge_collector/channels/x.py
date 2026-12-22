"""X (Twitter) & X Long Article channel adapter.

Uses public FxTwitter / VxTwitter JSON APIs to extract regular tweets, quoted
tweets, media assets, and full Draft.js X Long Articles without requiring a
headless browser or risking shell-page captures.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import extract_markdown_links, http_get_json


STATUS_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter|fxtwitter|vxtwitter)\.com/(?:([A-Za-z0-9_]{1,30})/)?status/(\d+)",
    re.IGNORECASE,
)

X_HOSTS = {
    "x.com",
    "www.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "fxtwitter.com",
    "www.fxtwitter.com",
    "vxtwitter.com",
    "www.vxtwitter.com",
}


class XAdapter(ChannelAdapter):
    platform = "x"

    def can_handle(self, url_or_id: str) -> bool:
        raw = (url_or_id or "").strip()
        if not raw:
            return False
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        host = parsed.netloc.lower()
        return host in X_HOSTS and bool(STATUS_URL_RE.search(raw))

    def fetch(self, url_or_id: str) -> ChannelContent:
        match = STATUS_URL_RE.search(url_or_id or "")
        if not match:
            return ChannelContent(
                source_platform="x",
                source_url=url_or_id,
                title="X Post",
                extraction_quality="failed",
                metadata={"error": "invalid X status URL"},
            )
        screen_name = match.group(1) or "i"
        tweet_id = match.group(2)

        errors: list[str] = []
        payload = self._fetch_fxtwitter(screen_name, tweet_id, errors)
        if payload is not None:
            return payload

        payload = self._fetch_vxtwitter(screen_name, tweet_id, errors)
        if payload is not None:
            return payload

        return ChannelContent(
            source_platform="x",
            source_url=url_or_id,
            title=f"X Status {tweet_id}",
            extraction_quality="failed",
            metadata={"error": "; ".join(errors) or "failed to fetch X status"},
        )

    def _fetch_fxtwitter(self, screen_name: str, tweet_id: str, errors: list[str]) -> ChannelContent | None:
        api_url = f"https://api.fxtwitter.com/{screen_name}/status/{tweet_id}"
        try:
            data = http_get_json(api_url, timeout=20)
        except Exception as exc:
            errors.append(f"fxtwitter: {exc}")
            return None

        tweet = data.get("tweet") if isinstance(data, dict) else None
        if not isinstance(tweet, dict):
            errors.append("fxtwitter: missing tweet object")
            return None

        author_obj = tweet.get("author") or {}
        author_name = str(author_obj.get("name") or "").strip()
        handle = str(author_obj.get("screen_name") or screen_name).strip()
        author_display = f"{author_name} (@{handle})" if author_name else f"@{handle}"
        canonical_url = str(tweet.get("url") or f"https://x.com/{handle}/status/{tweet_id}")
        created_at = str(tweet.get("created_at") or "")

        outbound_links: list[dict[str, str]] = []
        images: list[str] = []

        article = tweet.get("article")
        if isinstance(article, dict) and isinstance(article.get("content"), dict):
            title = str(article.get("title") or "").strip() or f"X Article by @{handle}"
            cover_url = ((article.get("cover_media") or {}).get("media_info") or {}).get("original_img_url")
            if cover_url:
                images.append(str(cover_url))
            article_md, article_links = _render_draftjs_article(article["content"])
            outbound_links.extend(article_links)

            tweet_intro = str(tweet.get("text") or "").strip()
            intro_line = f"{tweet_intro}\n\n" if tweet_intro and tweet_intro not in article_md else ""
            header = f"# {title}\n\nAuthor: {author_display} | Published: {created_at}\nSource: {canonical_url}\n\n"
            full_text = f"{header}{intro_line}{article_md}".strip()
            outbound_links.extend(extract_markdown_links(full_text))

            blocks = [{"type": "text", "text": full_text, "order": 0, "source_ref": canonical_url}]
            return ChannelContent(
                source_platform="x",
                source_url=canonical_url,
                title=title,
                author=author_display,
                published_at=created_at,
                language=str(tweet.get("lang") or "unknown"),
                content_blocks=blocks,
                image_assets=images,
                extraction_quality="high" if article_md else "medium",
                metadata={
                    "tweet_id": tweet_id,
                    "is_article": True,
                    "likes": tweet.get("likes", 0),
                    "retweets": tweet.get("retweets", 0),
                    "views": tweet.get("views", 0),
                    "outbound_links": _dedup_links(outbound_links),
                },
            )

        # Standard post / thread / quoted post
        raw_text = str(tweet.get("text") or "").strip()
        first_line = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), "")
        title = first_line[:90] if first_line else f"X Post by @{handle}"
        if len(first_line) > 90:
            title = f"{title}..."

        body_parts = [f"# {title}\n\nAuthor: {author_display} | Published: {created_at}\nSource: {canonical_url}"]
        if raw_text:
            body_parts.append(raw_text)

        quote = tweet.get("quote")
        if isinstance(quote, dict) and quote.get("text"):
            q_author = ((quote.get("author") or {}).get("screen_name")) or "unknown"
            q_url = quote.get("url") or ""
            body_parts.append(f"\n> Quoted @{q_author}: {quote['text']}")
            if q_url:
                outbound_links.append({"url": str(q_url), "text": f"Quoted @{q_author}"})

        media = tweet.get("media") or {}
        for photo in media.get("photos") or ():
            if isinstance(photo, dict) and photo.get("url"):
                images.append(str(photo["url"]))
        for video in media.get("videos") or ():
            if isinstance(video, dict) and video.get("url"):
                outbound_links.append({"url": str(video["url"]), "text": "Embedded video"})

        body_text = "\n\n".join(body_parts).strip()
        outbound_links.extend(extract_markdown_links(body_text))
        blocks = [{"type": "text", "text": body_text, "order": 0, "source_ref": canonical_url}]
        return ChannelContent(
            source_platform="x",
            source_url=canonical_url,
            title=title,
            author=author_display,
            published_at=created_at,
            language=str(tweet.get("lang") or "unknown"),
            content_blocks=blocks,
            image_assets=images,
            extraction_quality="high" if raw_text else "low",
            metadata={
                "tweet_id": tweet_id,
                "is_article": False,
                "likes": tweet.get("likes", 0),
                "retweets": tweet.get("retweets", 0),
                "views": tweet.get("views", 0),
                "outbound_links": _dedup_links(outbound_links),
            },
        )

    def _fetch_vxtwitter(self, screen_name: str, tweet_id: str, errors: list[str]) -> ChannelContent | None:
        api_url = f"https://api.vxtwitter.com/{screen_name}/status/{tweet_id}"
        try:
            data = http_get_json(api_url, timeout=20)
        except Exception as exc:
            errors.append(f"vxtwitter: {exc}")
            return None
        if not isinstance(data, dict) or not (data.get("text") or data.get("article")):
            errors.append("vxtwitter: empty payload")
            return None

        author_name = str(data.get("user_name") or "").strip()
        handle = str(data.get("user_screen_name") or screen_name).strip()
        author_display = f"{author_name} (@{handle})" if author_name else f"@{handle}"
        text = str(data.get("text") or "").strip()
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        title = (data.get("article") or {}).get("title") or first_line[:90] or f"X Post by @{handle}"
        canonical = str(data.get("tweetURL") or f"https://x.com/{handle}/status/{tweet_id}")
        full_text = f"# {title}\n\nAuthor: {author_display}\nSource: {canonical}\n\n{text}".strip()
        links = extract_markdown_links(full_text)
        return ChannelContent(
            source_platform="x",
            source_url=canonical,
            title=str(title),
            author=author_display,
            published_at=str(data.get("date") or ""),
            content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": canonical}],
            extraction_quality="high" if text else "low",
            metadata={"tweet_id": tweet_id, "outbound_links": _dedup_links(links)},
        )


def _normalize_entity_map(raw_map: Any) -> dict[str, dict[str, Any]]:
    """FxTwitter encodes Draft.js entityMap either as a list of {'key','value'} or as a dict."""
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            if isinstance(v, dict):
                out[str(k)] = v
    elif isinstance(raw_map, list):
        for item in raw_map:
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            val = item.get("value")
            if key is not None and isinstance(val, dict):
                out[str(key)] = val
    return out


def _apply_inline_links(text: str, entity_ranges: list[Any], entity_map: dict[str, dict[str, Any]]) -> str:
    """Inject Markdown [text](url) formatting for non-overlapping Draft.js LINK entity ranges."""
    if not text or not entity_ranges or not entity_map:
        return text
    spans: list[tuple[int, int, str]] = []
    for er in entity_ranges:
        if not isinstance(er, dict):
            continue
        key = str(er.get("key"))
        ent = entity_map.get(key) or {}
        if str(ent.get("type") or "").upper() != "LINK":
            continue
        url = str(((ent.get("data") or {}).get("url")) or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        offset = int(er.get("offset") or 0)
        length = int(er.get("length") or 0)
        if 0 <= offset < len(text) and length > 0 and offset + length <= len(text):
            spans.append((offset, offset + length, url))
    if not spans:
        return text
    spans.sort(key=lambda s: s[0], reverse=True)
    result = text
    prev_start = len(text) + 1
    for start, end, url in spans:
        if end > prev_start:
            continue
        anchor = result[start:end]
        if anchor.strip() and url not in anchor:
            result = f"{result[:start]}[{anchor}]({url}){result[end:]}"
            prev_start = start
    return result


def _render_draftjs_article(content: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
    """Render Draft.js X Long Article content blocks and extract entityMap URLs."""
    blocks = content.get("blocks") or []
    entity_map = _normalize_entity_map(content.get("entityMap"))

    links: list[dict[str, str]] = []
    for ent in entity_map.values():
        data = ent.get("data") or {}
        url = str(data.get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            links.append({"url": url, "text": ""})

    rendered: list[str] = []
    ordered_idx = 0
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "unstyled")
        raw_text = str(block.get("text") or "")
        text = _apply_inline_links(raw_text, block.get("entityRanges") or [], entity_map).strip()

        if btype == "atomic":
            ordered_idx = 0
            for er in block.get("entityRanges") or ():
                if isinstance(er, dict):
                    ent = entity_map.get(str(er.get("key"))) or {}
                    data = ent.get("data") or {}
                    if data.get("markdown"):
                        rendered.append(str(data["markdown"]).strip())
                    elif data.get("caption"):
                        rendered.append(f"_{str(data['caption']).strip()}_")
            continue

        if not text:
            ordered_idx = 0
            continue

        if btype == "ordered-list-item":
            ordered_idx += 1
            rendered.append(f"{ordered_idx}. {text}")
            continue
        ordered_idx = 0

        if btype == "header-one":
            rendered.append(f"# {text}")
        elif btype == "header-two":
            rendered.append(f"## {text}")
        elif btype == "header-three":
            rendered.append(f"### {text}")
        elif btype == "blockquote":
            rendered.append("\n".join(f"> {line}" for line in text.splitlines()))
        elif btype == "unordered-list-item":
            rendered.append(f"- {text}")
        elif btype == "code-block":
            rendered.append(f"```\n{raw_text.rstrip()}\n```")
        else:
            rendered.append(text)

    return "\n\n".join(rendered).strip(), links


def _dedup_links(links: list[dict[str, str]], limit: int = 35) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for item in links:
        u = str(item.get("url") or "").strip().rstrip(".,;:")
        if not u or u in seen:
            continue
        seen.add(u)
        out.append({"url": u, "text": str(item.get("text") or "")[:120]})
        if len(out) >= limit:
            break
    return out


register_adapter(XAdapter())
