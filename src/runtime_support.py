"""Shared runtime helpers, atomic IO, and context path guardrails for KMM."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Iterable, Iterator

import yaml

_HTTP_CONTEXT = threading.local()


def is_http_context() -> bool:
    return bool(getattr(_HTTP_CONTEXT, "active", False))


@contextlib.contextmanager
def http_request_context(active: bool = True) -> Iterator[None]:
    prev = getattr(_HTTP_CONTEXT, "active", False)
    _HTTP_CONTEXT.active = active
    try:
        yield
    finally:
        _HTTP_CONTEXT.active = prev


def validate_local_path_for_context(raw_path: str) -> Path:
    resolved = Path(raw_path).expanduser().resolve()
    if not is_http_context():
        return resolved
    if not (raw_roots := os.environ.get("KMM_ALLOWED_LOCAL_ROOTS", "").strip()):
        raise PermissionError("Local file ingestion is disabled over HTTP (KMM_ALLOWED_LOCAL_ROOTS not set)")
    for entry in (e.strip() for e in raw_roots.split(",") if e.strip()):
        if resolved.is_relative_to(Path(entry).expanduser().resolve()):
            return resolved
    raise PermissionError(f"Local path is outside KMM_ALLOWED_LOCAL_ROOTS: {raw_path}")


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def resolve_agent_home() -> Path:
    raw = os.environ.get("AGENT_HOME") or os.environ.get("HERMES_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".hermes"


def resolve_knowledge_root() -> Path:
    raw = os.environ.get("KMM_DATA_DIR")
    return Path(raw).expanduser() if raw else resolve_agent_home() / "knowledge"


def resolve_notes_root() -> Path:
    if explicit := os.environ.get("KMM_NOTES_DIR"):
        return Path(explicit).expanduser()
    cands = [resolve_knowledge_root() / "notes", Path.home() / "knowledge" / "notes"]
    return next((c for c in cands if c.exists()), cands[0])


def ensure_directory(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def slugify(value: str) -> str:
    text = re.sub(r"-{2,}", "-", re.sub(r"[^\w\u4e00-\u9fff-]+", "-", (value or "").strip().lower())).strip("-")
    return text or "note"


def stable_note_id(title: str, content: str) -> str:
    return f"note-{slugify(title)}-{hashlib.sha256(f'{title}\n{content}'.encode('utf-8')).hexdigest()[:12]}"


@dataclass
class CollectionResult:
    source_type: str
    title: str
    content_preview: str
    url: str = ""
    note_path: str = ""
    gbrain_slug: str = ""
    extractor: str = ""
    metadata: dict[str, object] = field(default_factory=dict)
    subtitles: list[str] = field(default_factory=list)
    frames: list[str] = field(default_factory=list)


def render_note_markdown(*, title: str, content: str, domain: str, source_type: str, source_ref: str = "", tags: Iterable[str] | None = None, metadata: dict[str, object] | None = None) -> str:
    fm = {"title": title, "domain": domain, "source_type": source_type, "source_ref": source_ref, "tags": list(tags or ()), "metadata": dict(metadata or {})}
    return f"---\n{yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()}\n---\n\n{content.strip()}\n"
