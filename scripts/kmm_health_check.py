#!/usr/bin/env python3
"""KMM health artifact generator ($AGENT_HOME/knowledge/kmm-health.json)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_HOME = Path(os.environ.get("AGENT_HOME") or os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()
PLUGIN_ROOT = Path(os.environ.get("KMM_PLUGIN_DIR") or (AGENT_HOME / "knowledge-plugin")).expanduser()
for cand in (PLUGIN_ROOT, REPO_ROOT / "src"):
    if cand.exists() and str(cand) not in sys.path:
        sys.path.insert(0, str(cand))

from runtime_support import atomic_write_text, resolve_agent_home, resolve_notes_root


def _check_port(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def collect_health() -> dict:
    agent_home, notes_root = resolve_agent_home(), resolve_notes_root()
    exists = notes_root.exists()
    domains = {c.name: sum(1 for _ in c.rglob("*.md")) for c in (notes_root.iterdir() if exists else ()) if c.is_dir() and not c.name.startswith(".")}
    mp, install_info = agent_home / "scripts" / "kmm-install-manifest.txt", {}
    if mp.exists():
        install_info = {k.strip(): v.strip() for ln in mp.read_text(encoding="utf-8").splitlines() if "=" in ln for k, v in [ln.split("=", 1)]}
    sync_log = Path("/var/log/rclone-sync.log")
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(), "kmm_version": "0.4.1",
        "agent_home": str(agent_home), "notes_root": str(notes_root),
        "notes": {"total": sum(1 for _ in notes_root.rglob("*.md")) if exists else 0, "knowledge_objects": sum(1 for _ in notes_root.rglob("*.knowledge.json")) if exists else 0, "by_domain": domains},
        "install": install_info,
        "sync": {"last_sync_log_mtime": datetime.fromtimestamp(sync_log.stat().st_mtime, tz=timezone.utc).isoformat() if sync_log.exists() else None},
        "services": {"gbrain": _check_port(8787), "hindsight": _check_port(8890), "kmm_http": _check_port(int(os.environ.get("KMM_SERVICE_PORT", "18860")))},
    }


def main() -> int:
    out = resolve_agent_home() / "knowledge" / "kmm-health.json"
    atomic_write_text(out, json.dumps(collect_health(), ensure_ascii=False, indent=2))
    print(f"kmm-health.json written ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
