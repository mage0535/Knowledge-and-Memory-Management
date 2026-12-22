"""Web collection with real routing across channel adapters, Scrapling, Jina Reader, Trafilatura, Readability, and BS4."""

from __future__ import annotations

from html import unescape
import os
import re
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from runtime_support import CollectionResult
from .channels._http import extract_markdown_links, is_no_proxy_host
from .note_generator import generate_note


DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:134.0) Gecko/20100101 Firefox/134.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

SHELL_OR_BLOCK_MARKERS = (
    "javascript is disabled",
    "javascript is not available",
    "enable javascript",
    "please enable js",
    "just a moment...",
    "attention required! | cloudflare",
    "verify you are human",
    "pardon our interruption",
    "you've been blocked",
    "blocked by network security",
    "whoa there, pardner",
    "403: forbidden",
    "access denied",
    "robot check",
    "安全验证",
    "当前环境异常",
    "请开启javascript",
)


def _is_blocked_or_js_shell(title: str, text: str) -> bool:
    """Detect JS-disabled placeholders, CAPTCHA gates, and WAF challenge pages without false positives on real articles."""
    stripped = (text or "").strip()
    if len(stripped) >= 900:
        return False
    combined = f"{title or ''}\n{stripped}".lower()
    return any(marker in combined for marker in SHELL_OR_BLOCK_MARKERS)


class WebCollector:
    """Collect web content through a real fetch-and-extract routing chain."""

    ENGINES = {
        "scrapling": {
            "type": "python_or_mcp",
            "level": "high",
            "description": "Anti-bot HTTP/stealthy fetch engine via Scrapling and curl_cffi TLS impersonation.",
        },
        "jina_reader": {
            "type": "http_reader",
            "level": "high",
            "description": "Jina Reader Markdown extraction fallback for JS-heavy and dynamic web apps.",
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
        "auto": ["channel_adapter", "trafilatura", "readability", "scrapling", "jina_reader", "bs4"],
        "simple_page": ["trafilatura", "readability", "bs4"],
        "dynamic_page": ["channel_adapter", "scrapling", "jina_reader", "trafilatura", "readability", "bs4"],
        "anti_bot_page": ["scrapling", "channel_adapter", "jina_reader", "trafilatura", "bs4"],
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

    if not html:
        if "scrapling" in sequence and strategy != "anti_bot_page":
            scrap_res = _extract_via_scrapling(url, html="")
            if not scrap_res.get("ok") and http_error and not scrap_res.get("error"):
                scrap_res["error"] = http_error
            attempts.append(_attempt_payload("scrapling", scrap_res))
            if scrap_res.get("ok"):
                return _finalize_extraction(url, strategy, scrap_res, attempts)
        if "jina_reader" in sequence:
            jina_res = _extract_via_jina_reader(url)
            attempts.append(_attempt_payload("jina_reader", jina_res))
            if jina_res.get("ok"):
                return _finalize_extraction(url, strategy, jina_res, attempts)
        raise RuntimeError(http_error or f"failed to fetch {url}; attempts={attempts}")

    outbound_links = _extract_outbound_links(html, url)

    if "trafilatura" in sequence:
        extracted = _extract_via_trafilatura(url, html)
        attempts.append(_attempt_payload("trafilatura", extracted))
        if extracted.get("ok") and len(extracted.get("content", "")) >= 120:
            if not _is_blocked_or_js_shell(extracted.get("title", ""), extracted.get("content", "")):
                extracted.setdefault("metadata", {})["outbound_links"] = outbound_links
                return _finalize_extraction(url, strategy, extracted, attempts)
            attempts[-1]["ok"] = False
            attempts[-1]["error"] = "blocked or JS-shell content detected"

    if "readability" in sequence:
        extracted = _extract_via_readability(url, html)
        attempts.append(_attempt_payload("readability", extracted))
        if extracted.get("ok") and len(extracted.get("content", "")) >= 120:
            if not _is_blocked_or_js_shell(extracted.get("title", ""), extracted.get("content", "")):
                extracted.setdefault("metadata", {})["outbound_links"] = outbound_links
                return _finalize_extraction(url, strategy, extracted, attempts)
            attempts[-1]["ok"] = False
            attempts[-1]["error"] = "blocked or JS-shell content detected"

    extracted = _extract_via_bs4(url, html)
    bs_content = (extracted.get("content") or "").strip()
    is_blocked = _is_blocked_or_js_shell(extracted.get("title", ""), bs_content)
    # Escalate to anti-bot / JS readers only when blocked or when a large HTML shell yielded negligible text.
    looks_like_js_app = len(html) >= 800 and len(bs_content) < 80
    if is_blocked or looks_like_js_app:
        if "scrapling" in sequence and strategy != "anti_bot_page":
            scrap_res = _extract_via_scrapling(url, html="")
            attempts.append(_attempt_payload("scrapling", scrap_res))
            if scrap_res.get("ok"):
                return _finalize_extraction(url, strategy, scrap_res, attempts)

        if "jina_reader" in sequence:
            jina_res = _extract_via_jina_reader(url)
            attempts.append(_attempt_payload("jina_reader", jina_res))
            if jina_res.get("ok"):
                return _finalize_extraction(url, strategy, jina_res, attempts)

    if is_blocked:
        attempts.append({"engine": "bs4", "ok": False, "error": "blocked or JS-shell content detected"})
        raise RuntimeError(
            f"Page blocked, requires JavaScript, or needs login/verification ({url}); "
            f"title={extracted.get('title', '')!r}"
        )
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
    proxy = "" if is_no_proxy_host(url) else (os.environ.get("KMM_PROXY") or "").strip()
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

    last_error = "no matching channel adapter"
    for platform, adapter in CHANNEL_REGISTRY.items():
        try:
            if not adapter.can_handle(url):
                continue
            content = adapter.fetch(url)
        except Exception as exc:
            return {"ok": False, "error": f"{platform}: {exc}"}
        quality = getattr(content, "extraction_quality", "")
        meta = dict(getattr(content, "metadata", None) or {})
        if quality == "failed":
            last_error = f"{platform}: {meta.get('error', 'channel extraction failed')}"
            continue
        if not content or not getattr(content, "content_blocks", None):
            continue
        text = "\n\n".join(block.get("text", "") for block in content.content_blocks if block.get("text")).strip()
        title = getattr(content, "title", "") or urlparse(url).netloc
        if not text or _is_blocked_or_js_shell(title, text):
            last_error = f"{platform}: blocked or empty channel content"
            continue
        meta.update(
            {
                "platform": getattr(content, "source_platform", platform),
                "author": getattr(content, "author", ""),
                "published_at": getattr(content, "published_at", ""),
                "extraction_quality": quality,
            }
        )
        return {
            "ok": True,
            "title": title,
            "content": text,
            "content_blocks": content.content_blocks,
            "extractor": f"channel:{platform}",
            "metadata": meta,
        }
    return {"ok": False, "error": last_error}


def _extract_html_from_fetched(url: str, raw_html: str, label: str) -> dict[str, Any]:
    links = _extract_outbound_links(raw_html, url)
    trafi = _extract_via_trafilatura(url, raw_html)
    if trafi.get("ok") and not _is_blocked_or_js_shell(trafi.get("title", ""), trafi.get("content", "")):
        trafi["extractor"] = f"{label}+trafilatura"
        trafi.setdefault("metadata", {})["outbound_links"] = links
        return trafi
    bs = _extract_via_bs4(url, raw_html)
    if _is_blocked_or_js_shell(bs.get("title", ""), bs.get("content", "")):
        return {"ok": False, "error": f"{label}: blocked or JS-shell page"}
    if len((bs.get("content") or "").strip()) < 80:
        return {"ok": False, "error": f"{label}: insufficient content"}
    bs["extractor"] = f"{label}+bs4"
    bs.setdefault("metadata", {})["outbound_links"] = links
    return bs


def _extract_via_scrapling(url: str, html: str = "") -> dict[str, Any]:
    proxy = "" if is_no_proxy_host(url) else (os.environ.get("KMM_PROXY") or "").strip()
    last_err = "scrapling unavailable"
    try:
        from scrapling.fetchers import Fetcher, StealthyFetcher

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
                    parsed = _extract_html_from_fetched(url, raw_html, f"scrapling+{cls.__name__}")
                    if parsed.get("ok"):
                        return parsed
                    last_err = parsed.get("error") or last_err
            except Exception as exc:
                last_err = str(exc)
                continue
    except ImportError:
        last_err = "scrapling not installed"

    # Direct curl_cffi Chrome TLS impersonation fallback
    try:
        from curl_cffi import requests as cffi_requests  # type: ignore

        cffi_kwargs: dict[str, Any] = {"timeout": 20, "headers": DEFAULT_HEADERS, "impersonate": "chrome"}
        if proxy:
            cffi_kwargs["proxies"] = {"http": proxy, "https": proxy}
        elif is_no_proxy_host(url):
            cffi_kwargs["proxies"] = {"http": "", "https": ""}
        resp = cffi_requests.get(url, **cffi_kwargs)
        resp.raise_for_status()
        raw_html = resp.content.decode("utf-8", errors="replace") if isinstance(resp.content, (bytes, bytearray)) else str(resp.text)
        if raw_html and len(raw_html) > 200:
            parsed = _extract_html_from_fetched(url, raw_html, "curl_cffi")
            if parsed.get("ok"):
                return parsed
            last_err = parsed.get("error") or last_err
    except ImportError:
        pass
    except Exception as exc:
        last_err = str(exc)

    return {"ok": False, "error": last_err}


def _is_local_or_private_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").strip().lower()
    if not host:
        return True
    if host in {"localhost", "::1"} or host.startswith(("127.", "10.", "192.168.")):
        return True
    if host.endswith((".local", ".internal")):
        return True
    return False


def _extract_via_jina_reader(url: str) -> dict[str, Any]:
    if os.environ.get("KMM_DISABLE_JINA_READER") == "1":
        return {"ok": False, "error": "jina_reader disabled"}
    if not url.startswith(("http://", "https://")) or _is_local_or_private_host(url):
        return {"ok": False, "error": "jina_reader skipped for local/non-http URL"}

    reader_url = f"https://r.jina.ai/{url}"
    headers = {
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
        "Accept": "text/markdown,text/plain;q=0.9,*/*;q=0.8",
        "X-Return-Format": "markdown",
    }
    proxy = (os.environ.get("KMM_PROXY") or "").strip()
    try:
        if proxy:
            resp = requests.get(reader_url, timeout=25, headers=headers, proxies={"http": proxy, "https": proxy})
        else:
            resp = requests.get(reader_url, timeout=25, headers=headers)
        resp.raise_for_status()
        body = _response_html(resp).strip()
    except Exception as exc:
        return {"ok": False, "error": f"jina_reader: {exc}"}

    title = ""
    markdown = body
    title_match = re.search(r"^Title:\s*(.+)$", body, flags=re.MULTILINE)
    if title_match:
        title = title_match.group(1).strip()
    marker = "Markdown Content:"
    if marker in body:
        markdown = body.split(marker, 1)[1].strip()

    if len(markdown) < 120 or _is_blocked_or_js_shell(title, markdown):
        return {"ok": False, "error": "jina_reader returned empty or blocked content"}

    return {
        "ok": True,
        "title": title or urlparse(url).netloc,
        "content": markdown,
        "extractor": "jina_reader",
        "metadata": {
            "engine": "jina_reader",
            "outbound_links": extract_markdown_links(markdown),
        },
    }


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
