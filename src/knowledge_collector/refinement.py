"""PDF/document book-to-skill refinement bridge with HTTP local-path enforcement."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from runtime_support import resolve_agent_home, resolve_notes_root, validate_local_path_for_context


_DEFAULT_HERMES_SKILLS = os.path.expanduser("~/.hermes/skills")
_DEFAULT_KMM_NOTES = os.path.expanduser("~/knowledge/structured")
HERMES_SKILLS = Path(os.environ.get("HERMES_SKILLS_DIR", _DEFAULT_HERMES_SKILLS))
KMM_NOTES = Path(os.environ.get("KMM_NOTES_DIR", _DEFAULT_KMM_NOTES))


def _hermes_skills() -> Path:
    if (env := os.environ.get("HERMES_SKILLS_DIR", "").strip()):
        return Path(env).expanduser()
    return HERMES_SKILLS if str(HERMES_SKILLS) != _DEFAULT_HERMES_SKILLS else (resolve_agent_home() / "skills")


def _kmm_notes() -> Path:
    if (env := os.environ.get("KMM_NOTES_DIR", "").strip()):
        return Path(env).expanduser()
    return KMM_NOTES if str(KMM_NOTES) != _DEFAULT_KMM_NOTES else (resolve_notes_root().parent / "structured")


def resolve_book_to_skill() -> Path:
    if (explicit := os.environ.get("BOOK_TO_SKILL")):
        return Path(explicit).expanduser()
    agent_candidate = resolve_agent_home() / "scripts" / "book_to_skill.py"
    return agent_candidate if agent_candidate.exists() else Path(__file__).resolve().parents[2] / "scripts" / "book_to_skill.py"


def refine_pdf(pdf_path: str, slug: str = "") -> dict:
    resolved_pdf = str(validate_local_path_for_context(pdf_path))
    if not os.path.exists(resolved_pdf):
        return {"error": f"文件不存在: {pdf_path}"}
    if not slug:
        slug = os.path.splitext(os.path.basename(resolved_pdf))[0].replace(" ", "-").lower()
    script_path = resolve_book_to_skill()
    if not script_path.exists():
        return {"error": f"book_to_skill script not found: {script_path}"}
    result = subprocess.run([sys.executable, str(script_path), "all", resolved_pdf, "--name", slug], capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        return {"error": result.stderr or result.stdout}
    return {"hermes_skill_dir": str(_hermes_skills() / f"book-{slug}"), "kmm_notes_dir": str(_kmm_notes() / slug), "slug": slug, "output": result.stdout}


def list_refined() -> list:
    results = []
    skills_dir, notes_dir = _hermes_skills(), _kmm_notes()
    if skills_dir.exists():
        for d in sorted(skills_dir.glob("book-*")):
            if (sk := d / "SKILL.md").exists():
                desc = next((line.split(":", 1)[-1].strip().strip('"') for line in sk.read_text(encoding="utf-8", errors="replace").splitlines() if "description:" in line), "")
                results.append({"slug": d.name.removeprefix("book-"), "type": "hermes-skill", "path": str(d), "description": desc})
    if notes_dir.exists():
        for d in sorted(notes_dir.glob("*")):
            if (d / "index.md").exists():
                results.append({"slug": d.name, "type": "kmm-notes", "path": str(d)})
    return results


def glossary_from_notes(slug: str) -> str:
    p = _kmm_notes() / slug / "glossary.md"
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
