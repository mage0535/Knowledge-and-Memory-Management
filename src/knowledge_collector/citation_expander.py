"""Outbound reference & citation extraction and deadline-bounded depth-1 expansion."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import urljoin, urlparse

from .channels._http import validate_public_url

MARKDOWN_LINK_RE = re.compile(r"\[([^\]]{1,160})\]\((https?://[^)\s<>\"']+)\)")
RAW_URL_RE = re.compile(r"https?://[^\s<>()\"'\]]+")
IGNORE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp", ".css", ".js", ".mjs", ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".mp3", ".wav", ".m4a", ".webm", ".zip", ".tar", ".gz"}
NOISE_DOMAINS = {"doubleclick.net", "googletagmanager.com", "google-analytics.com", "googlesyndication.com", "facebook.com", "connect.facebook.net", "platform.twitter.com", "static.ads-twitter.com", "t.co", "bit.ly", "beian.miit.gov.cn", "icp.chinaz.com"}
NOISE_PATH_KEYWORDS = ("/login", "/signin", "/signup", "/register", "/auth", "/share", "/sharer", "/intent/tweet", "/privacy", "/terms", "/cookie", "/favicon", "/ads/", "/analytics", "/tracking")
HIGH_SIGNAL_DOMAINS = ("arxiv.org", "github.com", "huggingface.co", "doi.org", "docs.", "developer.", "wikipedia.org", "openai.com", "anthropic.com", "pytorch.org", "python.org", "nature.com", "acm.org", "ieee.org")


def _canonical_url(url: str, base_url: str = "") -> str:
    raw = (url or "").strip().rstrip(".,;:")
    if not raw or raw.startswith(("javascript:", "mailto:", "data:", "#")):
        return ""
    if base_url and not raw.startswith(("http://", "https://")):
        raw = urljoin(base_url, raw)
    p = urlparse(raw)
    return p._replace(fragment="").geturl() if p.scheme in {"http", "https"} and p.netloc else ""


def _is_noise_url(url: str, source_url: str = "") -> bool:
    try:
        validate_public_url(url, check_dns=False)
    except ValueError:
        return True
    p = urlparse(url)
    host = p.netloc.lower()
    if any(host == d or host.endswith(f".{d}") for d in NOISE_DOMAINS) or Path(p.path).suffix.lower() in IGNORE_EXTENSIONS or any(t in p.path.lower() for t in NOISE_PATH_KEYWORDS):
        return True
    if source_url and (s := urlparse(source_url)).netloc == p.netloc and s.path.rstrip("/") == p.path.rstrip("/"):
        return True
    return False


def _score_candidate(url: str, anchor: str, source_url: str) -> float:
    p = urlparse(url)
    host = p.netloc.lower()
    score = 1.0 + (3.0 if any(sig in host for sig in HIGH_SIGNAL_DOMAINS) else 0.0)
    score += 1.0 if (anchor and len(anchor.strip()) >= 4 and not anchor.strip().startswith("http")) else 0.0
    score += 0.8 if (source_url and urlparse(source_url).netloc.lower() != host) else 0.0
    score += 1.0 if p.path.lower().endswith(".pdf") else 0.0
    segs = [s for s in p.path.split("/") if s]
    score -= 0.7 if not segs else 0.0
    if host in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} and len(segs) <= 1:
        score -= 1.5
    return round(score, 2)


def extract_candidate_citations(content: str, *, raw_links: list[dict[str, str]] | None = None, source_url: str = "", max_refs: int = 5) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}

    def consider(raw_url: str, anchor: str = "") -> None:
        url = _canonical_url(raw_url, base_url=source_url)
        if not url or _is_noise_url(url, source_url=source_url):
            return
        score = _score_candidate(url, anchor, source_url)
        if (prev := seen.get(url)) is None or score > prev["score"]:
            seen[url] = {"url": url, "anchor": (anchor or "").strip()[:120], "domain": urlparse(url).netloc.lower(), "score": score}

    for item in raw_links or ():
        if isinstance(item, dict):
            consider(item.get("url", ""), item.get("text", ""))
        elif isinstance(item, str):
            consider(item, "")
    for m in MARKDOWN_LINK_RE.finditer(content or ""):
        consider(m.group(2), m.group(1))
    for m in RAW_URL_RE.finditer(content or ""):
        consider(m.group(0), "")
    return sorted(seen.values(), key=lambda x: (-x["score"], x["url"]))[: max(0, max_refs)]


def _failed_ref(cand: dict[str, Any], error: str) -> dict[str, Any]:
    return {"url": cand.get("url", ""), "anchor": cand.get("anchor", ""), "domain": cand.get("domain", ""), "title": cand.get("anchor") or cand.get("url", ""), "summary": "", "excerpt": "", "extractor": "failed", "ok": False, "error": error[:180]}


def _fetch_single_citation(candidate: dict[str, Any], *, max_chars_per_ref: int = 2500) -> dict[str, Any]:
    from .web import fetch_url_material
    url = candidate["url"]
    try:
        validate_public_url(url, check_dns=False)
        mat = fetch_url_material(url, strategy="auto", budget_seconds=12.0)
        body = (mat.get("content") or "").strip()
        summary_lines = []
        for raw_ln in body.splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith(("# ", "Author:", "Source:")):
                continue
            ln = re.sub(r"^(?:https?://\S+\s*)+", "", ln).strip()
            if ln:
                summary_lines.append(ln)
        summary_text = (" ".join(summary_lines) or body)[:500].replace("\n", " ").strip()
        return {"url": url, "anchor": candidate.get("anchor", ""), "domain": candidate.get("domain", ""), "title": (mat.get("title") or candidate.get("anchor") or url)[:180], "summary": summary_text, "excerpt": body[:max_chars_per_ref], "extractor": mat.get("extractor", "auto"), "ok": bool(body and body != url)}
    except Exception as exc:
        return _failed_ref(candidate, str(exc))


def expand_citations(candidates: list[dict[str, Any]], *, max_refs: int = 5, max_chars_per_ref: int = 2500, max_workers: int = 4, budget_seconds: float = 20.0, fetcher: Any = None) -> list[dict[str, Any]]:
    if not (selected := list(candidates)[: max(0, min(max_refs, 10))]):
        return []
    fetch_fn = fetcher or (lambda c: _fetch_single_citation(c, max_chars_per_ref=max_chars_per_ref))
    results: list[dict[str, Any] | None] = [None] * len(selected)
    pool, deadline = ThreadPoolExecutor(max_workers=min(max_workers, len(selected))), time.monotonic() + max(1.0, budget_seconds)
    try:
        fmap = {pool.submit(fetch_fn, c): idx for idx, c in enumerate(selected)}
        try:
            for fut in as_completed(fmap, timeout=max(0.5, deadline - time.monotonic())):
                try:
                    results[fmap[fut]] = fut.result()
                except Exception as exc:
                    results[fmap[fut]] = _failed_ref(selected[fmap[fut]], str(exc))
        except TimeoutError:
            pass
        return [results[i] if results[i] is not None else _failed_ref(c, "citation expansion timed out") for i, c in enumerate(selected)]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
