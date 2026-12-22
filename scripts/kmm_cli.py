#!/usr/bin/env python3
"""Thin CLI launcher delegating to src/kmm_cli.py."""

from __future__ import annotations

import os
from pathlib import Path
import sys


THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parent
AGENT_HOME = Path(os.environ.get("AGENT_HOME") or os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()
PLUGIN_ROOT = Path(os.environ.get("KMM_PLUGIN_DIR") or (AGENT_HOME / "knowledge-plugin")).expanduser()
sys.path = [p for p in sys.path if Path(p or ".").resolve() != THIS_DIR]
for candidate in (REPO_ROOT / "src", PLUGIN_ROOT):
    if (candidate / "kmm_cli.py").exists() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from kmm_cli import main


if __name__ == "__main__":
    raise SystemExit(main())
