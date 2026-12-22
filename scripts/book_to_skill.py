#!/usr/bin/env python3
"""Public Linux-first book-to-skill pipeline."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

HERMES_SKILLS_DIR = Path(os.environ.get("HERMES_SKILLS_DIR", os.path.expanduser("~/.hermes/skills")))
KMM_STRUCTURED_DIR = Path(os.environ.get("KMM_NOTES_DIR", os.path.expanduser("~/knowledge/structured")))
CACHE_DIR = Path(tempfile.gettempdir()) / "kmm_book_to_skill"


def emit_json(payload: dict) -> None:
    sys.stdout.buffer.write((json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8", errors="replace"))


def extract_pdfplumber(path: str) -> str:
    try:
        import pdfplumber
    except ImportError:
        return ""
    with pdfplumber.open(path) as pdf:
        return "\n\n".join(f"--- Page {i + 1} ---\n{t}" for i, p in enumerate(pdf.pages) if (t := p.extract_text() or "").strip())


def extract_pdftotext(path: str) -> str:
    try:
        r = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, text=True, timeout=60)
        return r.stdout if r.returncode == 0 else ""
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""


def extract_text(path: str) -> dict:
    ext = Path(path).suffix.lower()
    if ext == ".pdf":
        for eng, fn in (("pdfplumber", extract_pdfplumber), ("pdftotext", extract_pdftotext)):
            if (txt := fn(path)).strip():
                return {"text": txt, "engine": eng}
    elif ext in {".md", ".txt", ".rst", ".html"}:
        return {"text": Path(path).read_text(encoding="utf-8", errors="replace"), "engine": "direct"}
    return {"text": "", "engine": ""}


def slugify(value: str) -> str:
    return re.sub(r"-{2,}", "-", re.sub(r"[^\w\u4e00-\u9fff-]+", "-", (value or "").strip().lower())).strip("-") or "book"


def analyze_chapters(text: str, title: str) -> dict:
    sections = [c.strip() for c in re.split(r"\n{4,}", text) if c.strip()] or [text.strip()]
    chapters = [{"title": s.splitlines()[0][:60] or f"Section {i + 1}", "text": s[:5000]} for i, s in enumerate(sections[:20])]
    return {"title": title, "total_chapters": len(chapters), "chapters": chapters, "word_count": len(text.split())}


def generate_hermes_skill(analysis: dict, slug: str) -> dict:
    sdir = HERMES_SKILLS_DIR / f"book-{slug}"
    (cdir := sdir / "chapters").mkdir(parents=True, exist_ok=True)
    idx_lines = [f"- `{c['title']}` -> `chapters/ch{i + 1:02d}.md`" for i, c in enumerate(analysis["chapters"])]
    (sdir / "SKILL.md").write_text("\n".join(["---", f"name: book-{slug}", f"description: Knowledge refinement for {analysis['title']}", f"generated: {datetime.now(timezone.utc).isoformat()}", "---", "", f"# {analysis['title']}", "", "## Chapter Index", *idx_lines, ""]), encoding="utf-8")
    for i, c in enumerate(analysis["chapters"]):
        (cdir / f"ch{i + 1:02d}.md").write_text(f"# {c['title']}\n\n{c['text']}\n", encoding="utf-8")
    return {"skill_dir": str(sdir), "chapters": len(analysis["chapters"])}


def generate_kmm_notes(analysis: dict, slug: str) -> dict:
    ndir = KMM_STRUCTURED_DIR / slug
    ndir.mkdir(parents=True, exist_ok=True)
    (ndir / "index.md").write_text("\n".join([f"# {analysis['title']}", "", "## Chapters", *(f"- {c['title']}" for c in analysis["chapters"]), ""]), encoding="utf-8")
    for name in ("glossary.md", "patterns.md", "cheatsheet.md"):
        (ndir / name).write_text(f"# {name[:-3].title()}\n", encoding="utf-8")
    for i, c in enumerate(analysis["chapters"]):
        (ndir / f"ch{i + 1:02d}.md").write_text(f"# {c['title']}\n\n{c['text']}\n", encoding="utf-8")
    return {"notes_dir": str(ndir)}


def run_pipeline(file_path: str, slug: str) -> dict:
    if not (ext := extract_text(file_path))["text"].strip():
        return {"ok": False, "error": "text extraction failed"}
    ana = analyze_chapters(ext["text"], Path(file_path).stem)
    return {"ok": True, "engine": ext["engine"], "analysis": {"title": ana["title"], "total_chapters": ana["total_chapters"], "word_count": ana["word_count"]}, "skill": generate_hermes_skill(ana, slug), "notes": generate_kmm_notes(ana, slug)}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=("extract", "analyze", "forge", "refine", "all"))
    p.add_argument("file")
    p.add_argument("--name", "-n", default="")
    args = p.parse_args()
    slug = slugify(args.name or Path(args.file).stem)
    if args.command == "extract":
        emit_json(extract_text(args.file))
        return 0
    if not (ext := extract_text(args.file))["text"].strip():
        emit_json({"ok": False, "error": "text extraction failed"})
        return 1
    ana = analyze_chapters(ext["text"], args.name or Path(args.file).stem)
    actions = {"analyze": lambda: ana, "forge": lambda: generate_hermes_skill(ana, slug), "refine": lambda: generate_kmm_notes(ana, slug), "all": lambda: run_pipeline(args.file, slug)}
    emit_json(actions[args.command]())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
