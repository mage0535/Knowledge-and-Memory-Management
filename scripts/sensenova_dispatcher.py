#!/usr/bin/env python3
"""Public Linux-first dispatcher for optional SenseNova-related skills."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

AGENT_HOME = Path(os.environ.get("AGENT_HOME") or os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))
SKILLS_DIR = Path(os.environ.get("KMM_SKILLS_DIR", str(AGENT_HOME / "skills")))
SCRIPTS_DIR = Path(os.environ.get("KMM_SCRIPT_DIR", str(AGENT_HOME / "scripts")))
_SKILL_MAP = {"search": ("sensenova-sn-search-academic", "arxiv_search.py"), "wikipedia": ("sensenova-sn-search-academic", "wikipedia_search.py"), "reddit": ("sensenova-sn-search-social-en", "reddit_search.py"), "github": ("sensenova-sn-search-code", "github_search.py")}


def find_skill_script(command: str) -> Path | None:
    if command in {"pdf", "ppt", "word"}:
        return c if (c := SCRIPTS_DIR / "kmm_cli.py").exists() else None
    skill, script = _SKILL_MAP[command]
    return next((c for c in (SKILLS_DIR / skill / "scripts" / script, SKILLS_DIR / skill / script) if c.exists()), None)


def dispatch(command: str, argument: str | None) -> dict:
    if (sp := find_skill_script(command)) is None:
        return {"ok": False, "error": f"script not found for command: {command}"}
    cmd = [sys.executable, str(sp), "parse", argument or "", "--json"] if command in {"pdf", "ppt", "word"} else [sys.executable, str(sp), *([argument] if argument else [])]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": r.returncode == 0, "command": command, "script": str(sp), "stdout": r.stdout, "stderr": r.stderr, "returncode": r.returncode}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=("pdf", "ppt", "word", "search", "wikipedia", "reddit", "github"))
    p.add_argument("argument", nargs="?")
    a = p.parse_args()
    print(json.dumps(dispatch(a.command, a.argument), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
