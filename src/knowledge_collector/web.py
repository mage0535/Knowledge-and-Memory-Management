"""Web extraction routing across channel adapters, Trafilatura, Readability, Scrapling/TLS, Jina Reader, and BS4."""

from __future__ import annotations

from html import unescape
import os
import re
import time
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import requests

from runtime_support import CollectionResult
from .channels._http import DEFAULT_HEADERS, decode_response_text, extract_markdown_links, http_get, is_no_proxy_host, read_limited_bytes, validate_public_url
from .note_generator import generate_note

_ORIG_REQUESTS_GET = requests.get
_TITLE_BLOCK_MARKERS = ("attention required! | cloudflare", "just a moment...", "403: forbidden", "access denied", "安全验证", "whoa there, pardner")
SHELL_OR_BLOCK_MARKERS = (
    "javascript is disabled", "javascript is not available", "enable javascript", "please enable js",
    "just a moment...", "attention required! | cloudflare", "verify you are human", "pardon our interruption",
    "you've been blocked", "blocked by network security", "whoa there, pardner", "403: forbidden",
    "access denied", "robot check", "安全验证", "当前环境异常", "请开启javascript",
)


def _is_blocked_or_js_shell(title: str, text: str) -> bool:
    tl = (title or "").strip().lower()
    if any(m in tl for m in _TITLE_BLOCK_MARKERS):
        return True
    s = (text or "").strip()
    if len(s) >= 900 or sum(1 for p in re.split(r"\n\s*\n", s) if len(p.strip()) >= 80) >= 3:
        return False
    return any(m in f"{tl}\n{s}".lower() for m in SHELL_OR_BLOCK_MARKERS)


class WebCollector:
    ENGINES = {k: {} for k in ("channel_adapter", "trafilatura", "readability", "scrapling", "chrome_devtools", "jina_reader", "bs4", "requests_http")}
    STRATEGY = {
        "auto": ["channel_adapter", "trafilatura", "readability", "scrapling", "jina_reader", "bs4"],
        "simple_page": ["trafilatura", "readability", "bs4"],
        "dynamic_page": ["channel_adapter", "scrapling", "jina_reader", "trafilatura", "readability", "bs4"],
        "anti_bot_page": ["scrapling", "channel_adapter", "jina_reader", "trafilatura", "bs4"],
        "batch_site": ["trafilatura", "bs4"],
    }

    def collect(self, url: str, strategy: str = "auto") -> CollectionResult:
        ext = fetch_url_material(url, strategy=strategy)
        note = generate_note({"title": ext["title"], "content": ext["content"], "content_blocks": ext.get("content_blocks", []), "source_type": "web", "source_ref": url, "metadata": ext["metadata"]}, template="web")
        return CollectionResult(source_type="web", title=ext["title"], content_preview=ext["content"][:1000], url=url, note_path=note["note_path"], gbrain_slug=note["note_id"], extractor=ext["extractor"], metadata=ext["metadata"])


def _fetch_html(url: str, *, headers: dict[str, str] | None = None, timeout: int = 20) -> str:
    validate_public_url(url)
    if requests.get is not _ORIG_REQUESTS_GET:
        r = requests.get(url, timeout=timeout, headers=headers or DEFAULT_HEADERS)
        r.raise_for_status()
        return decode_response_text(read_limited_bytes(r), getattr(r, "encoding", None))
    return http_get(url, headers=headers, timeout=timeout)[2]


def _attempt_payload(engine: str, ext: dict[str, Any]) -> dict[str, Any]:
    return {"engine": engine, "ok": bool(ext.get("ok")), **{k: ext[k] for k in ("error", "title") if ext.get(k)}}


def _extract_markdown_images(text: str, limit: int = 30) -> list[dict[str, Any]]:
    seen, imgs = set(), []
    for m in re.finditer(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", text or ""):
        url = m.group(2).strip()
        if url not in seen and not url.lower().endswith(".svg"):
            seen.add(url)
            imgs.append({"url": url, "caption": m.group(1).strip()[:120]})
            if len(imgs) >= limit:
                break
    return imgs


def _merge_image_assets(existing: list[Any], inline_entries: list[dict[str, Any]]) -> list[Any]:
    seen, out = set(), []
    for item in list(existing or ()) + list(inline_entries or ()):
        url = item.get("url") if isinstance(item, dict) else str(item or "").strip()
        if url and url not in seen:
            seen.add(url)
            out.append(item)
    return out


def _finalize(url: str, strategy: str, ext: dict[str, Any], attempts: list[dict[str, Any]]) -> dict[str, Any]:
    title = (ext.get("title") or urlparse(url).netloc or "web-note").strip()
    content = (ext.get("content") or url).strip()
    raw_meta = dict(ext.get("metadata") or {})
    merged_imgs = _merge_image_assets(raw_meta.get("image_entries") or ext.get("image_assets") or [], _extract_markdown_images(content))
    meta = {**raw_meta, "strategy": strategy, "extractor": ext.get("extractor", "unknown"), "routing_attempts": attempts}
    return {"title": title, "content": content, "content_blocks": ext.get("content_blocks") or [{"type": "text", "text": content, "order": 0, "source_ref": url}], "image_assets": merged_imgs, "extractor": meta["extractor"], "metadata": meta}


def fetch_url_material(url: str, strategy: str = "auto", *, budget_seconds: float | None = None) -> dict[str, Any]:
    validate_public_url(url, check_dns=False)
    deadline = time.monotonic() + max(5.0, float(budget_seconds if budget_seconds is not None else os.environ.get("KMM_WEB_BUDGET_SECONDS", "60")))
    attempts, seq = [], WebCollector.STRATEGY.get(strategy, WebCollector.STRATEGY["auto"])

    if "channel_adapter" in seq:
        ext = _extract_via_channel_adapter(url)
        attempts.append(_attempt_payload("channel_adapter", ext))
        if ext.get("ok"):
            return _finalize(url, strategy, ext, attempts)
    if strategy == "anti_bot_page" and "scrapling" in seq and time.monotonic() < deadline:
        ext = _extract_via_scrapling(url)
        attempts.append(_attempt_payload("scrapling", ext))
        if ext.get("ok"):
            return _finalize(url, strategy, ext, attempts)

    html, http_err = "", ""
    if time.monotonic() < deadline:
        try:
            html = _fetch_html(url, timeout=min(20, max(5, int(deadline - time.monotonic()))))
        except Exception as exc:
            http_err = str(exc)

    def _try_fallbacks(base_err: str = "") -> dict[str, Any] | None:
        for eng, fn in (("scrapling", lambda: _extract_via_scrapling(url)), ("jina_reader", lambda: _extract_via_jina_reader(url))):
            if eng not in seq or (eng == "scrapling" and strategy == "anti_bot_page") or time.monotonic() >= deadline:
                continue
            res = fn()
            if eng == "scrapling" and not res.get("ok") and base_err and not res.get("error"):
                res["error"] = base_err
            attempts.append(_attempt_payload(eng, res))
            if res.get("ok"):
                return _finalize(url, strategy, res, attempts)
        return None

    if not html:
        if (hit := _try_fallbacks(http_err)) is not None:
            return hit
        raise RuntimeError(f"{http_err}; attempts={attempts}" if http_err else f"failed to fetch {url}; attempts={attempts}")

    links = _extract_outbound_links(html, url)
    for eng, fn in (("trafilatura", _extract_via_trafilatura), ("readability", _extract_via_readability)):
        if eng not in seq:
            continue
        ext = fn(url, html)
        attempts.append(_attempt_payload(eng, ext))
        if ext.get("ok") and len(ext.get("content", "")) >= 120:
            if not _is_blocked_or_js_shell(ext.get("title", ""), ext.get("content", "")):
                ext.setdefault("metadata", {})["outbound_links"] = links
                return _finalize(url, strategy, ext, attempts)
            attempts[-1].update({"ok": False, "error": "blocked or JS-shell content detected"})

    ext = _extract_via_bs4(url, html)
    blocked = _is_blocked_or_js_shell(ext.get("title", ""), ext.get("content", "").strip())
    if (blocked or (len(html) >= 800 and len(ext.get("content", "").strip()) < 80)) and (hit := _try_fallbacks()) is not None:
        return hit
    if blocked:
        attempts.append({"engine": "bs4", "ok": False, "error": "blocked or JS-shell content detected"})
        raise RuntimeError(f"Page blocked, requires JavaScript, or needs login/verification ({url}); title={ext.get('title', '')!r}")
    ext.setdefault("metadata", {})["outbound_links"] = links
    attempts.append(_attempt_payload("bs4", ext))
    return _finalize(url, strategy, ext, attempts)


def _extract_outbound_links(html: str, base_url: str, limit: int = 30) -> list[dict[str, str]]:
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    seen, links = set(), []
    for a in (soup.find("article") or soup.find("main") or soup.body or soup).find_all("a", href=True):
        if (href := str(a.get("href") or "").strip()) and not href.startswith(("#", "javascript:", "mailto:", "data:")):
            abs_u = urljoin(base_url, href)
            if urlparse(abs_u).scheme in {"http", "https"} and urlparse(abs_u).netloc and abs_u not in seen:
                seen.add(abs_u)
                links.append({"url": abs_u, "text": a.get_text(" ", strip=True)[:120]})
                if len(links) >= limit:
                    break
    return links


def _extract_via_channel_adapter(url: str) -> dict[str, Any]:
    try:
        from .channels import CHANNEL_REGISTRY
    except ImportError as exc:
        return {"ok": False, "error": str(exc)}
    last_err = "no matching channel adapter"
    for plat, adapter in CHANNEL_REGISTRY.items():
        try:
            if not adapter.can_handle(url):
                continue
            c = adapter.fetch(url)
        except Exception as exc:
            return {"ok": False, "error": f"{plat}: {exc}"}
        meta = dict(getattr(c, "metadata", None) or {})
        if getattr(c, "extraction_quality", "") == "failed":
            last_err = f"{plat}: {meta.get('error', 'channel extraction failed')}"
            continue
        if not c or not (blocks := getattr(c, "content_blocks", None)):
            continue
        text, title = "\n\n".join(b.get("text", "") for b in blocks if b.get("text")).strip(), getattr(c, "title", "") or urlparse(url).netloc
        if not text or _is_blocked_or_js_shell(title, text):
            last_err = f"{plat}: blocked or empty channel content"
            continue
        meta.update({"platform": getattr(c, "source_platform", plat), "author": getattr(c, "author", ""), "published_at": getattr(c, "published_at", ""), "extraction_quality": c.extraction_quality})
        imgs = meta.get("image_entries") or list(getattr(c, "image_assets", None) or ())
        return {"ok": True, "title": title, "content": text, "content_blocks": blocks, "image_assets": imgs, "extractor": f"channel:{plat}", "metadata": meta}
    return {"ok": False, "error": last_err}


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
    bs.update({"extractor": f"{label}+bs4"})
    bs.setdefault("metadata", {})["outbound_links"] = links
    return bs


def _extract_via_scrapling(url: str, html: str = "") -> dict[str, Any]:
    try:
        validate_public_url(url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    proxy, last_err = "" if is_no_proxy_host(url) else (os.environ.get("KMM_PROXY") or "").strip(), "scrapling unavailable"
    try:
        from scrapling.fetchers import Fetcher, StealthyFetcher
        for cls in (Fetcher, StealthyFetcher):
            try:
                kw = {"timeout": 25, **({"proxy": proxy} if proxy else {})}
                page = cls.get(url, **kw) if hasattr(cls, "get") else cls.fetch(url, **kw)
                raw = getattr(page, "html_content", None) or getattr(page, "body", "") or ""
                rh = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                if len(rh) > 200 and (parsed := _extract_html_from_fetched(url, rh, f"scrapling+{cls.__name__}")).get("ok"):
                    return parsed
            except Exception as exc:
                last_err = str(exc)
    except ImportError:
        last_err = "scrapling not installed"
    try:
        if len(rh := http_get(url, timeout=20, impersonate="chrome")[2]) > 200:
            return parsed if (parsed := _extract_html_from_fetched(url, rh, "curl_cffi")).get("ok") else {"ok": False, "error": parsed.get("error") or last_err}
    except Exception as exc:
        last_err = str(exc)
    return {"ok": False, "error": last_err}


def _extract_via_jina_reader(url: str) -> dict[str, Any]:
    if os.environ.get("KMM_DISABLE_JINA_READER") == "1":
        return {"ok": False, "error": "jina_reader disabled"}
    try:
        validate_public_url(url, check_dns=False)
        body = _fetch_html(f"https://r.jina.ai/{url}", headers={"User-Agent": DEFAULT_HEADERS["User-Agent"], "Accept": "text/markdown,text/plain;q=0.9,*/*;q=0.8", "X-Return-Format": "markdown"}, timeout=25).strip()
    except Exception as exc:
        return {"ok": False, "error": f"jina_reader: {exc}"}
    title = m.group(1).strip() if (m := re.search(r"^Title:\s*(.+)$", body, flags=re.MULTILINE)) else ""
    md = body.split("Markdown Content:", 1)[1].strip() if "Markdown Content:" in body else body
    if len(md) < 120 or _is_blocked_or_js_shell(title, md):
        return {"ok": False, "error": "jina_reader returned empty or blocked content"}
    return {"ok": True, "title": title or urlparse(url).netloc, "content": md, "extractor": "jina_reader", "metadata": {"engine": "jina_reader", "outbound_links": extract_markdown_links(md)}}


def _extract_via_trafilatura(url: str, html: str) -> dict[str, Any]:
    try:
        import trafilatura
        try:
            text = trafilatura.extract(html, url=url, include_comments=False, include_links=True, include_images=True, include_tables=True, output_format="markdown")
        except TypeError:
            text = trafilatura.extract(html, include_comments=False, include_links=True, output_format="txt")
        return {"ok": True, "title": _html_title(html, url), "content": text.strip(), "extractor": "trafilatura", "metadata": {"engine": "trafilatura"}} if (text and text.strip()) else {"ok": False, "error": "no text extracted"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _extract_via_readability(url: str, html: str) -> dict[str, Any]:
    try:
        from readability import Document
        from .channels._http import extract_html_fragment

        doc = Document(html)
        frag_txt, _, images = extract_html_fragment(BeautifulSoup(doc.summary(), "html.parser"))
        text = frag_txt or _extract_text(BeautifulSoup(doc.summary(), "html.parser"))
        return {"ok": True, "title": doc.short_title() or _html_title(html, url), "content": text, "image_assets": images, "extractor": "readability", "metadata": {"engine": "readability"}} if text else {"ok": False, "error": "no text extracted"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _extract_via_bs4(url: str, html: str) -> dict[str, Any]:
    from .channels._http import extract_html_fragment

    soup = BeautifulSoup(html, "html.parser")
    root = soup.find("article") or soup.find("main") or soup.body or soup
    text, _, images = extract_html_fragment(root)
    if not text:
        text = _extract_text(BeautifulSoup(html, "html.parser"))
    return {"ok": True, "title": _html_title(html, url), "content": text or url, "image_assets": images, "extractor": "requests+bs4", "metadata": {"engine": "bs4"}}


def _html_title(html: str, url: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    return (soup.title.string.strip() if soup.title and soup.title.string else "") or urlparse(url).netloc or "web-note"


def _extract_text(soup: BeautifulSoup) -> str:
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return re.sub(r"\n{3,}", "\n\n", "\n".join(ln.strip() for ln in unescape(soup.get_text("\n")).splitlines() if ln.strip())).strip()


def collect_web(url: str, strategy: str = "auto") -> CollectionResult:
    return WebCollector().collect(url, strategy=strategy)
