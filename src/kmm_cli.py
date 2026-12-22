"""Unified KMM CLI consolidating operational, retrieval, parse, and validation subcommands (v0.4.0)."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any

SRC_DIR = Path(__file__).resolve().parent
REPO_ROOT = SRC_DIR.parent
for _p in (SRC_DIR, REPO_ROOT / "src"):
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from runtime_support import resolve_agent_home

LITEPARSE_BIN = os.environ.get("LITEPARSE_BIN", "liteparse")
MARKITDOWN_BIN = os.environ.get("MARKITDOWN_BIN", "markitdown")
PDFTOTEXT_BIN = os.environ.get("PDFTOTEXT_BIN", "pdftotext")
GBRAIN_BIN = os.environ.get("GBRAIN_BIN") or shutil.which("gbrain") or "gbrain"
KNOWN_PAGES = tuple(i.strip() for i in os.environ.get("KMM_GBRAIN_KNOWN_PAGES", "").split(",") if i.strip())
DEFAULT_QUERIES = ("agent memory architecture", "policy memory", "recent sessions")
_STOP_WORDS = set("的 了 在 是 我 有 和 就 不 人 都 一 一个 上 也 很 到 说 要 去 你 会 着 没有 看 好 自己 这 他 她 它 们 那 这个 那个 什么 怎么 如何 为什么 因为 所以 但是 然而 虽然".split())
_EN_STOP = {"the", "and", "for", "with", "from", "this", "that", "book", "guide", "manual", "introduction", "pdf", "epub"}


def cmd_analyze(argv: list[str]) -> int:
    from knowledge_collector.analysis import analyze_material, render_knowledge_note

    p = argparse.ArgumentParser(prog="kmm_cli.py analyze")
    p.add_argument("file", nargs="?")
    p.add_argument("--text")
    p.add_argument("--title")
    p.add_argument("--source-type", default="article")
    p.add_argument("--markdown", action="store_true")
    a = p.parse_args(argv)
    if a.text:
        title, content = a.title or "Text input", a.text
    elif a.file:
        title, content = a.title or Path(a.file).stem, Path(a.file).read_text(encoding="utf-8", errors="replace")
    else:
        title, content = a.title or "stdin", sys.stdin.read()
    ko = analyze_material({"title": title, "content": content, "source_ref": a.file or ""}, source_type=a.source_type)
    print(render_knowledge_note(ko) if a.markdown else json.dumps(ko, ensure_ascii=False, indent=2, sort_keys=True), end="" if a.markdown else "\n")
    return 0


def _emit(obj: Any) -> int:
    print(json.dumps(obj, ensure_ascii=False, indent=2))
    return 0


def _agent_arg_parser(prog: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog)
    p.add_argument("--agent-home", default=os.environ.get("AGENT_HOME", ""))
    return p


def cmd_fetch(argv: list[str]) -> int:
    from knowledge_collector.web import fetch_url_material
    p = _agent_arg_parser("kmm_cli.py fetch")
    p.add_argument("--strategy", default="auto")
    p.add_argument("url")
    a, _ = p.parse_known_args(argv)
    if a.agent_home:
        os.environ["AGENT_HOME"] = a.agent_home
    return _emit(fetch_url_material(a.url, strategy=a.strategy))


def parse_document(src: str) -> dict[str, Any]:
    def _run(eng: str, cmd: list[str]) -> dict[str, Any]:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            return {"engine": eng, "ok": True, "text": r.stdout} if r.returncode == 0 and r.stdout.strip() else {"engine": eng, "ok": False, "error": r.stderr.strip() or "no output"}
        except FileNotFoundError as exc:
            return {"engine": eng, "ok": False, "error": f"command not found: {exc.filename}"}

    def _plain(path: str) -> dict[str, Any]:
        if (ext := Path(path).suffix.lower()) not in {".txt", ".md", ".markdown", ".json", ".csv", ".xml", ".html", ".htm"}:
            return {"engine": "plaintext", "ok": False, "error": f"unsupported plaintext: {ext}"}
        return {"engine": "plaintext", "ok": True, "text": txt} if (txt := Path(path).read_text(encoding="utf-8", errors="replace")).strip() else {"engine": "plaintext", "ok": False, "error": "no output"}

    steps = [("liteparse", [LITEPARSE_BIN, "parse", src]), ("markitdown", [MARKITDOWN_BIN, src]), ("pdftotext", [PDFTOTEXT_BIN, src, "-"])] if Path(src).suffix.lower() == ".pdf" else [("markitdown", [MARKITDOWN_BIN, src]), ("liteparse", [LITEPARSE_BIN, "parse", src]), None]
    attempts = []
    for item in steps:
        res = _run(*item) if item else _plain(src)
        attempts.append({k: v for k, v in res.items() if k != "text"})
        if res.get("ok"):
            return {"ok": True, "engine": res["engine"], "text": res["text"], "attempts": attempts}
    return {"ok": False, "attempts": attempts}


def cmd_parse(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="kmm_cli.py parse")
    p.add_argument("source")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    if not os.path.exists(src := str(Path(a.source).expanduser())):
        raise SystemExit(f"file not found: {src}")
    res = parse_document(src)
    print(json.dumps(res, ensure_ascii=False, indent=None if a.json else 2) if (a.json or not res["ok"]) else res["text"])
    return 0 if res["ok"] else 1


def recall(query: str, limit: int = 5) -> dict[str, Any]:
    from notes_rag import NotesRAGManager, search_notes
    started, mgr = time.perf_counter(), NotesRAGManager()

    def _l1_fts() -> list[dict[str, Any]]:
        if not (db := resolve_agent_home() / "state.db").exists():
            return []
        try:
            with closing(sqlite3.connect(str(db), timeout=5.0)) as conn, conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("SELECT s.id AS session_id, s.title, m.content FROM messages m JOIN sessions s ON s.id = m.session_id WHERE lower(m.content) LIKE lower(?) LIMIT ?", (f"%{query}%", limit)).fetchall()
                return [{"layer": "fts5", "title": r["title"] or r["session_id"], "content": (r["content"] or "")[:240], "score": 0.5} for r in rows]
        except sqlite3.Error:
            return []

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_l, f_f, f_h, f_g = pool.submit(lambda: search_notes(query)[:limit]), pool.submit(_l1_fts), pool.submit(mgr._search_hindsight, query), pool.submit(mgr._search_gbrain, query)
        layers = {"local_notes": f_l.result(), "fts5": f_f.result(), "hindsight": f_h.result()[:limit], "gbrain": f_g.result()[:limit]}
    return {"query": query, "elapsed": round(time.perf_counter() - started, 4), "layers": layers}


def cmd_recall(argv: list[str]) -> int:
    p = _agent_arg_parser("kmm_cli.py recall")
    p.add_argument("--query", required=True)
    p.add_argument("--limit", type=int, default=5)
    a, _ = p.parse_known_args(argv)
    if a.agent_home:
        os.environ["AGENT_HOME"] = a.agent_home
    return _emit(recall(a.query, a.limit))


def compare_payloads(left: dict, right: dict) -> dict:
    ll, rl = left.get("payload", {}).get("layers", {}), right.get("payload", {}).get("layers", {})
    return {"query": left["query"], "left_ok": left["ok"], "right_ok": right["ok"], "left_counts": {k: len(v) for k, v in ll.items()}, "right_counts": {k: len(v) for k, v in rl.items()}}


def run_recall(command: list[str], query: str) -> dict:
    res = subprocess.run([*command, "--query", query, "--limit", "5"], capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        return {"ok": False, "query": query, "stderr": res.stderr[:400]}
    try:
        return {"ok": True, "query": query, "payload": json.loads(res.stdout)}
    except json.JSONDecodeError:
        return {"ok": False, "query": query, "stderr": "invalid json"}


def cmd_shadow_compare(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="kmm_cli.py shadow-compare")
    dflt = [sys.executable, str(Path(__file__).resolve()), "recall"]
    p.add_argument("--baseline", nargs="+", default=dflt)
    p.add_argument("--candidate", nargs="+", default=dflt)
    p.add_argument("--queries-file", default="")
    a = p.parse_args(argv)
    qs = tuple(l.strip() for l in Path(a.queries_file).read_text(encoding="utf-8").splitlines() if l.strip()) if a.queries_file else DEFAULT_QUERIES
    return _emit({"queries": list(qs), "comparisons": [compare_payloads(run_recall(a.baseline, q), run_recall(a.candidate, q)) for q in qs]})


def run_gbrain(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run([GBRAIN_BIN, *args], capture_output=True, text=True, timeout=timeout)


def get_orphans() -> list[str]:
    try:
        res = run_gbrain(["find-orphans", "--format", "json"], timeout=60)
        if res.returncode != 0:
            return []
        pl = json.loads(res.stdout)
        items = pl if isinstance(pl, list) else pl.get("pages", [])
        return [i if isinstance(i, str) else str(i.get("slug", "")).strip() for i in items]
    except Exception:
        return []


def tag_orphans(slugs: list[str], limit: int = 10) -> list[dict]:
    out = []
    for slug in [s for s in slugs[:limit] if s]:
        try:
            r = run_gbrain(["tag", slug, "orphan-review"])
            out.append({"slug": slug, "status": "ok" if r.returncode == 0 else "error", "stderr": r.stderr[:200]})
        except Exception as exc:
            out.append({"slug": slug, "status": "error", "reason": str(exc)})
    return out


def run_gbrain_call(tool: str, payload: dict) -> list[dict] | None:
    try:
        r = run_gbrain(["call", tool, json.dumps(payload, ensure_ascii=False)])
        return None if r.returncode != 0 else ((p := json.loads(r.stdout)) if isinstance(p, list) else p.get("entries"))
    except Exception:
        return None


def scan_compaction_candidates(cutoff_days: int = 90, min_entries: int = 5) -> list[dict]:
    cutoff, cands = datetime.now(timezone.utc) - timedelta(days=cutoff_days), []
    for slug in KNOWN_PAGES:
        old = []
        for e in (entries := run_gbrain_call("get_timeline", {"slug": slug}) or []):
            try:
                if datetime.fromisoformat(str(e.get("date", "")).replace("Z", "+00:00")) < cutoff:
                    old.append(e)
            except ValueError:
                continue
        if len(old) >= min_entries:
            cands.append({"slug": slug, "old_count": len(old), "total_entries": len(entries), "oldest_date": str(old[0].get("date", ""))[:10]})
    return cands


def cmd_gbrain_orphans(_argv: list[str]) -> int:
    slugs = [s for s in get_orphans() if s]
    res = tag_orphans(slugs)
    return _emit({"orphans_found": len(slugs), "review_tagged": sum(1 for r in res if r["status"] == "ok"), "results": res})


def cmd_gbrain_compact(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="kmm_cli.py gbrain-compact")
    p.add_argument("--json", action="store_true")
    pl = scan_compaction_candidates()
    return _emit(pl) if p.parse_args(argv).json else (print("\n".join(f"{i['slug']}: {i['old_count']} old / {i['total_entries']} total" for i in pl) or "No compaction candidates") or 0)


def extract_book_keywords(text: str) -> list[str]:
    if not text:
        return []
    cleaned = re.sub(r"\.(pdf|epub|mobi|azw3|djvu|chm|doc|docx)$", "", text, flags=re.IGNORECASE)
    kws = []
    for part in re.split(r"[ \-_（）()\[\]【】《》/\\,，.]+", cleaned):
        if not part:
            continue
        if re.search(r"[\u4e00-\u9fff]", part):
            kws.extend(sub for s in range(len(part)) for e in range(s + 2, min(s + 7, len(part) + 1)) if (sub := part[s:e]) not in _STOP_WORDS)
        kws.extend(w.lower() for w in re.findall(r"[a-zA-Z][a-zA-Z0-9]{1,}", part) if w.lower() not in _EN_STOP)
    return sorted(dict.fromkeys(kws), key=lambda x: (-len(x), x))[:30]


def book_build_index(cache_root: Path, index_json: Path, db_path: Path) -> int:
    if not index_json.exists():
        return 1
    payload = json.loads(index_json.read_text(encoding="utf-8"))
    cache_root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.executescript(
            "PRAGMA journal_mode=WAL;"
            "CREATE VIRTUAL TABLE IF NOT EXISTS book_fts USING fts5(filename, category, keywords, tokenize='unicode61');"
            "CREATE TABLE IF NOT EXISTS books (rowid INTEGER PRIMARY KEY, filename TEXT NOT NULL, category TEXT, ext TEXT, size_bytes INTEGER DEFAULT 0, size_mb REAL DEFAULT 0, remote_path TEXT, keywords TEXT, keyword_list TEXT, UNIQUE(filename, category));"
            "DELETE FROM books; DELETE FROM book_fts;"
        )
        for book in payload.get("books", []):
            fn, cat = book.get("filename", ""), book.get("category", "")
            kw_list = list(set(extract_book_keywords(fn) + extract_book_keywords(cat)))
            kw_text = " ".join(kw_list)
            conn.execute("INSERT OR IGNORE INTO books (filename, category, ext, size_bytes, size_mb, remote_path, keywords, keyword_list) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (fn, cat, book.get("format", ""), book.get("size_bytes", 0), book.get("size_mb", 0), book.get("remote_path", ""), kw_text, ", ".join(kw_list)))
            if conn.execute("SELECT changes()").fetchone()[0] > 0:
                conn.execute("INSERT INTO book_fts (rowid, filename, category, keywords) VALUES (?, ?, ?, ?)", (conn.execute("SELECT last_insert_rowid()").fetchone()[0], fn, cat, kw_text))
        conn.commit()
    return 0


def book_search(query: str, db_path: Path, limit: int = 10) -> list[dict]:
    from notes_rag.index import escape_fts_query
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT b.* FROM book_fts JOIN books b ON book_fts.rowid = b.rowid WHERE book_fts MATCH ? LIMIT ?", (expr, limit)).fetchall() if (expr := escape_fts_query(query)) else []
        if not rows:
            like = f"%{query}%"
            rows = conn.execute("SELECT * FROM books WHERE filename LIKE ? OR category LIKE ? OR keyword_list LIKE ? LIMIT ?", (like, like, like, limit)).fetchall()
        return [dict(r) for r in rows]


def cmd_book_index(argv: list[str]) -> int:
    cr = Path(os.environ.get("KMM_BOOK_CACHE_DIR", Path.home() / "knowledge" / "book_cache"))
    ij, db = Path(os.environ.get("KMM_BOOK_INDEX_JSON", cr / "book_index.json")), Path(os.environ.get("KMM_BOOK_KEYWORD_DB", cr / "book_keywords.db"))
    cmd = argv[0] if argv else ""
    if cmd == "build":
        return book_build_index(cr, ij, db)
    if cmd == "search" and len(argv) >= 2:
        return _emit(book_search(argv[1], db))
    if cmd == "scan-updates":
        return _emit({"index_json": str(ij), "cache_root": str(cr), "fingerprint": hashlib.md5(str(ij).encode()).hexdigest()[:12]})
    print("usage: kmm_cli.py book-index <build|search|scan-updates> [query]", file=sys.stderr)
    return 1


def cmd_distill(_argv: list[str]) -> int:
    hp = resolve_agent_home() / "skills" / "external" / "Horizon" / "data" / "mcp-runs"
    runs = sorted(d.name for d in hp.iterdir() if d.is_dir() and d.name.startswith("run-")) if hp.is_dir() else []
    if not runs:
        return _emit({"error": "no_horizon_runs", "meta": {"run_id": None, "stage": None, "item_count": 0}})
    run_dir, stage, items = hp / runs[-1], None, []
    for st in ("enriched", "filtered", "scored", "raw"):
        if (fp := run_dir / f"{st}_items.json").exists():
            data = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
            if cand := (data if isinstance(data, list) else data.get("items", data.get("data", []))):
                stage, items = st, cand
                break
    return _emit({"meta": {"run_id": runs[-1], "stage": stage, "item_count": len(items)}, "items": items[:20]})


def cmd_gray_validate(_argv: list[str]) -> int:
    sd, py, me = Path(os.environ.get("KMM_SCRIPT_DIR", str(REPO_ROOT / "scripts"))), os.environ.get("KMM_PYTHON", sys.executable), str(Path(__file__).resolve())
    cmds = [
        ("import_smoke", [py, "-c", f"import sys; sys.path.insert(0, {json.dumps(str(REPO_ROOT / 'src'))}); import knowledge_collector, notes_rag, cloud_sync; print('ok')"]),
        ("knowledge_discovery", [py, str(sd / "knowledge_discovery.py")]),
        *((f"recall:{q}", [py, me, "recall", "--query", q, "--limit", "5"]) for q in DEFAULT_QUERIES),
        ("shadow_compare", [py, me, "shadow-compare"]),
    ]
    res = [{"name": n, "status": "ok" if (r := subprocess.run(c, capture_output=True, text=True, timeout=180)).returncode == 0 else "error", "returncode": r.returncode} for n, c in cmds]
    ok = all(i["status"] == "ok" for i in res)
    return _emit({"ok": ok, "results": res}) if ok else (_emit({"ok": False, "results": res}) or 1)


SUBCOMMANDS = {"analyze": cmd_analyze, "fetch": cmd_fetch, "parse": cmd_parse, "recall": cmd_recall, "shadow-compare": cmd_shadow_compare, "gbrain-orphans": cmd_gbrain_orphans, "gbrain-compact": cmd_gbrain_compact, "book-index": cmd_book_index, "distill": cmd_distill, "gray-validate": cmd_gray_validate}


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] in {"-h", "--help"}:
        print(f"usage: kmm_cli.py {{{','.join(sorted(SUBCOMMANDS))}}} ...")
        return 0 if raw else 1
    return handler(raw[1:]) if (handler := SUBCOMMANDS.get(raw[0])) else (print(f"unknown subcommand: {raw[0]}", file=sys.stderr) or 1)


if __name__ == "__main__":
    raise SystemExit(main())
