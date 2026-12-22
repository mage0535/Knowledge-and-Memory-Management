"""Multi-engine document parsing router with capability scoring and atomic success-only caching."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Any

from runtime_support import atomic_write_text

ENGINE_REGISTRY: dict[str, dict[str, Any]] = {}
CACHE_DIR = Path(os.environ.get("KMM_PARSE_CACHE_DIR", str(Path.home() / ".cache" / "kmm-parsers")))
_TEXT_EXTS = {".md", ".txt", ".markdown", ".json", ".csv", ".xml", ".html", ".htm", ".yaml", ".yml"}


def register_engine(name: str, capabilities: dict[str, Any], parser_fn) -> None:
    ENGINE_REGISTRY[name] = {"capabilities": capabilities, "parser": parser_fn}


def get_engine(name: str):
    return (ENGINE_REGISTRY.get(name) or {}).get("parser")


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _cached_or_parse(source_path: str, engine: str, parser_fn) -> dict[str, Any]:
    cp = CACHE_DIR / f"{engine}-{_file_sha256(source_path)}.json"
    if cp.exists():
        try:
            if (cached := json.loads(cp.read_text(encoding="utf-8"))).get("ok"):
                return {**cached, "cache_hit": True}
        except (json.JSONDecodeError, OSError):
            pass
    res = parser_fn(source_path)
    if res.get("ok"):
        atomic_write_text(cp, json.dumps(res, ensure_ascii=False))
    return res


def score_engine_for_file(file_path: str, engine_name: str) -> float:
    ext = Path(file_path).suffix.lower()
    caps = ENGINE_REGISTRY.get(engine_name, {}).get("capabilities", {})
    score = 0.5 + (0.3 if ext in caps.get("formats", []) else 0.0)
    score += 0.1 if caps.get("table_preservation") and ext in (".pdf", ".docx", ".xlsx") else 0.0
    score += 0.1 if caps.get("ocr_support") and ext in (".pdf", ".png", ".jpg", ".jpeg", ".tiff", ".bmp", ".webp") else 0.0
    return min(score, 1.0)


def select_engines(file_path: str) -> list[str]:
    ext = Path(file_path).suffix.lower()
    cands = ["markitdown", "plaintext"] if ext in _TEXT_EXTS else (
        ["docling", "markitdown", "pymupdf", "pdftotext", "plaintext"] if ext in {".pdf", ".png", ".jpg", ".jpeg", ".tiff", ".bmp", ".webp"}
        else (["docling", "markitdown", "plaintext"] if ext in {".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls"} else ["markitdown", "plaintext"])
    )
    order = {n: i for i, n in enumerate(cands)}
    return sorted((c for c in cands if c in ENGINE_REGISTRY), key=lambda n: (-score_engine_for_file(file_path, n), order.get(n, 99)))


def parse_with_routing(file_path: str) -> dict[str, Any]:
    src = os.path.abspath(os.path.expanduser(file_path))
    if not os.path.isfile(src):
        return {"ok": False, "engine": "none", "error": f"file not found: {file_path}"}
    attempts = []
    for name in select_engines(file_path):
        if not (fn := get_engine(name)):
            continue
        try:
            res = {**_cached_or_parse(src, name, fn), "engine": name}
            res["cache_hit"] = bool(res.get("cache_hit", False))
            attempts.append({k: v for k, v in res.items() if k != "text"})
            if res.get("ok"):
                return res
        except Exception as exc:
            attempts.append({"engine": name, "ok": False, "error": str(exc)})
    return {"ok": False, "engine": "none", "error": "all engines failed", "attempts": attempts, "ext": Path(file_path).suffix.lower()}


def batch_parse(paths: list[str], workers: int = 4) -> list[dict[str, Any]]:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(parse_with_routing, paths))


def _engine_docling(src: str) -> dict[str, Any]:
    try:
        from docling.document_converter import DocumentConverter
        conv = DocumentConverter().convert(src)
        txt = (conv.document.export_to_markdown() if hasattr(conv, "document") else str(conv)) or ""
        return {"ok": bool(txt.strip()), "text": txt.strip()}
    except ImportError:
        return {"ok": False, "error": "docling not installed"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _engine_markitdown(src: str) -> dict[str, Any]:
    try:
        from markitdown import MarkItDown
        res = MarkItDown().convert(src)
        txt = (res.text_content if hasattr(res, "text_content") else str(res)) or ""
        return {"ok": bool(txt.strip()), "text": txt.strip()}
    except ImportError:
        return {"ok": False, "error": "markitdown not installed"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _engine_pymupdf(src: str) -> dict[str, Any]:
    if Path(src).suffix.lower() != ".pdf":
        return {"ok": False, "error": "pymupdf supports .pdf only"}
    try:
        import fitz
        txt = "\n\n".join(p for page in fitz.open(src) if (p := page.get_text("text").strip())).strip()
        return {"ok": bool(txt), "text": txt}
    except ImportError:
        return {"ok": False, "error": "pymupdf not installed"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _engine_plaintext(src: str) -> dict[str, Any]:
    if (ext := Path(src).suffix.lower()) not in _TEXT_EXTS:
        return {"ok": False, "error": f"unsupported format: {ext}"}
    txt = Path(src).read_text(encoding="utf-8", errors="replace").strip()
    return {"ok": bool(txt), "text": txt}


def _engine_pdftotext(src: str) -> dict[str, Any]:
    try:
        res = subprocess.run(["pdftotext", "-layout", src, "-"], capture_output=True, text=True, timeout=60)
        return {"ok": bool(res.stdout.strip()), "text": res.stdout.strip()} if res.returncode == 0 else {"ok": False, "error": res.stderr.strip() or "pdftotext failed"}
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": str(exc)}


register_engine("docling", {"formats": [".pdf", ".docx", ".pptx", ".xlsx", ".html", ".png", ".jpg", ".jpeg", ".tiff"], "table_preservation": True, "ocr_support": True}, _engine_docling)
register_engine("markitdown", {"formats": [".pdf", ".docx", ".pptx", ".xlsx", ".html", ".csv", ".json", ".xml", ".md", ".txt"], "table_preservation": True, "ocr_support": False}, _engine_markitdown)
register_engine("pymupdf", {"formats": [".pdf"], "table_preservation": False, "ocr_support": False}, _engine_pymupdf)
register_engine("pdftotext", {"formats": [".pdf"], "table_preservation": False, "ocr_support": False}, _engine_pdftotext)
register_engine("plaintext", {"formats": sorted(_TEXT_EXTS), "table_preservation": False, "ocr_support": False}, _engine_plaintext)
