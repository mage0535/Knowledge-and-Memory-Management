"""Deterministic query preprocessing for KMM retrieval."""

from __future__ import annotations

import re
from typing import Any

SYNONYM_MAP_EN = {
    "memory": ["recall", "remember", "retention", "storage", "context"],
    "retrieval": ["recall", "search", "retrieve", "lookup", "fetch"],
    "agent": ["assistant", "bot", "ai", "llm agent", "copilot"],
    "knowledge": ["information", "data", "content", "facts"],
    "search": ["query", "find", "retrieve", "lookup"],
    "graph": ["network", "knowledge graph", "linked", "relation"],
    "note": ["document", "markdown", "record", "entry", "file"],
    "sync": ["synchronize", "replicate", "mirror", "copy", "backup"],
    "video": ["clip", "recording", "media", "stream"],
    "document": ["file", "pdf", "report", "paper", "article"],
    "book": ["ebook", "publication", "volume", "title"],
    "python": ["code", "script", "program", "module"],
    "api": ["interface", "endpoint", "service"],
    "error": ["bug", "issue", "failure", "exception", "fault"],
    "performance": ["speed", "latency", "throughput", "efficiency", "fast"],
    "security": ["privacy", "safe", "protected", "encryption", "authentication"],
    "install": ["setup", "deploy", "configure", "bootstrap"],
    "pipeline": ["workflow", "process", "chain", "sequence"],
    "model": ["llm", "large language model", "neural", "gpt", "transformer"],
}
SYNONYM_MAP_ZH = {
    "记忆": ["recall", "remember", "memory", "context"], "知识": ["knowledge", "information", "knowledge base", "content"],
    "笔记": ["note", "document", "markdown", "record"], "搜索": ["search", "query", "find", "retrieve"],
    "采集": ["collect", "fetch", "capture", "ingest"], "视频": ["video", "clip", "media", "recording"],
    "文档": ["document", "file", "paper", "report"], "同步": ["sync", "synchronize", "backup", "mirror"],
    "书籍": ["book", "publication", "ebook"], "模型": ["model", "llm", "gpt"], "管道": ["pipeline", "workflow", "process"],
}
ENTITY_PATTERNS = {
    "url": re.compile(r"https?://[^\s>]+"),
    "file_path": re.compile(r"(?:[A-Za-z]:)?(?:/[^\s:]+)+\.\w{2,5}"),
    "python_module": re.compile(r"\b[a-z_][a-z0-9_]*\.py\b", re.IGNORECASE),
    "version": re.compile(r"\bv?\d+\.\d+(?:\.\d+)*(?:[a-z]\w*)?\b", re.IGNORECASE),
    "date": re.compile(r"\b\d{4}[-/]\d{2}[-/]\d{2}\b|\bQ[1-4]\s*\d{4}\b", re.IGNORECASE),
    "email": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b", re.IGNORECASE),
}


def detect_language(query: str) -> str:
    cjk = sum(1 for c in query if "\u3400" <= c <= "\u9fff")
    latin = sum(1 for c in query if c.isascii() and c.isalpha())
    return "zh" if (cjk and cjk >= latin * 0.2) else ("en" if latin else "unknown")


def _tokenize(query: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"[\u4e00-\u9fff]+|[A-Za-z][A-Za-z0-9_]*", query)))


def expand_query(query: str, max_expansions: int = 6) -> list[str]:
    smap = SYNONYM_MAP_ZH if detect_language(query) == "zh" else SYNONYM_MAP_EN
    expanded = [syn for tok in _tokenize(query) for syn in smap.get(tok.lower(), ())[:3]]
    return ([query] + [f"{query} {s}" for s in dict.fromkeys(expanded)][:max_expansions]) if expanded else [query]


def extract_entities(query: str) -> list[dict[str, Any]]:
    entities = [{"type": t, "value": m.group(0), "start": m.start(), "end": m.end()} for t, pat in ENTITY_PATTERNS.items() for m in pat.finditer(query)]
    return sorted(entities, key=lambda e: e["start"])


def preprocess_query(query: str, language_hint: str = "") -> dict:
    return {"original": query, "language": language_hint or detect_language(query), "entities": extract_entities(query), "expansions": expand_query(query), "tokens": _tokenize(query)}
