#!/usr/bin/env python3
"""Linux-first public cache/index manager for large remote book libraries."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

CACHE_ROOT = Path(os.environ.get("KMM_BOOK_CACHE_DIR", Path.home() / "knowledge" / "book_cache"))
INDEX_FILE = Path(os.environ.get("KMM_BOOK_INDEX_FILE", CACHE_ROOT / "book_index.json"))
CACHE_FILES_DIR = CACHE_ROOT / "files"
REMOTE_ROOT = os.environ.get("KMM_BOOK_REMOTE", "")


def ensure_dirs() -> None:
    CACHE_FILES_DIR.mkdir(parents=True, exist_ok=True)


def load_index() -> dict:
    return json.loads(INDEX_FILE.read_text(encoding="utf-8")) if INDEX_FILE.exists() else {"books": []}


def save_index(payload: dict) -> None:
    ensure_dirs()
    INDEX_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def rebuild_index_from_listing(listing_file: str) -> dict:
    books = []
    for raw in Path(listing_file).read_text(encoding="utf-8", errors="replace").splitlines():
        if len(parts := raw.strip().split(maxsplit=1)) != 2:
            continue
        try:
            size_bytes = int(parts[0])
        except ValueError:
            continue
        fn = Path(parts[1]).name
        books.append({"filename": fn, "remote_path": parts[1], "size_bytes": size_bytes, "size_mb": round(size_bytes / 1048576, 2), "format": Path(fn).suffix.lstrip(".").lower(), "category": Path(parts[1]).parent.name})
    payload = {"books": books, "generated_at": time.time()}
    save_index(payload)
    return payload


def search_books(keyword: str) -> list[dict]:
    kw = keyword.lower()
    return [b for b in load_index().get("books", []) if kw in b["filename"].lower() or kw in b["category"].lower()]


def cache_book(filename: str) -> int:
    if not REMOTE_ROOT:
        print("KMM_BOOK_REMOTE not configured", file=sys.stderr)
        return 1
    if not (matches := search_books(filename)):
        print(f"book not found: {filename}", file=sys.stderr)
        return 1
    ensure_dirs()
    b = matches[0]
    return subprocess.run(["rclone", "copyto", f"{REMOTE_ROOT.rstrip(':')}:{b['remote_path']}", str(CACHE_FILES_DIR / b["filename"])]).returncode


def list_cached() -> list[str]:
    ensure_dirs()
    return sorted(i.name for i in CACHE_FILES_DIR.iterdir() if i.is_file())


def main() -> int:
    ensure_dirs()
    if len(sys.argv) < 2:
        print("usage: book_cache_manager.py <search|rebuild-index|list-cached|cache> ...")
        return 1
    cmd = sys.argv[1]
    if cmd == "search" and len(sys.argv) >= 3:
        print(json.dumps(search_books(sys.argv[2]), ensure_ascii=False, indent=2))
        return 0
    if cmd == "rebuild-index" and len(sys.argv) >= 3:
        print(json.dumps(rebuild_index_from_listing(sys.argv[2]), ensure_ascii=False, indent=2))
        return 0
    if cmd == "list-cached":
        print(json.dumps(list_cached(), ensure_ascii=False, indent=2))
        return 0
    if cmd == "cache" and len(sys.argv) >= 3:
        return cache_book(sys.argv[2])
    print("invalid command", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
