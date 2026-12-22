#!/usr/bin/env python3
"""Discover recently modified notes and optionally mirror them into gbrain."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_HOME = Path(os.environ.get("AGENT_HOME") or os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()
PLUGIN_ROOT = Path(os.environ.get("KMM_PLUGIN_DIR") or (AGENT_HOME / "knowledge-plugin")).expanduser()
for cand in (PLUGIN_ROOT, REPO_ROOT / "src"):
    if cand.exists():
        sys.path.insert(0, str(cand))

from runtime_support import resolve_notes_root


def discover_new_notes(days: int = 7) -> list[dict]:
    cutoff, results = time.time() - (days * 86400), []
    for path in sorted(resolve_notes_root().rglob("*.md")):
        if path.name == "source.md":
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            results.append({"title": path.stem, "path": str(path), "modified_at": st.st_mtime})
    return results


def ingest_to_gbrain(note: dict) -> dict:
    gbrain, slug = os.environ.get("GBRAIN_BIN", "gbrain"), f"note-{Path(note['path']).stem}"
    try:
        res = subprocess.run([gbrain, "put", slug], input=Path(note["path"]).read_text(encoding="utf-8", errors="replace")[:4000], capture_output=True, text=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return {"slug": slug, "status": "skipped", "reason": str(exc)}
    return {"slug": slug, "status": "ok" if res.returncode == 0 else "error", "stderr": res.stderr[:200]}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--agent-home", default=os.environ.get("AGENT_HOME", ""))
    p.add_argument("--days", type=int, default=int(os.environ.get("KMM_DISCOVERY_DAYS", "7")))
    a, _ = p.parse_known_args()
    if a.agent_home:
        os.environ["AGENT_HOME"] = a.agent_home
    notes = discover_new_notes(days=a.days)
    print(json.dumps({"notes": notes, "count": len(notes)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
