"""Shared SSRF-safe HTTP utilities with session pooling, byte limits, and TLS impersonation."""

from __future__ import annotations

from http.cookiejar import MozillaCookieJar
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import threading
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:134.0) Gecko/20100101 Firefox/134.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
API_HEADERS = {**DEFAULT_HEADERS, "Accept": "application/json,text/plain,*/*"}
DEFAULT_MAX_HTTP_BYTES = 10 * 1024 * 1024
_BLOCKED_HOSTNAMES = {"localhost", "ip6-localhost", "ip6-loopback", "metadata.google.internal", "metadata"}
_PROXY_ENV_KEYS = ("KMM_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")

_SESSION_LOCK, _COOKIE_LOCK = threading.Lock(), threading.Lock()
_SESSION_POOL: dict[tuple[bool, str], requests.Session] = {}
_COOKIE_CACHE: dict[tuple[str, int, int], dict[str, str]] = {}


def _is_ip_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 4 and (int(ip) & 0xFFC00000 == 0x64400000):  # RFC 6598 CGNAT
        return False
    return bool(ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified))


def _has_env_proxy(url: str) -> bool:
    return not is_no_proxy_host(url) and any((os.environ.get(k) or "").strip() for k in _PROXY_ENV_KEYS)


def validate_public_url(url: str, *, allow_private: bool = False, check_dns: bool = True) -> str:
    """Validate HTTP(S) URL and reject loopback, private, CGNAT, and metadata SSRF targets."""
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Unsupported or invalid URL: {url!r}")
    if allow_private or os.environ.get("KMM_ALLOW_PRIVATE_URLS", "").strip() == "1":
        return cleaned
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host or host in _BLOCKED_HOSTNAMES or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"Blocked non-public host in URL: {url!r}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if not _is_ip_public(ip):
            raise ValueError(f"Blocked non-public IP URL: {url!r}")
        return cleaned
    if check_dns and not _has_env_proxy(cleaned):
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        except OSError:
            infos = []
        for *_, sockaddr in infos:
            try:
                resolved = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
            except ValueError:
                continue
            if not _is_ip_public(resolved):
                raise ValueError(f"Blocked DNS resolution to non-public IP for URL: {url!r}")
    return cleaned


def decode_response_text(raw: bytes | str | None, encoding: str | None = None, apparent_encoding: str | None = None) -> str:
    if raw is None or isinstance(raw, str):
        return raw or ""
    enc = (encoding or "").strip().lower()
    app = (apparent_encoding or "").strip()
    cands = ([enc] if enc and enc not in {"iso-8859-1", "latin-1", "latin1"} else []) + ["utf-8"] + ([app] if app else ["gb18030"])
    for i, cand in enumerate(cands):
        try:
            return raw.decode(cand, errors="strict" if i < len(cands) - 1 else "replace")
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def is_no_proxy_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").strip().lower()
    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for item in (t.strip().lower() for t in raw.split(",") if t.strip()):
        if item == "*":
            return True
        ih = item.split(":", 1)[0]
        if (ih.startswith(".") and (host == ih[1:] or host.endswith(ih))) or host == ih or host.endswith(f".{ih}"):
            return True
    return False


def load_cookies_dict(cookies_file: str | None) -> dict[str, str]:
    if not cookies_file:
        return {}
    path = Path(cookies_file).expanduser()
    try:
        st = path.stat()
        key = (str(path), int(st.st_mtime_ns), int(st.st_size))
        with _COOKIE_LOCK:
            if (cached := _COOKIE_CACHE.get(key)) is not None:
                return dict(cached)
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    result: dict[str, str] = {}
    if raw.startswith(("[", "{")):
        try:
            parsed = json.loads(raw)
            items = parsed["cookies"] if isinstance(parsed, dict) and isinstance(parsed.get("cookies"), list) else parsed
            if isinstance(items, dict):
                result = {str(k): str(v) for k, v in items.items() if k and v is not None}
            elif isinstance(items, list):
                result = {str(i["name"]): str(i["value"]) for i in items if isinstance(i, dict) and i.get("name") and i.get("value") is not None}
        except ValueError:
            pass
    else:
        try:
            jar = MozillaCookieJar(str(path))
            jar.load(ignore_discard=True, ignore_expires=True)
            result = {c.name: str(c.value or "") for c in jar if c.name}
        except Exception:
            for ln in (l.strip() for l in raw.splitlines() if l.strip() and not l.lstrip().startswith("#")):
                if len(parts := ln.split("\t")) >= 7 and parts[5]:
                    result[parts[5]] = parts[6]
    with _COOKIE_LOCK:
        if len(_COOKIE_CACHE) > 64:
            _COOKIE_CACHE.clear()
        _COOKIE_CACHE[key] = dict(result)
    return result


def get_pooled_session(*, force_direct: bool = False, proxy: str = "") -> requests.Session:
    key = (bool(force_direct), proxy)
    with _SESSION_LOCK:
        if (sess := _SESSION_POOL.get(key)) is not None:
            return sess
        sess = requests.Session()
        if force_direct:
            sess.trust_env = False
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        if len(_SESSION_POOL) > 32:
            _SESSION_POOL.clear()
        _SESSION_POOL[key] = sess
        return sess


def read_limited_bytes(resp: Any, *, max_bytes: int | None = None) -> bytes:
    cap = max_bytes if max_bytes is not None else int(os.environ.get("KMM_MAX_HTTP_BYTES", DEFAULT_MAX_HTTP_BYTES))
    try:
        cl = (getattr(resp, "headers", None) or {}).get("Content-Length")
        if cl is not None and str(cl).strip().isdigit() and int(str(cl).strip()) > cap:
            raise ValueError(f"HTTP response Content-Length {cl} exceeds cap {cap}")
        if callable(iter_fn := getattr(resp, "iter_content", None)):
            chunks, total = [], 0
            for chunk in iter_fn(chunk_size=65536):
                if chunk:
                    total += len(chunk)
                    if total > cap:
                        raise ValueError(f"HTTP response body exceeded max_bytes ({cap})")
                    chunks.append(chunk)
            return b"".join(chunks)
        raw = getattr(resp, "content", None) or str(getattr(resp, "text", "") or "").encode("utf-8", errors="replace")
        if len(raw) > cap:
            raise ValueError(f"HTTP response body exceeded max_bytes ({cap})")
        return bytes(raw)
    finally:
        if callable(close_fn := getattr(resp, "close", None)):
            try:
                close_fn()
            except Exception:
                pass


def _effective_proxy(url: str, proxy: str | None) -> tuple[bool, str]:
    if proxy is not None:
        return ((c := proxy.strip()) == ""), c
    if is_no_proxy_host(url):
        return True, ""
    return False, (os.environ.get("KMM_PROXY") or "").strip()


def _send_http(
    method: str, url: str, *, headers: dict[str, str], timeout: int = 20, allow_redirects: bool = True,
    impersonate: bool | str = False, cookies_file: str | None = None, proxy: str | None = None,
    json_body: dict[str, Any] | None = None, max_bytes: int | None = None, allow_private: bool = False,
) -> tuple[int, str, str]:
    cur_url, cur_method, cur_body = url, method.upper(), json_body
    cookies = load_cookies_dict(cookies_file)
    imp = None if not impersonate else (impersonate.strip() if isinstance(impersonate, str) and impersonate.strip().lower() not in {"true", "1", "yes"} else "chrome")

    for _hop in range(7):
        force_direct, resolved_proxy = _effective_proxy(cur_url, proxy)
        validate_public_url(cur_url, allow_private=allow_private, check_dns=not bool(resolved_proxy))
        proxies = {"http": "", "https": ""} if force_direct else ({"http": resolved_proxy, "https": resolved_proxy} if resolved_proxy else None)
        resp: Any = None
        if imp:
            try:
                from curl_cffi import requests as cffi_requests  # type: ignore
                ckw = {"headers": headers, "timeout": timeout, "allow_redirects": False, "impersonate": imp, "stream": True,
                       **({"json": cur_body} if cur_body is not None else {}), **({"cookies": cookies} if cookies else {}), **({"proxies": proxies} if proxies is not None else {})}
                resp = getattr(cffi_requests, cur_method.lower())(cur_url, **ckw)
            except ImportError:
                resp = None
        if resp is None:
            sess = get_pooled_session(force_direct=force_direct, proxy=resolved_proxy)
            rkw = {"headers": headers, "timeout": timeout, "allow_redirects": False, "cookies": cookies or None, "proxies": None if force_direct else proxies, "stream": True, **({"json": cur_body} if cur_body is not None else {})}
            resp = sess.request(cur_method, cur_url, **rkw)

        status, hdrs = int(getattr(resp, "status_code", 200)), getattr(resp, "headers", None) or {}
        if allow_redirects and status in {301, 302, 303, 307, 308} and (loc := hdrs.get("Location") or hdrs.get("location")):
            try:
                resp.close()
            except Exception:
                pass
            cur_url = urljoin(cur_url, str(loc).strip())
            if status in {301, 302, 303} and cur_method not in {"GET", "HEAD"}:
                cur_method, cur_body = "GET", None
            continue

        raw_bytes = read_limited_bytes(resp, max_bytes=max_bytes)
        if status >= 400:
            raise requests.HTTPError(f"HTTP {status} for {cur_url}", response=resp)
        return status, str(getattr(resp, "url", cur_url) or cur_url), decode_response_text(raw_bytes, getattr(resp, "encoding", None))
    raise requests.TooManyRedirects(f"Exceeded max redirect hops for {url}")


def http_get(url: str, *, headers: dict[str, str] | None = None, timeout: int = 20, allow_redirects: bool = True, impersonate: bool | str = False, cookies_file: str | None = None, proxy: str | None = None, max_bytes: int | None = None, allow_private: bool = False) -> tuple[int, str, str]:
    return _send_http("GET", url, headers={**DEFAULT_HEADERS, **(headers or {})}, timeout=timeout, allow_redirects=allow_redirects, impersonate=impersonate, cookies_file=cookies_file, proxy=proxy, max_bytes=max_bytes, allow_private=allow_private)


def http_get_json(url: str, *, headers: dict[str, str] | None = None, timeout: int = 20, impersonate: bool | str = False, cookies_file: str | None = None, proxy: str | None = None) -> Any:
    return json.loads(http_get(url, headers={**API_HEADERS, **(headers or {})}, timeout=timeout, impersonate=impersonate, cookies_file=cookies_file, proxy=proxy)[2])


def http_post_json(url: str, *, json_body: dict[str, Any], headers: dict[str, str] | None = None, timeout: int = 20, impersonate: bool | str = False, cookies_file: str | None = None, proxy: str | None = None) -> Any:
    return json.loads(_send_http("POST", url, headers={**API_HEADERS, "Content-Type": "application/json", **(headers or {})}, timeout=timeout, impersonate=impersonate, cookies_file=cookies_file, proxy=proxy, json_body=json_body)[2])


def extract_markdown_links(markdown_text: str, limit: int = 30) -> list[dict[str, str]]:
    seen, links = set(), []
    for pat, has_text in ((r"\[([^\]]{1,160})\]\((https?://[^)\s<>\"']+)\)", True), (r"https?://[^\s<>()\"'\]]+", False)):
        for m in re.finditer(pat, markdown_text or ""):
            url = m.group(2 if has_text else 0).strip().rstrip(".,;:")
            if url not in seen:
                seen.add(url)
                links.append({"url": url, "text": m.group(1).strip()[:120] if has_text else ""})
                if len(links) >= limit:
                    return links
    return links


def extract_html_fragment(
    root: Any,
    *,
    img_attrs: tuple[str, ...] = ("data-src", "data-original", "data-actualsrc", "src"),
    resolve_link: Any = None,
    link_limit: int = 30,
) -> tuple[str, list[dict[str, str]], list[str]]:
    """Convert an HTML article node into clean Markdown text, preserving inline images and links."""
    for tag in root(["script", "style", "noscript"]):
        tag.decompose()

    links, seen_links = [], set()
    for a in root.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if resolve_link is not None:
            href = resolve_link(href)
        if href.startswith(("http://", "https://")) and href not in seen_links:
            seen_links.add(href)
            links.append({"url": href, "text": a.get_text(" ", strip=True)[:120]})
            if len(links) >= link_limit:
                break

    images, seen_imgs = [], set()
    for img in root.select("img"):
        src = next((str(img.get(k) or "").strip() for k in img_attrs if img.get(k)), "")
        if not src or src.startswith("data:") or src.lower().endswith(".svg"):
            continue
        if src.startswith("//"):
            src = f"https:{src}"
        if not src.startswith(("http://", "https://")):
            continue
        low = f"{src} {' '.join(img.get('class') or [])}".lower()
        if any(skip in low for skip in ("avatar", "emoji", "favicon", "wx_fmt=svg")):
            continue
        if src not in seen_imgs:
            seen_imgs.add(src)
            images.append(src)
        alt = str(img.get("alt") or "").strip()[:80]
        if not alt and (fig := img.find_parent("figure")) and (cap := fig.find("figcaption")):
            alt = cap.get_text(" ", strip=True)[:80]
        alt = re.sub(r"[\[\]\r\n]+", " ", alt).strip()[:80]
        img.replace_with(f"\n![{alt or '原文配图'}]({src})\n")

    for level, tag_name in ((2, "h2"), (3, "h3"), (4, "h4")):
        for h in root.select(tag_name):
            if (txt := h.get_text(" ", strip=True)):
                h.replace_with(f"\n{'#' * level} {txt}\n")

    for pre in root.select("pre"):
        pre.replace_with(f"\n```\n{pre.get_text()}\n```\n")

    text = re.sub(r"\n{3,}", "\n\n", root.get_text("\n", strip=True)).strip()
    return text, links, images
