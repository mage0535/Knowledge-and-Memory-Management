"""Notes & RAG Manager — structured domain/category retrieval with SQLite FTS5 & sidecar breakers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

from cloud_sync import CloudSyncEngine
from knowledge_collector.note_generator import generate_note
from knowledge_collector.query_rewrite import preprocess_query
from runtime_support import resolve_agent_home, resolve_notes_root
from .index import escape_fts_query, get_notes_index, invalidate_notes_index

_BREAKER_LOCK = threading.Lock()
_DOWN_UNTIL: dict[str, float] = {}


def _is_circuit_open(service: str) -> bool:
    with _BREAKER_LOCK:
        return time.monotonic() < _DOWN_UNTIL.get(service, 0.0)


def _trip_circuit(service: str, seconds: float = 30.0) -> None:
    with _BREAKER_LOCK:
        _DOWN_UNTIL[service] = time.monotonic() + seconds


class NotesRAGManager:
    KNOWLEDGE_DOMAINS = {
        "personal": {"path": "notes/personal", "access": "private"},
        "shared": {"path": "notes/shared", "access": "team"},
        "archive": {"path": "notes/archive", "access": "readonly"},
    }

    def create_note(self, title, content, domain="personal", tags=None):
        note = generate_note({"title": title, "content": content, "domain": domain, "tags": tags or []}, template="note", note_title=title)
        invalidate_notes_index(resolve_notes_root())
        return note

    def search(self, query, domains=None):
        _qinfo = preprocess_query(query)
        timeout_s = max(0.5, float(os.environ.get("KMM_SEARCH_TIMEOUT", "8")))
        pool = ThreadPoolExecutor(max_workers=4)
        futures = [pool.submit(self._search_local_markdown, query, domains), pool.submit(self._search_state_db, query), pool.submit(self._search_hindsight, query), pool.submit(self._search_gbrain, query)]
        sources: list[list[dict]] = []
        try:
            done, _ = wait(futures, timeout=timeout_s)
            for fut in done:
                try:
                    sources.append(fut.result())
                except Exception:
                    continue
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        fused, seen = [], set()
        for batch in sources:
            for row in batch:
                key = (row.get("source"), row.get("url", row.get("title", "")), row.get("content", ""))
                if key not in seen:
                    seen.add(key)
                    fused.append(row)
        fused.sort(key=lambda item: item.get("score", 0.0), reverse=True)
        try:
            from knowledge_collector.hybrid_search import hybrid_search
            fused = hybrid_search(fused, query, limit=max(len(fused), 10))
        except ImportError:
            pass
        try:
            from knowledge_collector.reranker import rerank
            fused[:20] = rerank(query, fused[:20])
        except ImportError:
            pass
        return fused

    def _search_local_markdown(self, query, domains=None):
        notes_root = resolve_notes_root()
        if not notes_root.exists():
            return []
        valid_domains: list[str] | None = None
        if domains:
            root_resolved, valid_domains = notes_root.resolve(), []
            for d in domains:
                if not (clean := str(d).strip()):
                    continue
                if not (root_resolved / clean).resolve().is_relative_to(root_resolved):
                    raise ValueError(f"Domain path escapes notes_root: {d!r}")
                valid_domains.append(clean)
        return get_notes_index(notes_root).search(query, domains=valid_domains)

    def _search_state_db(self, query: str) -> list[dict]:
        if not (state_db := resolve_agent_home() / "state.db").exists():
            return []
        conn = None
        try:
            conn = sqlite3.connect(str(state_db), timeout=5.0)
            conn.row_factory = sqlite3.Row
            has_fts = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts' LIMIT 1").fetchone()
            fts_expr = escape_fts_query(query, max_terms=6)
            if has_fts and fts_expr:
                rows = conn.execute("SELECT s.id AS session_id, COALESCE(s.title, s.id) AS title, m.content FROM messages_fts f JOIN messages m ON f.rowid = m.id JOIN sessions s ON s.id = m.session_id WHERE messages_fts MATCH ? ORDER BY rank LIMIT 5", (fts_expr,)).fetchall()
            else:
                rows = conn.execute("SELECT s.id AS session_id, COALESCE(s.title, s.id) AS title, m.content FROM messages m JOIN sessions s ON s.id = m.session_id WHERE lower(m.content) LIKE lower(?) ORDER BY s.started_at DESC LIMIT 5", (f"%{query}%",)).fetchall()
        except sqlite3.Error:
            return []
        finally:
            if conn is not None:
                conn.close()
        return [{"title": r["title"], "content": (r["content"] or "")[:240], "score": 0.7, "url": f"state:{r['session_id']}", "source": "state_db"} for r in rows]

    def _search_hindsight(self, query: str) -> list[dict]:
        if _is_circuit_open("hindsight"):
            return []
        url = os.environ.get("KMM_HINDSIGHT_RECALL_URL", "http://127.0.0.1:8890/v1/default/banks/hermes/memories/recall")
        req = Request(url, data=json.dumps({"query": query, "limit": 5}).encode("utf-8"), headers={"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=float(os.environ.get("KMM_HINDSIGHT_TIMEOUT", "3"))) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (URLError, TimeoutError, ValueError, OSError):
            _trip_circuit("hindsight", 30.0)
            return []
        return [{"title": i.get("id", "hindsight"), "content": (i.get("content") or i.get("text") or "")[:240], "score": float(i.get("score", 0.45) or 0.45), "url": f"hindsight:{i.get('id', '')}", "source": "hindsight"} for i in (data.get("results") or data.get("memories") or [])[:5]]

    def _search_gbrain(self, query: str) -> list[dict]:
        if _is_circuit_open("gbrain"):
            return []
        if not shutil.which("gbrain"):
            _trip_circuit("gbrain", 60.0)
            return []
        try:
            proc = subprocess.run(["gbrain", "search", query, "--limit", "5"], capture_output=True, text=True, timeout=5)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            _trip_circuit("gbrain", 30.0)
            return []
        return [{"title": ln[:80], "content": ln[:240], "score": 0.35, "url": f"gbrain:{ln[:80]}", "source": "gbrain"} for r in proc.stdout.splitlines() if (ln := r.strip())][:5] if proc.returncode == 0 else []

    def search_notes(self, query, domains=None):
        return self.search(query, domains=domains)

    def sync_notes_to_cloud(self, remote: str | None = None):
        if not (remote := remote or os.environ.get("KMM_SYNC_REMOTE", "")):
            return {"status": "skipped", "reason": "KMM_SYNC_REMOTE not configured"}
        rname, _, rpath = remote.partition(":")
        res = CloudSyncEngine().sync_to(str(resolve_notes_root()), rname, rpath or "notes")
        return {"status": "ok" if res.returncode == 0 else "error", "returncode": res.returncode, "stderr": getattr(res, "stderr", "")[:300]}


def create_note(title, content, domain="personal", tags=None):
    return NotesRAGManager().create_note(title, content, domain=domain, tags=tags)


def search_notes(query, domains=None):
    return NotesRAGManager().search(query, domains=domains)


def sync_notes_to_cloud(remote: str | None = None):
    return NotesRAGManager().sync_notes_to_cloud(remote=remote)


__all__ = ["NotesRAGManager", "create_note", "search_notes", "sync_notes_to_cloud"]
