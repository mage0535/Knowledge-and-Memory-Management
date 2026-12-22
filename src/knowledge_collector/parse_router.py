"""Multi-engine document parsing router with scoring, OCR support, and safe caching.

Engine registry pattern: each engine self-registers with capability descriptors.
File-hash caching caches only successful parses so transient errors never poison future runs.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Any


ENGINE_REGISTRY: dict[str, dict[str, Any]] = {}
CACHE_DIR = Path(os.environ.get("KMM_PARSE_CACHE_DIR", str(Path.home() / ".cache" / "kmm-parsers")))


def register_engine(name: str, capabilities: dict[str, Any], parser_fn) -> None:
    ENGINE_REGISTRY[name] = {"capabilities": capabilities, "parser": parser_fn}


def get_engine(name: str):
    entry = ENGINE_REGISTRY.get(name)
    return entry["parser"] if entry else None


def _cache_path(source_path: str, engine: str) -> Path:
    file_hash = _file_sha256(source_path)
    return CACHE_DIR / f"{engine}-{file_hash}.json"


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _cached_or_parse(source_path: str, engine: str, parser_fn) -> dict[str, Any]:
    cache_path = _cache_path(source_path, engine)
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if cached.get("ok"):
                cached["cache_hit"] = True
                return cached
        except (json.JSONDecodeError, OSError):
            pass
    result = parser_fn(source_path)
    if result.get("ok"):
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return result


def score_engine_for_file(file_path: str, engine_name: str) -> float:
    ext = Path(file_path).suffix.lower()
    caps = ENGINE_REGISTRY.get(engine_name, {}).get("capabilities", {})
    score = 0.5
    if ext in caps.get("formats", []):
        score += 0.3
    if caps.get("table_preservation") and ext in (".pdf", ".docx", ".xlsx"):
        score += 0.1
    if caps.get("ocr_support") and ext in (".pdf", ".png", ".jpg", ".jpeg", ".tiff", ".bmp", ".webp"):
        score += 0.1
    return min(score, 1.0)


def select_engines(file_path: str) -> list[str]:
    ext = Path(file_path).suffix.lower()
    text_formats = {".md", ".txt", ".markdown", ".json", ".csv", ".xml", ".html", ".htm", ".yaml", ".yml"}
    if ext in text_formats:
        candidates = ["markitdown", "plaintext"]
    elif ext in {".pdf", ".png", ".jpg", ".jpeg", ".tiff", ".bmp", ".webp"}:
        candidates = ["docling", "markitdown", "pymupdf", "pdftotext", "plaintext"]
    elif ext in {".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls"}:
        candidates = ["docling", "markitdown", "plaintext"]
    else:
        candidates = ["markitdown", "plaintext"]

    available = [c for c in candidates if c in ENGINE_REGISTRY]
    order_hint = {name: idx for idx, name in enumerate(candidates)}
    available.sort(key=lambda name: (-score_engine_for_file(file_path, name), order_hint.get(name, 99)))
    return available


def parse_with_routing(file_path: str) -> dict[str, Any]:
    ext = Path(file_path).suffix.lower()
    source_path = os.path.abspath(os.path.expanduser(file_path))
    if not os.path.isfile(source_path):
        return {"ok": False, "engine": "none", "error": f"file not found: {file_path}"}

    engines = select_engines(file_path)
    attempts: list[dict[str, Any]] = []

    for engine_name in engines:
        parser_fn = get_engine(engine_name)
        if not parser_fn:
            continue
        try:
            result = _cached_or_parse(source_path, engine_name, parser_fn)
            result["engine"] = engine_name
            result["cache_hit"] = bool(result.get("cache_hit", False))
            attempts.append({k: v for k, v in result.items() if k != "text"})
            if result.get("ok"):
                return result
        except Exception as exc:
            attempts.append({"engine": engine_name, "ok": False, "error": str(exc)})

    return {
        "ok": False,
        "engine": "none",
        "error": "all engines failed",
        "attempts": attempts,
        "ext": ext,
    }


def batch_parse(paths: list[str], workers: int = 4) -> list[dict[str, Any]]:
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(parse_with_routing, p) for p in paths]
        return [future.result() for future in futures]


def _engine_docling(source_path: str) -> dict[str, Any]:
    try:
        from docling.document_converter import DocumentConverter
    except ImportError:
        return {"ok": False, "error": "docling not installed"}

    try:
        converter = DocumentConverter()
        converted = converter.convert(source_path)
        text = converted.document.export_to_markdown() if hasattr(converted, "document") else str(converted)
        return {"ok": bool(text and text.strip()), "text": (text or "").strip()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _engine_markitdown(source_path: str) -> dict[str, Any]:
    try:
        from markitdown import MarkItDown

        md = MarkItDown()
        result = md.convert(source_path)
        text = result.text_content if hasattr(result, "text_content") else str(result)
        return {"ok": bool(text and text.strip()), "text": (text or "").strip()}
    except ImportError:
        return {"ok": False, "error": "markitdown not installed"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _engine_pymupdf(source_path: str) -> dict[str, Any]:
    if Path(source_path).suffix.lower() != ".pdf":
        return {"ok": False, "error": "pymupdf supports .pdf only"}
    try:
        import fitz
    except ImportError:
        return {"ok": False, "error": "pymupdf not installed"}

    try:
        doc = fitz.open(source_path)
        pages = [page.get_text("text").strip() for page in doc]
        text = "\n\n".join(p for p in pages if p).strip()
        return {"ok": bool(text), "text": text}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _engine_plaintext(source_path: str) -> dict[str, Any]:
    ext = Path(source_path).suffix.lower()
    text_formats = {".txt", ".md", ".markdown", ".json", ".csv", ".xml", ".html", ".htm", ".yaml", ".yml"}
    if ext not in text_formats:
        return {"ok": False, "error": f"unsupported format: {ext}"}
    text = Path(source_path).read_text(encoding="utf-8", errors="replace")
    return {"ok": bool(text.strip()), "text": text.strip()}


def _engine_pdftotext(source_path: str) -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["pdftotext", "-layout", source_path, "-"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr.strip() or "pdftotext failed"}
        text = result.stdout.strip()
        return {"ok": bool(text), "text": text}
    except FileNotFoundError:
        return {"ok": False, "error": "pdftotext not installed"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "pdftotext timed out"}


register_engine(
    "docling",
    {"formats": [".pdf", ".docx", ".pptx", ".xlsx", ".html", ".png", ".jpg", ".jpeg", ".tiff"], "table_preservation": True, "ocr_support": True},
    _engine_docling,
)
register_engine(
    "markitdown",
    {"formats": [".pdf", ".docx", ".pptx", ".xlsx", ".html", ".csv", ".json", ".xml", ".md", ".txt"], "table_preservation": True, "ocr_support": False},
    _engine_markitdown,
)
register_engine(
    "pymupdf",
    {"formats": [".pdf"], "table_preservation": False, "ocr_support": False},
    _engine_pymupdf,
)
register_engine(
    "pdftotext",
    {"formats": [".pdf"], "table_preservation": False, "ocr_support": False},
    _engine_pdftotext,
)
register_engine(
    "plaintext",
    {"formats": [".txt", ".md", ".markdown", ".json", ".csv", ".xml", ".html", ".htm", ".yaml", ".yml"], "table_preservation": False, "ocr_support": False},
    _engine_plaintext,
)
