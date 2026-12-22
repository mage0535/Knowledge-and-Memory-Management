#!/usr/bin/env python3
"""Linux-first nightly maintenance entrypoint for KMM."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys

SCRIPT_DIR = Path(os.environ.get("KMM_SCRIPT_DIR", Path(__file__).resolve().parent))


@dataclass(frozen=True)
class Task:
    name: str
    command: list[str]
    timeout: int = 300
    sunday_only: bool = False


TASKS = [
    Task("knowledge_discovery.py", [sys.executable, str(SCRIPT_DIR / "knowledge_discovery.py")], timeout=120),
    Task("onedrive_bidirectional_sync.sh", ["bash", str(SCRIPT_DIR / "onedrive_bidirectional_sync.sh")], timeout=1800),
    Task("kmm_cli.py", [sys.executable, str(SCRIPT_DIR / "kmm_cli.py"), "recall", "--query", "recent knowledge health", "--limit", "3"], timeout=60),
]


def run_task(task: Task) -> dict:
    if not Path(task.command[1]).exists():
        return {"name": task.name, "status": "skipped", "reason": "script missing"}
    try:
        r = subprocess.run(task.command, capture_output=True, text=True, timeout=task.timeout)
    except subprocess.TimeoutExpired:
        return {"name": task.name, "status": "timeout", "timeout": task.timeout}
    return {"name": task.name, "status": "ok" if r.returncode == 0 else "error", "returncode": r.returncode, "stdout": r.stdout[:400], "stderr": r.stderr[:400]}


def main() -> int:
    sunday, exit_code = datetime.now().weekday() == 6, 0
    print(f"KMM nightly maintenance @ {datetime.now().isoformat()}")
    for task in TASKS:
        if task.sunday_only and not sunday:
            print(f"- {task.name}: skipped (sunday only)")
            continue
        res = run_task(task)
        print(f"- {task.name}: {res['status']}")
        if res["status"] == "error":
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
