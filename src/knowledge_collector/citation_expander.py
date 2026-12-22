"""Outbound reference & citation extraction and depth-1 expansion."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import re
from typing import Any
from urllib.parse import urljoin, urlparse


MARKDOWN_LINK_RE = re.compile(r"\[([^\]]{1,160})\]\((https?://[^)\s<>\"']+)\)")
RAW_URL_RE = re.compile(r"https?://[^\s<>()\"'\]]+")

IGNORE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".css", ".js", ".mjs", ".woff", ".woff2", ".ttf", ".eot",
    ".mp4", ".mp3", ".wav", ".m4a", ".webm", ".zip", ".tar", ".gz",
}

NOISE_DOMAINS = {
    "doubleclick.net",
    "googletagmanager.com",
    "google-analytics.com",
    "googlesyndication.com",
    "facebook.com",
    "connect.facebook.net",
    "platform.twitter.com",
    "static.ads-twitter.com",
    "t.co",
    "bit.ly",
    "beian.miit.gov.cn",
    "icp.chinaz.com",
}

NOISE_PATH_KEYWORDS = (
    "/login", "/signin", "/signup", "/register", "/auth",
    "/share", "/sharer", "/intent/tweet", "/privacy", "/terms",
    "/cookie", "/favicon", "/ads/", "/analytics", "/tracking",
)

HIGH_SIGNAL_DOMAINS = (
    "arxiv.org",
    "github.com",
    "huggingface.co",
    "doi.org",
    "docs.",
    "developer.",
    "wikipedia.org",
    "openai.com",
    "anthropic.com",
    "pytorch.org",
    "python.org",
    "nature.com",
    "acm.org",
    "ieee.org",
)


def _canonical_url(url: str, base_url: str = "") -> str:
    raw = (url or "").strip().rstrip(".,;:")
    if not raw or raw.startswith(("javascript:", "mailto:", "data:", "#")):
        return ""
    if base_url and not raw.startswith(("http://", "https://")):
        raw = urljoin(base_url, raw)
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    clean = parsed._replace(fragment="").geturl()
    return clean


def _is_noise_url(url: str, source_url: str = "") -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if any(host == d or host.endswith(f".{d}") for d in NOISE_DOMAINS):
        return True
    suffix = Path(parsed.path).suffix.lower()
    if suffix in IGNORE_EXTENSIONS:
        return True
    path_l = parsed.path.lower()
    if any(tok in path_l for tok in NOISE_PATH_KEYWORDS):
        return True
    if source_url:
        src = urlparse(source_url)
        if src.netloc == parsed.netloc and src.path.rstrip("/") == parsed.path.rstrip("/"):
            return True
    return False


def _score_candidate(url: str, anchor: str, source_url: str) -> float:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    score = 1.0
    if any(sig in host for sig in HIGH_SIGNAL_DOMAINS):
        score += 3.0
    if anchor and len(anchor.strip()) >= 4 and not anchor.strip().startswith("http"):
        score += 1.0
    if source_url and urlparse(source_url).netloc.lower() != host:
        score += 0.8
    if parsed.path.lower().endswith(".pdf"):
        score += 1.0
    if len(parsed.path.strip("/")) == 0:
        score -= 0.7
    return round(score, 2)


def extract_candidate_citations(
    content: str,
    *,
    raw_links: list[dict[str, str]] | None = None,
    source_url: str = "",
    max_refs: int = 5,
) -> list[dict[str, Any]]:
    """Extract, filter, and rank outbound citation URLs from extracted content and HTML links."""
    seen: dict[str, dict[str, Any]] = {}

    def consider(raw_url: str, anchor: str = "") -> None:
        url = _canonical_url(raw_url, base_url=source_url)
        if not url or _is_noise_url(url, source_url=source_url):
            return
        score = _score_candidate(url, anchor, source_url)
        prev = seen.get(url)
        if prev is None or score > prev["score"]:
            seen[url] = {
                "url": url,
                "anchor": (anchor or "").strip()[:120],
                "domain": urlparse(url).netloc.lower(),
                "score": score,
            }

    for item in raw_links or ():
        if isinstance(item, dict):
            consider(item.get("url", ""), item.get("text", ""))
        elif isinstance(item, str):
            consider(item, "")

    text = content or ""
    for match in MARKDOWN_LINK_RE.finditer(text):
        consider(match.group(2), match.group(1))
    for match in RAW_URL_RE.finditer(text):
        consider(match.group(0), "")

    ranked = sorted(seen.values(), key=lambda x: (-x["score"], x["url"]))
    return ranked[: max(0, max_refs)]


def _fetch_single_citation(
    candidate: dict[str, Any],
    *,
    max_chars_per_ref: int = 2500,
) -> dict[str, Any]:
    from .web import fetch_url_material

    url = candidate["url"]
    try:
        material = fetch_url_material(url, strategy="simple_page")
        body = (material.get("content") or "").strip()
        summary = body[:500].replace("\n", " ").strip()
        return {
            "url": url,
            "anchor": candidate.get("anchor", ""),
            "domain": candidate.get("domain", ""),
            "title": (material.get("title") or candidate.get("anchor") or url)[:180],
            "summary": summary,
            "excerpt": body[:max_chars_per_ref],
            "extractor": material.get("extractor", "simple_page"),
            "ok": bool(body and body != url),
        }
    except Exception as exc:
        return {
            "url": url,
            "anchor": candidate.get("anchor", ""),
            "domain": candidate.get("domain", ""),
            "title": candidate.get("anchor") or url,
            "summary": "",
            "excerpt": "",
            "extractor": "failed",
            "ok": False,
            "error": str(exc)[:180],
        }


def expand_citations(
    candidates: list[dict[str, Any]],
    *,
    max_refs: int = 5,
    max_chars_per_ref: int = 2500,
    max_workers: int = 4,
    fetcher: Any = None,
) -> list[dict[str, Any]]:
    """Depth-1 parallel expansion of top candidate reference URLs."""
    selected = list(candidates)[: max(0, max_refs)]
    if not selected:
        return []

    fetch_fn = fetcher or (lambda cand: _fetch_single_citation(cand, max_chars_per_ref=max_chars_per_ref))
    results: list[dict[str, Any] | None] = [None] * len(selected)
    with ThreadPoolExecutor(max_workers=min(max_workers, len(selected))) as pool:
        future_to_idx = {pool.submit(fetch_fn, cand): idx for idx, cand in enumerate(selected)}
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                results[idx] = future.result()
            except Exception as exc:
                cand = selected[idx]
                results[idx] = {
                    "url": cand.get("url", ""),
                    "anchor": cand.get("anchor", ""),
                    "domain": cand.get("domain", ""),
                    "title": cand.get("anchor") or cand.get("url", ""),
                    "summary": "",
                    "excerpt": "",
                    "ok": False,
                    "error": str(exc)[:180],
                }
    return [r for r in results if r is not None]
