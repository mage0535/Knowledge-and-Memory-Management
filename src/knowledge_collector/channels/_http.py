"""Shared HTTP utilities for KMM channel adapters and media helpers.

Uses requests (with PySocks support for socks5h://) and optional curl_cffi
Chrome TLS impersonation while honoring NO_PROXY/no_proxy rules.
"""

from __future__ import annotations

from http.cookiejar import MozillaCookieJar
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

import requests


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64; rv:134.0) "
        "Gecko/20100101 Firefox/134.0"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

API_HEADERS = {
    "User-Agent": DEFAULT_HEADERS["User-Agent"],
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": DEFAULT_HEADERS["Accept-Language"],
}


def decode_response_text(raw: bytes | str | None, encoding: str | None = None, apparent_encoding: str | None = None) -> str:
    """Decode HTTP payload bytes cleanly without ISO-8859-1 UTF-8 mojibake."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    enc = (encoding or "").strip().lower()
    if enc and enc not in {"iso-8859-1", "latin-1", "latin1"}:
        try:
            return raw.decode(enc, errors="replace")
        except LookupError:
            pass
    cand = (apparent_encoding or "").strip() or "utf-8"
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode(cand, errors="replace")
        except LookupError:
            return raw.decode("utf-8", errors="replace")


def is_no_proxy_host(url: str) -> bool:
    """Check whether URL host matches NO_PROXY / no_proxy rules."""
    host = (urlparse(url).hostname or "").strip().lower()
    if not host:
        return False
    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for token in raw.split(","):
        item = token.strip().lower()
        if not item:
            continue
        if item == "*":
            return True
        item_host = item.split(":", 1)[0]
        if item_host.startswith("."):
            bare = item_host[1:]
            if host == bare or host.endswith(item_host):
                return True
        elif host == item_host or host.endswith(f".{item_host}"):
            return True
    return False


def load_cookies_dict(cookies_file: str | None) -> dict[str, str]:
    """Load Netscape cookies.txt or JSON cookie list into a simple name->value dict without logging values."""
    if not cookies_file:
        return {}
    path = Path(cookies_file).expanduser()
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    if raw.startswith(("[", "{")):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            if isinstance(parsed.get("cookies"), list):
                parsed = parsed["cookies"]
            else:
                return {str(k): str(v) for k, v in parsed.items() if k and v is not None}
        if isinstance(parsed, list):
            out: dict[str, str] = {}
            for item in parsed:
                if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                    out[str(item["name"])] = str(item["value"])
            return out

    jar = MozillaCookieJar(str(path))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
        return {c.name: str(c.value or "") for c in jar if c.name}
    except Exception:
        out = {}
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and parts[5]:
                out[parts[5]] = parts[6]
        return out


def _effective_proxy(url: str, proxy: str | None) -> tuple[bool, str]:
    """Return (force_direct, proxy_url)."""
    if proxy is not None:
        cleaned = proxy.strip()
        return (cleaned == ""), cleaned
    if is_no_proxy_host(url):
        return True, ""
    env_proxy = (os.environ.get("KMM_PROXY") or "").strip()
    if env_proxy:
        return False, env_proxy
    return False, ""


def _resolve_imp_profile(impersonate: bool | str) -> str | None:
    if not impersonate:
        return None
    if isinstance(impersonate, str):
        cleaned = impersonate.strip()
        if cleaned and cleaned.lower() not in {"true", "1", "yes"}:
            return cleaned
    return "chrome"


def _send_http(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    timeout: int = 20,
    allow_redirects: bool = True,
    impersonate: bool | str = False,
    cookies_file: str | None = None,
    proxy: str | None = None,
    json_body: dict[str, Any] | None = None,
) -> tuple[int, str, str]:
    """Execute HTTP request via curl_cffi (when impersonating) or requests.Session."""
    cookies = load_cookies_dict(cookies_file)
    force_direct, resolved_proxy = _effective_proxy(url, proxy)
    imp_profile = _resolve_imp_profile(impersonate)

    if imp_profile:
        try:
            from curl_cffi import requests as cffi_requests  # type: ignore

            kwargs: dict[str, Any] = {
                "headers": headers,
                "timeout": timeout,
                "allow_redirects": allow_redirects,
                "impersonate": imp_profile,
            }
            if json_body is not None:
                kwargs["json"] = json_body
            if cookies:
                kwargs["cookies"] = cookies
            if force_direct:
                kwargs["proxies"] = {"http": "", "https": ""}
            elif resolved_proxy:
                kwargs["proxies"] = {"http": resolved_proxy, "https": resolved_proxy}
            cffi_fn = getattr(cffi_requests, method.lower())
            resp = cffi_fn(url, **kwargs)
            resp.raise_for_status()
            text = decode_response_text(resp.content, getattr(resp, "encoding", None), "utf-8")
            return int(resp.status_code), str(getattr(resp, "url", url) or url), text
        except ImportError:
            pass

    session = requests.Session()
    try:
        if force_direct:
            session.trust_env = False
            proxies = None
        elif resolved_proxy:
            proxies = {"http": resolved_proxy, "https": resolved_proxy}
        else:
            proxies = None
        req_kwargs: dict[str, Any] = {
            "headers": headers,
            "timeout": timeout,
            "allow_redirects": allow_redirects,
            "cookies": cookies or None,
            "proxies": proxies,
        }
        if json_body is not None:
            req_kwargs["json"] = json_body
        resp = session.request(method.upper(), url, **req_kwargs)
        resp.raise_for_status()
        text = decode_response_text(
            resp.content,
            getattr(resp, "encoding", None),
            getattr(resp, "apparent_encoding", None),
        )
        return int(resp.status_code), str(resp.url or url), text
    finally:
        session.close()


def http_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    allow_redirects: bool = True,
    impersonate: bool | str = False,
    cookies_file: str | None = None,
    proxy: str | None = None,
) -> tuple[int, str, str]:
    """Fetch URL and return (status_code, final_url, decoded_text)."""
    merged_headers = dict(DEFAULT_HEADERS)
    if headers:
        merged_headers.update(headers)
    return _send_http(
        "GET",
        url,
        headers=merged_headers,
        timeout=timeout,
        allow_redirects=allow_redirects,
        impersonate=impersonate,
        cookies_file=cookies_file,
        proxy=proxy,
    )


def http_get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    impersonate: bool | str = False,
    cookies_file: str | None = None,
    proxy: str | None = None,
) -> Any:
    """Fetch JSON over HTTP(S) with SOCKS5 and NO_PROXY support."""
    req_headers = dict(API_HEADERS)
    if headers:
        req_headers.update(headers)
    _code, _final_url, text = http_get(
        url,
        headers=req_headers,
        timeout=timeout,
        impersonate=impersonate,
        cookies_file=cookies_file,
        proxy=proxy,
    )
    return json.loads(text)


def http_post_json(
    url: str,
    *,
    json_body: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    impersonate: bool | str = False,
    cookies_file: str | None = None,
    proxy: str | None = None,
) -> Any:
    """POST JSON payload and return decoded JSON."""
    req_headers = dict(API_HEADERS)
    req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    _code, _final_url, text = _send_http(
        "POST",
        url,
        headers=req_headers,
        timeout=timeout,
        impersonate=impersonate,
        cookies_file=cookies_file,
        proxy=proxy,
        json_body=json_body,
    )
    return json.loads(text)


def extract_markdown_links(markdown_text: str, limit: int = 30) -> list[dict[str, str]]:
    """Extract Markdown and raw URL outbound links."""
    seen: set[str] = set()
    links: list[dict[str, str]] = []
    for match in re.finditer(r"\[([^\]]{1,160})\]\((https?://[^)\s<>\"']+)\)", markdown_text or ""):
        url = match.group(2).strip().rstrip(".,;:")
        if url not in seen:
            seen.add(url)
            links.append({"url": url, "text": match.group(1).strip()[:120]})
            if len(links) >= limit:
                return links
    for match in re.finditer(r"https?://[^\s<>()\"'\]]+", markdown_text or ""):
        url = match.group(0).strip().rstrip(".,;:")
        if url not in seen:
            seen.add(url)
            links.append({"url": url, "text": ""})
            if len(links) >= limit:
                return links
    return links
