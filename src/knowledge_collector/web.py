"""Web collection with real routing across channel adapters, Scrapling, Trafilatura, Readability, and BS4."""

from __future__ import annotations

from html import unescape
import os
import re
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from runtime_support import CollectionResult
from .note_generator import generate_note


DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:134.0) Gecko/20100101 Firefox/134.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


class WebCollector:
    """Collect web content through a real fetch-and-extract routing chain."""

    ENGINES = {
        "scrapling": {
            "type": "python_or_mcp",
            "level": "high",
            "description": "Anti-bot HTTP/stealthy fetch engine via Scrapling when installed.",
        },
        "chrome_devtools": {
            "type": "optional_mcp",
            "level": "external",
            "description": "Optional Chrome DevTools browser automation fetch path when available.",
        },
        "channel_adapter": {
            "type": "adapter",
            "level": "high",
            "description": "Use source-specific channel adapters when the URL matches a supported platform.",
        },
        "knowledge_fetch_router": {
            "type": "script",
            "level": "high",
            "description": "CLI wrapper around the same in-process routing chain used by collect_web.",
        },
        "trafilatura": {
            "type": "python",
            "level": "high",
            "description": "Prefer trafilatura when installed for clean Markdown + link preservation.",
        },
        "readability": {
            "type": "python",
            "level": "medium",
            "description": "Use readability-lxml when available for article body extraction.",
        },
        "requests_http": {
            "type": "http",
            "level": "baseline",
            "description": "Direct HTTP fetch used as the transport layer for extractor engines.",
        },
        "html_metadata": {
            "type": "parser",
            "level": "baseline",
            "description": "HTML title, image, and outbound link extraction before normalization.",
        },
        "bs4": {
            "type": "builtin",
            "level": "baseline",
            "description": "Fallback HTML text extraction with BeautifulSoup.",
        },
        "plain_text_fallback": {
            "type": "fallback",
            "level": "baseline",
            "description": "Last-resort plain text preservation when richer extraction is unavailable.",
        },
        "routing_trace": {
            "type": "metadata",
            "level": "baseline",
            "description": "Persist engine-attempt trace in note metadata for observability.",
        },
    }

    STRATEGY = {
        "auto": ["channel_adapter", "trafilatura", "readability", "scrapling", "bs4"],
        "simple_page": ["trafilatura", "readability", "bs4"],
        "dynamic_page": ["channel_adapter", "scrapling", "trafilatura", "readability", "bs4"],
        "anti_bot_page": ["scrapling", "channel_adapter", "trafilatura", "bs4"],
        "batch_site": ["trafilatura", "bs4"],
    }

    def collect(self, url: str, strategy: str = "auto") -> CollectionResult:
        extracted = fetch_url_material(url, strategy=strategy)
        note = generate_note(
            {
                "title": extracted["title"],
                "content": extracted["content"],
                "content_blocks": extracted.get("content_blocks", []),
                "source_type": "web",
                "source_ref": url,
                "metadata": extracted["metadata"],
            },
            template="web",
        )
        return CollectionResult(
            source_type="web",
            title=extracted["title"],
            content_preview=extracted["content"][:1000],
            url=url,
            note_path=note["note_path"],
            gbrain_slug=note["note_id"],
            extractor=extracted["extractor"],
            metadata=extracted["metadata"],
        )


def fetch_url_material(url: str, strategy: str = "auto") -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    sequence = WebCollector.STRATEGY.get(strategy, WebCollector.STRATEGY["auto"])

    if "channel_adapter" in sequence:
        extracted = _extract_via_channel_adapter(url)
        attempts.append(_attempt_payload("channel_adapter", extracted))
        if extracted.get("ok"):
            return _finalize_extraction(url, strategy, extracted, attempts)

    html = ""
    http_error = ""
    if strategy == "anti_bot_page" and "scrapling" in sequence:
        scrap_res = _extract_via_scrapling(url, html="")
        attempts.append(_attempt_payload("scrapling", scrap_res))
        if scrap_res.get("ok"):
            return _finalize_extraction(url, strategy, scrap_res, attempts)

    try:
        response = _http_get(url)
        html = _response_html(response)
    except Exception as exc:
        http_error = str(exc)

    if not html and "scrapling" in sequence:
        scrap_res = _extract_via_scrapling(url, html="")
        if not scrap_res.get("ok") and http_error and not scrap_res.get("error"):
            scrap_res["error"] = http_error
        attempts.append(_attempt_payload("scrapling", scrap_res))
        if scrap_res.get("ok"):
            return _finalize_extraction(url, strategy, scrap_res, attempts)
        if not html:
            raise RuntimeError(http_error or scrap_res.get("error") or f"failed to fetch {url}")

    outbound_links = _extract_outbound_links(html, url)

    if "trafilatura" in sequence:
        extracted = _extract_via_trafilatura(url, html)
        attempts.append(_attempt_payload("trafilatura", extracted))
        if extracted.get("ok") and len(extracted.get("content", "")) >= 120:
            extracted.setdefault("metadata", {})["outbound_links"] = outbound_links
            return _finalize_extraction(url, strategy, extracted, attempts)

    if "readability" in sequence:
        extracted = _extract_via_readability(url, html)
        attempts.append(_attempt_payload("readability", extracted))
        if extracted.get("ok") and len(extracted.get("content", "")) >= 120:
            extracted.setdefault("metadata", {})["outbound_links"] = outbound_links
            return _finalize_extraction(url, strategy, extracted, attempts)

    if "scrapling" in sequence and strategy != "anti_bot_page":
        scrap_res = _extract_via_scrapling(url, html="")
        attempts.append(_attempt_payload("scrapling", scrap_res))
        if scrap_res.get("ok"):
            return _finalize_extraction(url, strategy, scrap_res, attempts)

    extracted = _extract_via_bs4(url, html)
    extracted.setdefault("metadata", {})["outbound_links"] = outbound_links
    attempts.append(_attempt_payload("bs4", extracted))
    return _finalize_extraction(url, strategy, extracted, attempts)


def _response_html(response: Any) -> str:
    enc = getattr(response, "encoding", None)
    raw = getattr(response, "content", None)
    if isinstance(raw, (bytes, bytearray)) and (not enc or str(enc).lower() == "iso-8859-1"):
        apparent = getattr(response, "apparent_encoding", None) or "utf-8"
        return bytes(raw).decode(apparent, errors="replace")
    return response.text


def _http_get(url: str) -> requests.Response:
    proxy = (os.environ.get("KMM_PROXY") or "").strip()
    if proxy:
        response = requests.get(
            url,
            timeout=20,
            headers=DEFAULT_HEADERS,
            proxies={"http": proxy, "https": proxy},
        )
    else:
        response = requests.get(url, timeout=20, headers=DEFAULT_HEADERS)
    response.raise_for_status()
    return response


def _attempt_payload(engine: str, extracted: dict[str, Any]) -> dict[str, Any]:
    payload = {"engine": engine, "ok": bool(extracted.get("ok"))}
    if extracted.get("error"):
        payload["error"] = extracted["error"]
    if extracted.get("title"):
        payload["title"] = extracted["title"]
    return payload


def _finalize_extraction(url: str, strategy: str, extracted: dict[str, Any], attempts: list[dict[str, Any]]) -> dict[str, Any]:
    title = (extracted.get("title") or urlparse(url).netloc or "web-note").strip()
    content = (extracted.get("content") or url).strip()
    metadata = dict(extracted.get("metadata") or {})
    metadata.update(
        {
            "strategy": strategy,
            "extractor": extracted.get("extractor", "unknown"),
            "routing_attempts": attempts,
        }
    )
    return {
        "title": title,
        "content": content,
        "content_blocks": extracted.get("content_blocks") or [{"type": "text", "text": content, "order": 0, "source_ref": url}],
        "extractor": extracted.get("extractor", "unknown"),
        "metadata": metadata,
    }


def _extract_outbound_links(html: str, base_url: str, limit: int = 30) -> list[dict[str, str]]:
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    root = soup.find("article") or soup.find("main") or soup.body or soup
    seen: set[str] = set()
    links: list[dict[str, str]] = []
    for anchor in root.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "data:")):
            continue
        abs_url = urljoin(base_url, href)
        parsed = urlparse(abs_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        if abs_url in seen:
            continue
        seen.add(abs_url)
        links.append({"url": abs_url, "text": anchor.get_text(" ", strip=True)[:120]})
        if len(links) >= limit:
            break
    return links


def _extract_via_channel_adapter(url: str) -> dict[str, Any]:
    try:
        from .channels import CHANNEL_REGISTRY
    except ImportError as exc:
        return {"ok": False, "error": str(exc)}

    for platform, adapter in CHANNEL_REGISTRY.items():
        try:
            if not adapter.can_handle(url):
                continue
            content = adapter.fetch(url)
        except Exception as exc:
            return {"ok": False, "error": f"{platform}: {exc}"}
        if not content or not content.content_blocks:
            continue
        text = "\n\n".join(block.get("text", "") for block in content.content_blocks if block.get("text")).strip()
        if not text:
            continue
        meta = dict(getattr(content, "metadata", None) or {})
        meta.update(
            {
                "platform": getattr(content, "source_platform", platform),
                "author": getattr(content, "author", ""),
                "published_at": getattr(content, "published_at", ""),
                "extraction_quality": getattr(content, "extraction_quality", ""),
            }
        )
        return {
            "ok": True,
            "title": getattr(content, "title", "") or urlparse(url).netloc,
            "content": text,
            "content_blocks": content.content_blocks,
            "extractor": f"channel:{platform}",
            "metadata": meta,
        }
    return {"ok": False, "error": "no matching channel adapter"}


def _extract_via_scrapling(url: str, html: str = "") -> dict[str, Any]:
    try:
        from scrapling.fetchers import Fetcher, StealthyFetcher
    except ImportError:
        return {"ok": False, "error": "scrapling not installed"}

    proxy = (os.environ.get("KMM_PROXY") or "").strip() or None
    page = None
    last_err = "scrapling returned empty page"
    for cls in (Fetcher, StealthyFetcher):
        try:
            kwargs: dict[str, Any] = {"timeout": 25}
            if proxy:
                kwargs["proxy"] = proxy
            page = cls.get(url, **kwargs) if hasattr(cls, "get") else cls.fetch(url, **kwargs)
            raw_html = getattr(page, "html_content", None) or getattr(page, "body", "") or ""
            if isinstance(raw_html, bytes):
                raw_html = raw_html.decode("utf-8", errors="replace")
            if raw_html and len(raw_html) > 200:
                links = _extract_outbound_links(raw_html, url)
                trafi = _extract_via_trafilatura(url, raw_html)
                if trafi.get("ok"):
                    trafi["extractor"] = f"scrapling+{cls.__name__}+trafilatura"
                    trafi.setdefault("metadata", {})["outbound_links"] = links
                    return trafi
                bs = _extract_via_bs4(url, raw_html)
                bs["extractor"] = f"scrapling+{cls.__name__}+bs4"
                bs.setdefault("metadata", {})["outbound_links"] = links
                return bs
        except Exception as exc:
            last_err = str(exc)
            continue
    return {"ok": False, "error": last_err}


def _extract_via_trafilatura(url: str, html: str) -> dict[str, Any]:
    try:
        import trafilatura
    except ImportError:
        return {"ok": False, "error": "trafilatura not installed"}

    try:
        text = trafilatura.extract(
            html,
            url=url,
            include_comments=False,
            include_links=True,
            include_images=True,
            include_tables=True,
            output_format="markdown",
        )
    except TypeError:
        text = trafilatura.extract(html, include_comments=False, include_links=True, output_format="txt")
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if not text or not text.strip():
        return {"ok": False, "error": "no text extracted"}
    title = _html_title(html, url)
    return {
        "ok": True,
        "title": title,
        "content": text.strip(),
        "extractor": "trafilatura",
        "metadata": {"engine": "trafilatura"},
    }


def _extract_via_readability(url: str, html: str) -> dict[str, Any]:
    try:
        from readability import Document
    except ImportError:
        return {"ok": False, "error": "readability not installed"}

    try:
        document = Document(html)
        title = document.short_title() or _html_title(html, url)
        summary_html = document.summary()
        soup = BeautifulSoup(summary_html, "html.parser")
        text = _extract_text(soup)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if not text:
        return {"ok": False, "error": "no text extracted"}
    return {
        "ok": True,
        "title": title,
        "content": text,
        "extractor": "readability",
        "metadata": {"engine": "readability"},
    }


def _extract_via_bs4(url: str, html: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    title = _html_title(html, url)
    text = _extract_text(soup)
    return {
        "ok": True,
        "title": title,
        "content": text or url,
        "extractor": "requests+bs4",
        "metadata": {"engine": "bs4"},
    }


def _html_title(html: str, url: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
        if title:
            return title
    return urlparse(url).netloc or "web-note"


def _extract_text(soup: BeautifulSoup) -> str:
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text("\n")
    text = unescape(text)
    lines = [line.strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def collect_web(url: str, strategy: str = "auto") -> CollectionResult:
    return WebCollector().collect(url, strategy=strategy)
