"""Deterministic knowledge analysis and relation extraction (KMM v0.4.0)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Iterable

from runtime_support import slugify

SCHEMA_VERSION = "kmm.knowledge_object.v1"
SCHEMA_VERSIONS = [SCHEMA_VERSION]
STOPWORDS = {
    "about", "after", "again", "and", "also", "because", "before", "between", "could", "for", "from", "have",
    "into", "more", "must", "only", "should", "than", "that", "the", "their", "there", "these", "this", "through",
    "with", "without", "would", "your", "http", "https", "www", "com", "org", "net", "html", "htm", "status",
    "index", "utm", "amp",
}
ACTION_MARKERS = ("todo", "action", "next", "should", "must", "need to", "needs to", "recommended", "建议", "需要", "下一步", "必须")
RISK_MARKERS = ("risk", "issue", "problem", "fail", "missing", "blocked", "uncertain", "limitation", "风险", "问题", "失败", "缺失", "不确定")
CLAIM_MARKERS = (" is ", " are ", " was ", " were ", " means ", " enables ", " supports ", " should ", " must ", " can ", "为", "是", "支持", "能够", "可以")
RELATION_MARKERS = ("uses", "depends on", "relates to", "implements", "extends", "provides", "requires", "supports", "integrates with", "calls", "delegates to", "composes", "contains", "references", "links to", "connects to", "使用", "依赖", "调用", "集成", "继承", "实现")
_DATE_RE = re.compile(r"\b(?:20\d{2}|19\d{2})(?:[-/.年](?:0?[1-9]|1[0-2]))?(?:[-/.月](?:0?[1-9]|[12]\d|3[01]))?")


@dataclass
class ContentBlock:
    type: str
    text: str
    order: int = 0
    source_ref: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class KnowledgeObject:
    schema_version: str
    object_id: str
    title: str
    source_type: str
    source_ref: str
    language: str
    summary: str
    keywords: list[str]
    concepts: list[dict[str, Any]]
    claims: list[dict[str, Any]]
    action_items: list[str]
    open_questions: list[str]
    risks: list[str]
    timeline: list[dict[str, str]]
    content_blocks: list[dict[str, Any]]
    quality: dict[str, Any]
    created_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_material(material: dict[str, Any] | str | None, source_type: str = "article") -> dict[str, Any]:
    pl = {} if material is None else ({"content": material} if isinstance(material, str) else dict(material))
    content = str(pl.get("content") or pl.get("material") or pl.get("text") or "")
    title = str(pl.get("title") or pl.get("name") or f"{source_type}-note").strip() or f"{source_type}-note"
    pl.update({"title": title, "content": content, "source_type": str(pl.get("source_type") or source_type), "source_ref": str(pl.get("source_ref") or pl.get("url") or pl.get("path") or ""), "metadata": dict(pl.get("metadata") or {})})
    pl["content_blocks"] = _coerce_blocks(pl)
    return pl


def analyze_material(material: dict[str, Any] | str | None, source_type: str = "article") -> dict[str, Any]:
    return KnowledgeAnalyzer().analyze(material, source_type=source_type).to_dict()


def render_knowledge_note(knowledge: dict[str, Any], *, include_source: bool = True) -> str:
    bullet = lambda items: [f"- {i}" for i in items if str(i).strip()] or ["- None detected."]
    lines = [f"# {knowledge['title']}", "", "## Executive Summary", knowledge.get("summary") or "No summary available.", "", "## Key Concepts", *bullet(i["name"] for i in knowledge.get("concepts") or []), "", "## Claims And Evidence"]
    if claims := (knowledge.get("claims") or []):
        for c in claims:
            lines.append(f"- {c['text']}")
            if c.get("evidence"):
                lines.append(f"  Evidence: {c['evidence']}")
    else:
        lines.append("- None detected.")
    for h, k in (("Action Items", "action_items"), ("Open Questions", "open_questions"), ("Risks And Gaps", "risks")):
        lines.extend(["", f"## {h}", *bullet(knowledge.get(k) or [])])
    if tl := (knowledge.get("timeline") or []):
        lines.extend(["", "## Timeline", *(f"- {i['date']}: {i['text']}" for i in tl)])
    q = knowledge.get("quality") or {}
    lines.extend(["", "## Retrieval Metadata", f"- Language: {knowledge.get('language', 'unknown')}", f"- Keywords: {', '.join(knowledge.get('keywords') or []) or 'none'}", f"- Quality score: {q.get('score', 0)}", f"- Extraction confidence: {q.get('confidence', 'unknown')}"])
    if include_source:
        lines.extend(["", "## Source Content", "\n\n".join(b.get("text", "") for b in knowledge.get("content_blocks") or [] if b.get("text")).strip()])
    return "\n".join(lines).strip() + "\n"


class KnowledgeAnalyzer:
    def analyze(self, material: dict[str, Any] | str | None, source_type: str = "article") -> KnowledgeObject:
        pl = normalize_material(material, source_type=source_type)
        blocks = pl["content_blocks"]
        text = "\n\n".join(b.text for b in blocks if b.text).strip()
        sents, kws = _split_sentences(text), _keywords(text, limit=12)
        claims = _claims(sents)
        return KnowledgeObject(
            schema_version=SCHEMA_VERSION, object_id=_object_id(pl["title"], text, pl["source_ref"]),
            title=pl["title"], source_type=pl["source_type"], source_ref=pl["source_ref"], language=_detect_language(text),
            summary=_summary(sents, kws), keywords=kws,
            concepts=[{"name": kw, "evidence": next((s[:240] for s in sents if kw in s.lower()), ""), "weight": 1.0} for kw in kws[:10]],
            claims=claims, action_items=_marked_sentences(sents, ACTION_MARKERS, 8),
            open_questions=[s for s in sents if "?" in s or "？" in s][:8],
            risks=_marked_sentences(sents, RISK_MARKERS, 8), timeline=_timeline(sents),
            content_blocks=[asdict(b) for b in blocks], quality=_quality(text, blocks, claims, kws),
            created_at=datetime.now(timezone.utc).isoformat(), metadata=pl["metadata"],
        )


def _coerce_blocks(pl: dict[str, Any]) -> list[ContentBlock]:
    blocks = []
    for idx, i in enumerate(pl.get("content_blocks") or ()):
        if isinstance(i, ContentBlock):
            blocks.append(i)
        elif isinstance(i, dict) and (txt := str(i.get("text") or i.get("content") or "").strip()):
            blocks.append(ContentBlock(type=str(i.get("type") or "text"), text=txt, order=int(i.get("order", idx)), source_ref=str(i.get("source_ref") or pl.get("source_ref") or ""), metadata=dict(i.get("metadata") or {})))
    return blocks or [ContentBlock(type=str(pl.get("source_type") or "text"), text=str(pl.get("content") or ""), order=0, source_ref=str(pl.get("source_ref") or ""), metadata=dict(pl.get("metadata") or {}))]


def _split_sentences(text: str) -> list[str]:
    return [c for raw in re.split(r"(?<=[.!?。！？])\s+|\n+", text) if len(c := re.sub(r"\s+", " ", raw).strip(" -\t")) >= 8][:80]


def _detect_language(text: str) -> str:
    if not text.strip():
        return "unknown"
    cjk, latin = len(re.findall(r"[\u4e00-\u9fff]", text)), len(re.findall(r"[A-Za-z]", text))
    return "zh" if (cjk and cjk >= latin * 0.3) else ("en" if latin else "unknown")


def _keywords(text: str, limit: int) -> list[str]:
    cleaned = re.sub(r"https?://\S+", " ", text or "")
    counts: dict[str, int] = {}
    for tok in re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}|[\u4e00-\u9fff]{2,}", cleaned.lower()):
        if tok not in STOPWORDS:
            counts[tok] = counts.get(tok, 0) + 1
    return [t for t, _ in sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:limit]]


def _claims(sents: list[str]) -> list[dict[str, Any]]:
    return [{"text": s[:300], "evidence": s[:300], "confidence": 0.62} for s in sents if any(m in f" {s.lower()} " or m in s for m in CLAIM_MARKERS)][:10]


def _marked_sentences(sents: list[str], markers: Iterable[str], limit: int) -> list[str]:
    return [s[:300] for s in sents if any(m in s.lower() or m in s for m in markers)][:limit]


def _timeline(sents: list[str]) -> list[dict[str, str]]:
    return [{"date": m.group(0), "text": s[:240]} for s in sents if (m := _DATE_RE.search(s))][:8]


def _summary(sents: list[str], kws: list[str]) -> str:
    if not sents:
        return "No analyzable source content was provided."
    ranked = sorted(((sum(1 for kw in kws[:8] if kw in s.lower()), -i, i, s) for i, s in enumerate(sents[:30])), reverse=True)[:3]
    return " ".join(x[3] for x in sorted(ranked, key=lambda x: x[2]))


def _quality(text: str, blocks: list[ContentBlock], claims: list[dict[str, Any]], kws: list[str]) -> dict[str, Any]:
    chars = len(text)
    score = round(min(1.0, (0.3 if chars >= 120 else 0) + (0.2 if blocks else 0) + (0.25 if claims else 0) + (0.15 if len(kws) >= 3 else 0) + (0.1 if chars >= 1000 else 0)), 2)
    return {"score": score, "confidence": "high" if score >= 0.75 else "medium" if score >= 0.45 else "low", "char_count": chars, "block_count": len(blocks), "claim_count": len(claims), "keyword_count": len(kws)}


def _object_id(title: str, text: str, source_ref: str) -> str:
    return f"ko-{slugify(title)}-{hashlib.sha256(f'{title}\n{source_ref}\n{text}'.encode('utf-8')).hexdigest()[:16]}"


def dumps_knowledge(knowledge: dict[str, Any]) -> str:
    return json.dumps(knowledge, ensure_ascii=False, indent=2, sort_keys=True)


def migrate_knowledge_object(obj: dict[str, Any], target_version: str) -> dict[str, Any]:
    cur = obj.get("schema_version", SCHEMA_VERSION)
    if cur == target_version:
        return obj
    if cur in SCHEMA_VERSIONS and target_version in SCHEMA_VERSIONS:
        return {**obj, "schema_version": target_version}
    raise ValueError(f"No migration path from {cur} to {target_version}. Supported versions: {SCHEMA_VERSIONS}")


def extract_relations(knowledge: dict[str, Any]) -> list[dict[str, Any]]:
    names = {c.get("name", "").lower() for c in knowledge.get("concepts", []) if c.get("name")}
    if not names:
        return []
    rels = []
    for c in knowledge.get("claims", []):
        if len(txt := c.get("text", "")) < 10:
            continue
        tl = txt.lower()
        for m in RELATION_MARKERS:
            if (idx := tl.find(m)) >= 0:
                src = next((n for n in names if n in txt[:idx].lower()), next(iter(names)))
                dst = next((n for n in names if n in txt[idx + len(m):].lower()), next(iter(names)))
                if src != dst:
                    rels.append({"source": src, "target": dst, "relation": m, "evidence": txt[:200], "confidence": c.get("confidence", 0.5)})
    return rels[:30]
