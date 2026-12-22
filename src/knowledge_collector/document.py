"""Document collection and multi-engine conversion with HTTP local-path guardrails."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from runtime_support import CollectionResult, atomic_write_text, validate_local_path_for_context
from .note_generator import generate_note
from .parse_router import parse_with_routing
from .refinement import refine_pdf

SUPPORTED_FORMATS = {
    ".pdf": "Adobe PDF", ".docx": "Word document", ".pptx": "PowerPoint presentation",
    ".xlsx": "Excel workbook", ".xls": "Excel 97 workbook", ".html": "HTML page", ".htm": "HTML page",
    ".csv": "CSV table", ".json": "JSON data", ".xml": "XML data", ".txt": "Plain text", ".md": "Markdown",
    ".epub": "EPUB ebook", ".zip": "ZIP archive", ".jpg": "JPEG image", ".jpeg": "JPEG image",
    ".png": "PNG image", ".gif": "GIF image", ".bmp": "BMP image", ".webp": "WebP image",
    ".msg": "Outlook mail", ".eml": "Email message",
}
SUPPORTED_EXTENSIONS = set(SUPPORTED_FORMATS)


class DocumentConversionError(RuntimeError):
    pass


class DocumentResult:
    def __init__(self, *, text_content: str, source_path: str, source_format: str, title: str = "", metadata: dict[str, Any] | None = None) -> None:
        self.text_content, self.source_path, self.source_format = text_content, source_path, source_format
        self.title, self.metadata = title or Path(source_path).stem, metadata or {}

    @property
    def char_count(self) -> int:
        return len(self.text_content)

    @property
    def line_count(self) -> int:
        return self.text_content.count("\n") + 1


class DocumentConverter:
    def __init__(self) -> None:
        self._engine, self._stats = None, {"total": 0, "ok": 0, "fail": 0}

    @staticmethod
    def is_supported(path: str) -> bool:
        return Path(path).suffix.lower() in SUPPORTED_EXTENSIONS

    @staticmethod
    def get_format(path: str) -> str:
        return SUPPORTED_FORMATS.get(Path(path).suffix.lower(), "Unknown")

    def _load_engine(self):
        if self._engine is None:
            try:
                from markitdown import MarkItDown
            except ImportError as exc:
                raise DocumentConversionError("markitdown is not installed. Run: pip install 'markitdown[all]'") from exc
            self._engine = MarkItDown()
        return self._engine

    def convert(self, path: str) -> DocumentResult:
        self._stats["total"] += 1
        src = str(validate_local_path_for_context(path))
        if not os.path.isfile(src):
            self._stats["fail"] += 1
            raise FileNotFoundError(src)
        if not self.is_supported(src):
            self._stats["fail"] += 1
            raise DocumentConversionError(f"unsupported format: {src}")
        try:
            res = self._load_engine().convert(src)
        except Exception as exc:
            self._stats["fail"] += 1
            raise DocumentConversionError(str(exc)) from exc
        self._stats["ok"] += 1
        return DocumentResult(text_content=res.text_content, source_path=src, source_format=self.get_format(src), metadata={"engine": "markitdown"})

    def batch_convert(self, paths: list[str], show_progress: bool = False) -> list[DocumentResult | None]:
        out: list[DocumentResult | None] = []
        for idx, p in enumerate(paths, 1):
            try:
                c = self.convert(p)
                if show_progress:
                    print(f"[{idx}/{len(paths)}] {Path(p).name} OK {c.char_count} chars")
                out.append(c)
            except Exception as exc:
                if show_progress:
                    print(f"[{idx}/{len(paths)}] {Path(p).name} FAIL {exc}")
                out.append(None)
        return out

    def stats(self) -> dict[str, int]:
        return dict(self._stats)


class DocumentCollector:
    def __init__(self, converter: DocumentConverter | None = None) -> None:
        self.converter = converter or DocumentConverter()

    @staticmethod
    def discover_files(paths: list[str], recursive: bool = True, max_size_mb: float = 200.0) -> list[str]:
        limit, found = max_size_mb * 1024 * 1024, []
        for entry in paths:
            c = Path(entry).expanduser().resolve()
            items = [c] if c.is_file() else (list(c.rglob("*") if recursive else c.iterdir()) if c.is_dir() else [])
            found.extend(str(i) for i in items if i.is_file() and DocumentConverter.is_supported(str(i)) and i.stat().st_size <= limit)
        return sorted(found)

    def collect(self, path: str, output_dir: str | None = None) -> DocumentResult:
        src = str(validate_local_path_for_context(path))
        if not os.path.isfile(src):
            raise FileNotFoundError(src)
        routed = parse_with_routing(src)
        if routed.get("ok") and routed.get("text"):
            res = DocumentResult(text_content=routed["text"], source_path=src, source_format=DocumentConverter.get_format(src), metadata={"engine": routed.get("engine", "parse_router"), "cache_hit": bool(routed.get("cache_hit"))})
        else:
            res = self.converter.convert(src)
        if output_dir:
            atomic_write_text(Path(output_dir) / f"{Path(src).stem}.md", res.text_content)
        return res

    def batch_collect(self, paths: list[str], output_dir: str | None = None, show_progress: bool = False) -> list[DocumentResult | None]:
        results = self.converter.batch_convert(paths, show_progress=show_progress)
        if output_dir:
            for i in results:
                if i is not None:
                    atomic_write_text(Path(output_dir) / f"{Path(i.source_path).stem}.md", i.text_content)
        return results


def collect_document(path: str) -> CollectionResult:
    res = DocumentCollector().collect(path)
    meta = {"source_format": res.source_format, **res.metadata}
    note = generate_note({"title": res.title, "content": res.text_content, "source_type": "document", "source_ref": res.source_path, "metadata": meta}, template="document")
    return CollectionResult(source_type="document", title=res.title, content_preview=res.text_content[:500], note_path=note["note_path"], gbrain_slug=note["note_id"], metadata={"path": res.source_path, **meta})


def collect_book(path: str) -> dict:
    return refine_pdf(path)


def cli() -> int:
    import argparse
    p = argparse.ArgumentParser(description="Convert documents into Markdown-friendly text for KMM.")
    p.add_argument("files", nargs="*")
    p.add_argument("--batch", nargs="+", metavar="PATH")
    p.add_argument("-o", "--out")
    p.add_argument("--format", action="store_true")
    p.add_argument("--progress", action="store_true")
    a = p.parse_args()
    if a.format:
        for ext, desc in sorted(SUPPORTED_FORMATS.items()):
            print(f"{ext:8s} {desc}")
        return 0
    if not (targets := DocumentCollector.discover_files(a.batch or a.files)):
        p.print_help()
        return 1
    return 0 if all(i is not None for i in DocumentCollector().batch_collect(targets, output_dir=a.out, show_progress=a.progress)) else 1


if __name__ == "__main__":
    raise SystemExit(cli())
