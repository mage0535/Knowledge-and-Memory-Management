"""Incremental SQLite WAL + FTS5 local note index for sub-millisecond recall."""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_SCHEMA_VER = "v2_cjk_bigram"
_INDEX_LOCK = threading.Lock()
_INDEXES: dict[str, "LocalNotesIndex"] = {}


def _cjk_bigrams(text: str, *, max_chars: int = 50000) -> list[str]:
    out: list[str] = []
    for run in _CJK_RUN_RE.findall((text or "")[:max_chars]):
        out.extend(run[i : i + 2] for i in range(len(run) - 1))
    return out


def _fts_text(text: str) -> str:
    raw = text or ""
    if not (bgs := _cjk_bigrams(raw)):
        return raw
    return f"{raw}\n{' '.join(bgs)}"


def escape_fts_query(query: str, max_terms: int = 8, *, expand_cjk_bigrams: bool = False) -> str:
    if not expand_cjk_bigrams:
        return " ".join(f'"{t}"' for t in _TOKEN_RE.findall(query or "")[:max_terms] if t)
    tokens: list[str] = []
    seen: set[str] = set()
    for t in _TOKEN_RE.findall(query or ""):
        items = _cjk_bigrams(t, max_chars=256) if _CJK_RUN_RE.fullmatch(t) else [t]
        for tok in items:
            if tok and tok not in seen:
                seen.add(tok)
                tokens.append(tok)
                if len(tokens) >= max_terms:
                    return " ".join(f'"{x}"' for x in tokens)
    return " ".join(f'"{x}"' for x in tokens)


def default_index_path(notes_root: Path) -> Path:
    """Place FTS5 index outside notes_root so cloud sync never touches .sqlite3 files."""
    resolved = notes_root.resolve()
    parent = resolved.parent if resolved.parent != resolved else resolved
    return parent / ".kmm_fts.sqlite3"


def get_notes_index(notes_root: Path) -> "LocalNotesIndex":
    db_path, key = default_index_path(notes_root), f"{notes_root.resolve()}|{default_index_path(notes_root)}"
    with _INDEX_LOCK:
        if len(_INDEXES) > 16:
            _INDEXES.clear()
        if (idx := _INDEXES.get(key)) is None:
            idx = _INDEXES[key] = LocalNotesIndex(notes_root.resolve(), db_path)
        return idx


def invalidate_notes_index(notes_root: Path | None = None) -> None:
    with _INDEX_LOCK:
        prefix = f"{notes_root.resolve()}|" if notes_root is not None else ""
        for key, idx in _INDEXES.items():
            if not prefix or key.startswith(prefix):
                idx.invalidate()


def _domain_sql(col: str, domains: list[str], params: list[Any]) -> str:
    if not domains:
        return ""
    for d in domains:
        params.extend([d, f"{d}/%"])
    return " AND (" + " OR ".join(f"{col} = ? OR {col} LIKE ?" for _ in domains) + ")"


class LocalNotesIndex:
    def __init__(self, notes_root: Path, db_path: Path, *, sync_ttl: float = 1.5) -> None:
        self.notes_root, self.db_path, self.sync_ttl = notes_root, db_path, sync_ttl
        self._lock, self._last_sync_at = threading.Lock(), 0.0
        self._known_meta: dict[str, tuple[int, int]] = {}
        self._init_schema()

    def invalidate(self) -> None:
        with self._lock:
            self._last_sync_at = 0.0

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS docs (id INTEGER PRIMARY KEY AUTOINCREMENT, rel_path TEXT UNIQUE NOT NULL, abs_path TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, title TEXT NOT NULL, category TEXT NOT NULL, content TEXT NOT NULL);"
                "CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(title, category, content, tokenize='unicode61');"
            )
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_ver'").fetchone()
            if (row["value"] if row else "") != _SCHEMA_VER:
                conn.executescript("DELETE FROM docs; DELETE FROM docs_fts;")
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_ver', ?)", (_SCHEMA_VER,))
                self._known_meta = {}
            else:
                self._known_meta = {r["rel_path"]: (int(r["mtime_ns"]), int(r["size"])) for r in conn.execute("SELECT rel_path, mtime_ns, size FROM docs")}

    def _scan_markdown_files(self) -> dict[str, tuple[Path, int, int, str]]:
        if not self.notes_root.exists():
            return {}
        found, stack = {}, [self.notes_root]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        if entry.name.startswith("."):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".md") and entry.name != "source.md":
                            p = Path(entry.path)
                            rel = p.relative_to(self.notes_root).as_posix()
                            st = entry.stat(follow_symlinks=False)
                            found[rel] = (p, int(st.st_mtime_ns), int(st.st_size), rel.split("/", 1)[0] if "/" in rel else "")
            except OSError:
                continue
        return found

    def sync(self, *, force: bool = False) -> None:
        with self._lock:
            now = time.monotonic()
            if not force and (now - self._last_sync_at) < self.sync_ttl and self._known_meta:
                return
            current = self._scan_markdown_files()
            removed = [rel for rel in self._known_meta if rel not in current]
            changed = [(rel, info) for rel, info in current.items() if self._known_meta.get(rel) != (info[1], info[2])]
            if not removed and not changed:
                self._last_sync_at = now
                return

            with closing(self._connect()) as conn, conn:
                for rel in removed:
                    if (row := conn.execute("SELECT id FROM docs WHERE rel_path = ?", (rel,)).fetchone()) is not None:
                        conn.execute("DELETE FROM docs_fts WHERE rowid = ?", (row["id"],))
                        conn.execute("DELETE FROM docs WHERE id = ?", (row["id"],))
                    self._known_meta.pop(rel, None)
                for rel, (path, mtime_ns, size, cat) in changed:
                    text, title = path.read_text(encoding="utf-8", errors="replace"), path.stem
                    if (existing := conn.execute("SELECT id FROM docs WHERE rel_path = ?", (rel,)).fetchone()) is not None:
                        doc_id = int(existing["id"])
                        conn.execute("UPDATE docs SET abs_path=?, mtime_ns=?, size=?, title=?, category=?, content=? WHERE id=?", (str(path), mtime_ns, size, title, cat, text, doc_id))
                        conn.execute("DELETE FROM docs_fts WHERE rowid = ?", (doc_id,))
                    else:
                        doc_id = int(conn.execute("INSERT INTO docs(rel_path, abs_path, mtime_ns, size, title, category, content) VALUES (?, ?, ?, ?, ?, ?, ?)", (rel, str(path), mtime_ns, size, title, cat, text)).lastrowid)
                    conn.execute("INSERT INTO docs_fts(rowid, title, category, content) VALUES (?, ?, ?, ?)", (doc_id, _fts_text(title), _fts_text(cat), _fts_text(text)))
                    self._known_meta[rel] = (mtime_ns, size)
            self._last_sync_at = time.monotonic()

    def search(self, query: str, *, domains: list[str] | None = None, limit: int = 20) -> list[dict[str, Any]]:
        self.sync()
        if not (raw_q := (query or "").strip()):
            return []
        doms = [str(d).strip("/") for d in (domains or ()) if str(d).strip()]
        rows: list[sqlite3.Row] = []

        with closing(self._connect()) as conn, conn:
            if fts_expr := escape_fts_query(raw_q, max_terms=12, expand_cjk_bigrams=True):
                try:
                    params: list[Any] = [fts_expr]
                    sql = f"SELECT d.title, d.abs_path, d.rel_path, d.content, bm25(docs_fts) AS rank_score FROM docs_fts f JOIN docs d ON f.rowid = d.id WHERE docs_fts MATCH ?{_domain_sql('d.rel_path', doms, params)} ORDER BY rank_score LIMIT ?"
                    rows = conn.execute(sql, [*params, limit]).fetchall()
                except sqlite3.Error:
                    rows = []
            if len(rows) < min(limit, 5):
                toks = [t.lower() for t in _TOKEN_RE.findall(raw_q) if len(t) >= 2] or [raw_q.lower()]
                lf = f"%{raw_q.lower()}%"
                params = [lf, lf, *(x for t in toks[:4] for x in (f"%{t}%", f"%{t}%"))]
                cond = " OR ".join("lower(title) LIKE ? OR lower(content) LIKE ?" for _ in range(1 + len(toks[:4])))
                sql = f"SELECT title, abs_path, rel_path, content FROM docs WHERE ({cond}){_domain_sql('rel_path', doms, params)} LIMIT ?"
                seen = {r["abs_path"] for r in rows}
                rows.extend(r for r in conn.execute(sql, [*params, limit]).fetchall() if r["abs_path"] not in seen)

        tokens_l, q_l, results = [t.lower() for t in _TOKEN_RE.findall(raw_q) if len(t) >= 2], raw_q.lower(), []
        for row in rows:
            text, text_l = row["content"], row["content"].lower()
            idx = text_l.find(q_l)
            if idx < 0 and tokens_l:
                idx = next((pos for t in tokens_l if (pos := text_l.find(t)) >= 0), 0)
            snippet = text[max(0, idx - 80) : max(0, idx - 80) + 220].strip()
            if q_l in text_l or q_l in row["title"].lower():
                score = 1.0
            else:
                hits = sum(1 for t in tokens_l if t in text_l or t in row["title"].lower())
                if not hits:
                    continue
                score = round(min(0.95, 0.65 + 0.3 * (hits / max(len(tokens_l), 1))), 3)
            results.append({"title": row["title"], "content": snippet, "score": score, "url": row["abs_path"], "source": "local_note"})
        return sorted(results, key=lambda item: item["score"], reverse=True)[:limit]
