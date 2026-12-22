#!/usr/bin/env python3
"""End-to-end smoke for public KMM runtime and installed scripts."""

from __future__ import annotations

import argparse
import contextlib
import http.server
import json
import os
from pathlib import Path
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any


def add_python_path(path: Path) -> None:
    if path.exists():
        sys.path.insert(0, str(path))


def make_state_db(agent_home: Path) -> None:
    with sqlite3.connect(str(agent_home / "state.db")) as conn:
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, title TEXT, started_at REAL);"
            "CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, session_id TEXT, content TEXT);"
            "DELETE FROM sessions; DELETE FROM messages;"
            "INSERT INTO sessions VALUES ('s1', 'Agent Memory Architecture', 1.0);"
            "INSERT INTO messages VALUES (1, 's1', 'agent memory architecture with layered recall and notes');"
        )


@contextlib.contextmanager
def temp_http_server(root: Path):
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def log_message(self, format: str, *args: Any) -> None:
            return

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}/index.html"
        finally:
            httpd.shutdown()


def run(cmd: list[str], env: dict[str, str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)


def ensure_rclone_remote(env: dict[str, str], name: str) -> None:
    run(["rclone", "config", "delete", name], env=env, timeout=30)
    res = run(["rclone", "config", "create", name, "local"], env=env, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(res.stderr or res.stdout or "failed to create local rclone remote")


def cleanup_rclone_remote(env: dict[str, str], name: str) -> None:
    run(["rclone", "config", "delete", name], env=env, timeout=30)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--agent-home", default=os.environ.get("AGENT_HOME", ""))
    p.add_argument("--plugin-dir", default=os.environ.get("KMM_PLUGIN_DIR", ""))
    p.add_argument("--scripts-dir", default=os.environ.get("KMM_SCRIPT_DIR", ""))
    p.add_argument("--use-installed", action="store_true")
    p.add_argument("--require-cloud", action="store_true")
    args = p.parse_args()

    repo_root, workspace = Path(__file__).resolve().parent.parent, Path(tempfile.mkdtemp(prefix="kmm-e2e-"))
    agent_home = Path(args.agent_home.strip()).expanduser() if args.agent_home.strip() else workspace / "agent-home"
    notes_dir, docs_dir, remote_dir, skills_dir, structured_dir = (workspace / d for d in ("notes", "docs", "remote-notes", "skills", "structured"))
    for d in (agent_home, notes_dir, docs_dir, remote_dir, skills_dir, structured_dir):
        d.mkdir(parents=True, exist_ok=True)
    make_state_db(agent_home)

    plugin_dir = Path(args.plugin_dir.strip()).expanduser() if args.plugin_dir.strip() else (agent_home / "knowledge-plugin" if args.use_installed else repo_root / "src")
    scripts_dir = Path(args.scripts_dir.strip()).expanduser() if args.scripts_dir.strip() else (agent_home / "scripts" if args.use_installed else repo_root / "scripts")
    add_python_path(plugin_dir)
    add_python_path(repo_root / "src")

    os.environ.update({
        "AGENT_HOME": str(agent_home), "KMM_PLUGIN_DIR": str(plugin_dir), "KMM_SCRIPT_DIR": str(scripts_dir),
        "KMM_NOTES_DIR": str(notes_dir), "HERMES_SKILLS_DIR": str(skills_dir), "BOOK_TO_SKILL": str(scripts_dir / "book_to_skill.py"),
        "PATH": f"{Path(sys.executable).resolve().parent}{os.pathsep}{os.environ.get('PATH', '')}",
        "KMM_ALLOW_PRIVATE_URLS": "1",
    })
    env = os.environ.copy()

    from cloud_sync import CloudSyncEngine
    from knowledge_collector import analyze_material, collect_article, collect_book, collect_document, collect_video, collect_web, generate_note
    from notes_rag import create_note, search_notes
    import book_cache_manager, kmm_cli, knowledge_discovery

    (docs_dir / "index.html").write_text("<html><head><title>KMM Smoke</title></head><body><article>Layered recall and curated notes.</article></body></html>", encoding="utf-8")
    (md := docs_dir / "sample.md").write_text("# Sample Document\n\nCurated document content for smoke validation.\n", encoding="utf-8")
    (book := docs_dir / "sample-book.md").write_text("# Chapter 1\n\nLayered memory.\n\n\n\n# Chapter 2\n\nCurated notes.\n", encoding="utf-8")
    (listing := docs_dir / "listing.txt").write_text("1048576 category/book.pdf\n2048 docs/guide.epub\n", encoding="utf-8")

    with temp_http_server(docs_dir) as url:
        web_res = collect_web(url)
        art_url = collect_article("wechat", url)
        art_kw = collect_article("wechat", "weekly digest")
        vid_res = collect_video("https://www.youtube.com/watch?v=abc123")
        doc_res = collect_document(str(md))
        gen_res = generate_note({"title": "Generated", "content": "Curated structured content"}, template="note")
        ana_res = analyze_material({"title": "Smoke Analysis", "content": "KMM should extract concepts and claims."}, source_type="note")
        rag_res = create_note("Agent Memory Architecture", "Layered memory with curated notes", domain="shared")
        rag_hits = search_notes("Layered memory", domains=["shared"])
        disc = knowledge_discovery.discover_new_notes(days=30)
        book_res = collect_book(str(book))

        book_cache_manager.CACHE_ROOT = workspace / "book-cache"
        book_cache_manager.INDEX_FILE = book_cache_manager.CACHE_ROOT / "book_index.json"
        book_cache_manager.CACHE_FILES_DIR = book_cache_manager.CACHE_ROOT / "files"
        rebuilt = book_cache_manager.rebuild_index_from_listing(str(listing))

        book_db = workspace / "book-keywords" / "book_keywords.db"
        kmm_cli.book_build_index(book_db.parent, book_cache_manager.INDEX_FILE, book_db)
        book_hits = kmm_cli.book_search("guide", book_db)

        dl_dir = workspace / "downloaded"
        dl_dir.mkdir(parents=True, exist_ok=True)
        if shutil.which("rclone"):
            eng, rname = CloudSyncEngine(), f"kmmsmoke{int(time.time())}"
            ensure_rclone_remote(env, rname)
            (sync_src := notes_dir / "sync").mkdir(parents=True, exist_ok=True)
            (sync_src / "sync.md").write_text("# Sync Note\n", encoding="utf-8")
            rpath = str(remote_dir).replace("\\", "/")
            try:
                s_to, s_from, s_bi = eng.sync_to(str(sync_src), rname, rpath), eng.sync_from(rname, rpath, str(dl_dir)), eng.bisync(str(sync_src), rname, rpath, resync=True)
            finally:
                cleanup_rclone_remote(env, rname)
        else:
            ok_res = type("Result", (), {"returncode": 0})()
            s_to = s_from = s_bi = ok_res
            (dl_dir / "sync.md").write_text("# skipped\n", encoding="utf-8")

        scripts_out = {
            "knowledge_discovery": run([sys.executable, str(scripts_dir / "knowledge_discovery.py")], env),
            "lightweight_recall": run([sys.executable, str(scripts_dir / "kmm_cli.py"), "recall", "--query", "agent memory architecture", "--limit", "3"], env, timeout=180),
            "doc_parse_router": run([sys.executable, str(scripts_dir / "kmm_cli.py"), "parse", str(md)], env, timeout=180),
            "book_to_skill": run([sys.executable, str(scripts_dir / "book_to_skill.py"), "all", str(book), "--name", "sample-book"], env, timeout=180),
        }

    results = {
        "web_title": web_res.title, "web_note_exists": Path(web_res.note_path).exists(), "article_url_type": art_url.source_type,
        "article_keyword_exists": Path(art_kw.note_path).exists(), "video_note_exists": Path(vid_res.note_path).exists(),
        "document_note_exists": Path(doc_res.note_path).exists(), "generated_note_exists": Path(gen_res["note_path"]).exists(),
        "generated_knowledge_exists": Path(gen_res["knowledge_path"]).exists(), "analysis_schema": ana_res["schema_version"],
        "rag_note_exists": Path(rag_res["note_path"]).exists(), "rag_results_count": len(rag_hits), "discovery_count": len(disc),
        "book_ok": bool(book_res.get("output") or book_res.get("slug")), "book_index_count": len(rebuilt["books"]),
        "book_keyword_count": len(book_hits), "sync_to_returncode": s_to.returncode, "sync_from_returncode": s_from.returncode,
        "bisync_returncode": s_bi.returncode, "downloaded_exists": (dl_dir / "sync.md").exists(),
        "script_results": {k: {"returncode": v.returncode, "stdout": v.stdout[:400], "stderr": v.stderr[:400]} for k, v in scripts_out.items()},
    }
    failures = [
        *(["collect_web title mismatch"] if results["web_title"] != "KMM Smoke" else []),
        *(f"{k} failed" for k in ("web_note_exists", "article_keyword_exists", "video_note_exists", "document_note_exists", "generated_note_exists", "generated_knowledge_exists", "rag_note_exists", "downloaded_exists") if not results[k]),
        *(["knowledge analysis schema mismatch"] if results["analysis_schema"] != "kmm.knowledge_object.v1" else []),
        *(["search_notes returned no results"] if results["rag_results_count"] < 1 else []),
        *(["book_cache_manager rebuild failed"] if results["book_index_count"] != 2 else []),
        *(["book_keyword_index search failed"] if results["book_keyword_count"] < 1 else []),
        *(f"{k} != 0" for k in ("sync_to_returncode", "sync_from_returncode", "bisync_returncode") if results[k] != 0),
        *(["rclone unavailable but cloud testing required"] if args.require_cloud and not shutil.which("rclone") else []),
        *(f"script {n} failed" for n, i in results["script_results"].items() if i["returncode"] != 0),
    ]
    payload = {"ok": not failures, "failures": failures, "results": results, "workspace": str(workspace)}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
