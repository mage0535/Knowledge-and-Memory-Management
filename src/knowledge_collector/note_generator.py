"""Note generation and atomic knowledge-object persistence (legacy + Obsidian layout)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import threading
from typing import Any

import yaml

from runtime_support import atomic_write_text, ensure_directory, render_note_markdown, resolve_notes_root, stable_note_id
from .analysis import analyze_material, dumps_knowledge, render_knowledge_note
from .llm_analyzer import LlmKnowledgeAnalyzer
from .taxonomy import load_taxonomy, resolve_category_with_suggestion, resolve_obsidian_note_path, sanitize_topic_name

_WRITE_LOCKS_GUARD = threading.Lock()
_WRITE_LOCKS: dict[str, threading.Lock] = {}


def _get_write_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _WRITE_LOCKS_GUARD:
        if len(_WRITE_LOCKS) > 512:
            _WRITE_LOCKS.clear()
        return _WRITE_LOCKS.setdefault(key, threading.Lock())


def _write_note_pair(notes_root: Path, note_path: Path, note_md: str, knowledge_path: Path, ko_json: str) -> None:
    atomic_write_text(note_path, note_md)
    atomic_write_text(knowledge_path, ko_json)
    try:
        from notes_rag.index import invalidate_notes_index
        invalidate_notes_index(notes_root)
    except ImportError:
        pass


def _is_topic_collision(note_path: Path, knowledge_path: Path, *, source_ref: str, object_id: str) -> bool:
    if not note_path.exists():
        return False
    if not knowledge_path.exists():
        return True
    try:
        ko = json.loads(knowledge_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return True
    return not ((ko.get("object_id") and object_id and ko["object_id"] == object_id) or (ko.get("source_ref") and source_ref and ko["source_ref"] == source_ref))


def resolve_obsidian_target(
    notes_root: Path,
    title: str,
    content: str,
    *,
    requested_category: str | None = None,
    suggested_category: str | None = None,
    requested_topic: str | None = None,
    source_ref: str = "",
    object_id: str = "",
    config: Any = None,
    check_collision: bool = True,
) -> tuple[str, float, str, str, str, Path, Path, Path]:
    """Resolve closed-set Obsidian category, collision-safe topic, and file paths."""
    cfg = config or load_taxonomy()
    cat, conf, method = resolve_category_with_suggestion(
        title,
        content,
        requested_category=requested_category,
        suggested_category=suggested_category,
        config=cfg,
    )
    topic = sanitize_topic_name(str(requested_topic or title))
    note_dir, note_path = resolve_obsidian_note_path(notes_root, cat, topic, config=cfg)
    knowledge_path = note_dir / f"{topic}.knowledge.json"
    note_id = stable_note_id(topic, content)
    if check_collision:
        with _get_write_lock(note_path):
            if _is_topic_collision(note_path, knowledge_path, source_ref=source_ref, object_id=object_id):
                topic = sanitize_topic_name(f"{topic[:72]}-{note_id.rsplit('-', 1)[-1][:6]}")
                note_dir, note_path = resolve_obsidian_note_path(notes_root, cat, topic, config=cfg)
                knowledge_path = note_dir / f"{topic}.knowledge.json"
    return cat, conf, method, topic, note_id, note_dir, note_path, knowledge_path


class NoteGenerator:
    def generate(
        self,
        material: dict[str, Any] | str | None,
        source_type: str = "article",
        note_title: str | None = None,
        *,
        use_llm: bool = False,
        layout: str = "legacy",
        category: str | None = None,
        references: list[dict[str, Any]] | None = None,
        enrichment: dict[str, Any] | None = None,
        precomputed_knowledge: dict[str, Any] | None = None,
        compiled_markdown: str = "",
        figures: list[dict[str, Any]] | None = None,
        source_markdown: str = "",
        save_source_archive: bool = True,
        model_used: str = "",
    ) -> dict[str, Any]:
        payload = dict(material or {}) if not isinstance(material, str) else {"content": material}
        if note_title:
            payload["title"] = note_title
        payload.setdefault("source_type", source_type)

        title = str(payload.get("title") or f"{source_type}-note").strip()
        content = str(payload.get("content") or payload.get("material") or payload.get("text") or "")
        if not content.strip():
            raise ValueError("material content is required")
        source_ref = str(payload.get("source_ref") or payload.get("url") or payload.get("path") or "")
        tags, metadata = list(payload.get("tags") or ()), dict(payload.get("metadata") or {})

        taxonomy_cfg = load_taxonomy() if layout == "obsidian" else None
        if precomputed_knowledge is not None:
            knowledge = dict(precomputed_knowledge)
        elif use_llm:
            knowledge = LlmKnowledgeAnalyzer().analyze(payload, source_type=source_type, allowed_categories=taxonomy_cfg.allowed_names if taxonomy_cfg else None).to_dict()
        else:
            knowledge = analyze_material(payload, source_type=source_type)

        knowledge.update({"title": title, "source_ref": source_ref})
        if tags:
            knowledge.setdefault("metadata", {})["tags"] = tags

        notes_root = resolve_notes_root()
        if layout == "obsidian":
            assert taxonomy_cfg is not None
            cat, conf, method, topic, note_id, note_dir, note_path, knowledge_path = resolve_obsidian_target(
                notes_root,
                title,
                content,
                requested_category=category,
                suggested_category=knowledge.get("metadata", {}).get("suggested_category"),
                requested_topic=str(payload.get("topic") or title),
                source_ref=source_ref,
                object_id=str(knowledge.get("object_id") or ""),
                config=taxonomy_cfg,
                check_collision=True,
            )
            raw_src = (
                (source_markdown or "").strip()
                or "\n\n".join(b.get("text", "") for b in (knowledge.get("content_blocks") or []) if b.get("text")).strip()
                or content.strip()
            )
            write_archive = bool(save_source_archive and raw_src)
            source_archive_path = note_dir / "source.md"
            with _get_write_lock(note_path):
                ensure_directory(note_dir)
                rendered = render_obsidian_note(
                    title=title,
                    topic=topic,
                    category=cat,
                    category_confidence=conf,
                    category_method=method,
                    source_type=source_type,
                    source_ref=source_ref,
                    tags=tags or knowledge.get("keywords", [])[:6],
                    knowledge=knowledge,
                    references=references or [],
                    enrichment=enrichment or {},
                    metadata=metadata,
                    compiled_markdown=compiled_markdown,
                    figures=figures or [],
                    model_used=model_used,
                    has_source_archive=write_archive,
                )
                knowledge.setdefault("metadata", {}).update({"category": cat, "topic": topic, "knowledge_object": str(knowledge_path)})
                if model_used:
                    knowledge["metadata"]["model_used"] = model_used
                if write_archive:
                    archive_md = render_source_archive(
                        title=title,
                        topic=topic,
                        source_ref=source_ref,
                        author=str(metadata.get("author") or metadata.get("uploader") or ""),
                        published_at=str(metadata.get("published_at") or metadata.get("created_at") or ""),
                        source_markdown=raw_src,
                        figures=figures or [],
                        extractor=str(metadata.get("extractor", knowledge.get("metadata", {}).get("extractor", "unknown"))),
                    )
                    atomic_write_text(source_archive_path, archive_md)
                    knowledge["metadata"]["source_archive"] = str(source_archive_path)
                _write_note_pair(notes_root, note_path, rendered, knowledge_path, dumps_knowledge(knowledge))
            return {
                "note_id": note_id,
                "note_path": str(note_path),
                "knowledge_path": str(knowledge_path),
                "source_archive_path": str(source_archive_path) if write_archive else "",
                "model_used": model_used,
                "domain": cat,
                "category": cat,
                "category_confidence": conf,
                "category_method": method,
                "topic": topic,
                "title": title,
                "analysis": knowledge,
                "markdown": rendered,
            }

        domain, rendered_content = str(payload.get("domain") or "personal"), render_knowledge_note(knowledge)
        note_id = stable_note_id(title, rendered_content)
        if dedup := _find_existing_note(notes_root, note_id, knowledge):
            return dedup
        note_dir = ensure_directory(notes_root / domain / note_id)
        note_path, knowledge_path = note_dir / f"{note_id}.md", note_dir / f"{note_id}.knowledge.json"
        metadata["knowledge_object"] = {"schema_version": knowledge["schema_version"], "object_id": knowledge["object_id"], "path": str(knowledge_path), "quality": knowledge.get("quality", {}), "keywords": knowledge.get("keywords", [])}
        with _get_write_lock(note_path):
            rendered_md = render_note_markdown(title=title, content=rendered_content, domain=domain, source_type=source_type, source_ref=source_ref, tags=tags, metadata=metadata)
            _write_note_pair(notes_root, note_path, rendered_md, knowledge_path, dumps_knowledge(knowledge))
        return {"note_id": note_id, "note_path": str(note_path), "knowledge_path": str(knowledge_path), "domain": domain, "title": title, "analysis": knowledge}


def _clean_snippet(raw: Any, limit: int = 160) -> str:
    """Strip Markdown heading markers and collapse newlines in enrichment snippets."""
    text = re.sub(r"(?m)^#+\s*", "", str(raw or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _format_figure_block(fig: dict[str, Any]) -> list[str]:
    cap = fig.get("vlm_caption") or fig.get("caption") or f"图{fig.get('index', 1)}"
    rel = str(fig.get("rel_path") or "").strip()
    out = [f"![{cap}]({rel})"] if rel else []
    if vlm_md := str(fig.get("vlm_markdown") or "").strip():
        out.append("")
        out.append(vlm_md)
    return out


def render_source_archive(
    *,
    title: str,
    topic: str,
    source_ref: str,
    author: str = "",
    published_at: str = "",
    source_markdown: str,
    figures: list[dict[str, Any]] | None = None,
    extractor: str = "unknown",
) -> str:
    """Render clean complete original article archive with local assets links."""
    figs = list(figures or ())
    fm: dict[str, Any] = {
        "title": f"{title} — 完整原文存档",
        "parent_note": f"[[{topic}]]",
        "source_ref": source_ref,
        "author": author,
        "published_at": published_at,
        "extractor": extractor,
        "images_count": len(figs),
        "archived_at": datetime.now(timezone.utc).isoformat(),
    }
    lines = [
        "---",
        yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip(),
        "---",
        "",
        f"# {title}（完整原文存档）",
        "",
        f"- 精炼学习笔记: [[{topic}|← 返回精炼知识笔记]]",
        f"- 原文链接: {source_ref or 'N/A'}",
        f"- 作者/发布: {author or '未知'} | {published_at or '未知'}",
        f"- 提取引擎: {extractor}",
        "",
        "---",
        "",
        source_markdown.strip(),
    ]
    unembedded = [f for f in figs if f.get("rel_path") and f["rel_path"] not in source_markdown]
    if unembedded:
        lines.extend(["", "## 🖼️ 其余采集配图"])
        for fig in unembedded:
            lines.extend(["", *_format_figure_block(fig)])
    return "\n".join(lines).strip() + "\n"


def render_obsidian_note(
    *,
    title: str,
    topic: str,
    category: str,
    category_confidence: float,
    category_method: str,
    source_type: str,
    source_ref: str,
    tags: list[str],
    knowledge: dict[str, Any],
    references: list[dict[str, Any]],
    enrichment: dict[str, Any],
    metadata: dict[str, Any],
    compiled_markdown: str = "",
    figures: list[dict[str, Any]] | None = None,
    model_used: str = "",
    has_source_archive: bool = False,
) -> str:
    figs = list(figures or ())
    vlm_n = sum(1 for f in figs if f.get("vlm_caption") or f.get("vlm_markdown"))
    fm: dict[str, Any] = {
        "title": title, "topic": topic, "category": category, "category_confidence": category_confidence,
        "category_method": category_method, "source_type": source_type, "source_ref": source_ref,
        "author": metadata.get("author") or metadata.get("uploader") or "",
        "tags": list(dict.fromkeys(str(t) for t in tags if str(t).strip())),
        "related": enrichment.get("wikilinks") or [],
        "quality_score": (knowledge.get("quality") or {}).get("score", 0.0),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if model_used:
        fm["model_used"] = model_used
    if figs:
        fm["images_count"] = len(figs)
    if vlm_n:
        fm["vlm_diagrams"] = vlm_n
    if has_source_archive:
        fm["source_archive"] = "[[source]]"

    extractor_name = str(metadata.get("extractor", knowledge.get("metadata", {}).get("extractor", "unknown")))
    if compiled_markdown.strip():
        body = compiled_markdown.strip()
        lines = ["---", yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip(), "---", "", f"# {title}", "", body]
        unembedded = [f for f in figs if f.get("rel_path") and f["rel_path"] not in body]
        if unembedded:
            lines.extend(["", "## 🖼️ 补充配图与视觉解析"])
            for fig in unembedded:
                lines.extend(["", *_format_figure_block(fig)])
        lines.extend(["", "## 📎 原始出处与完整档案", f"- 原文链接: {source_ref or 'N/A'}", f"- 提取引擎: {extractor_name}"])
        if model_used:
            lines.append(f"- 编译模型: {model_used}")
        if has_source_archive:
            lines.append("- 完整原文归档: [[source|查看完整带图原文存档]]")
        return "\n".join(lines).strip() + "\n"

    lines = ["---", yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip(), "---", "", f"# {title}", "", "## 核心结论与摘要", knowledge.get("summary") or "暂无摘要。", "", "## 关键知识点拆解"]
    concepts = knowledge.get("concepts") or []
    lines.extend((f"- **{c.get('name', '')}**: {d}" if (d := c.get("description") or c.get("evidence") or "") else f"- **{c.get('name', '')}**") for c in concepts) if concepts else lines.append("- 暂无显著概念提取。")
    lines.extend(["", "## 核心论点与证据"])
    if claims := (knowledge.get("claims") or []):
        for c in claims:
            lines.append(f"- {c.get('text', '')}")
            if c.get("evidence") and c.get("evidence") != c.get("text"):
                lines.append(f"  - 依据: {c['evidence']}")
    else:
        lines.append("- 暂无显著论点。")
    lines.extend(["", "## 参考与引用链接展开"])
    if references:
        for r in references:
            lines.append(f"- [{r.get('title') or r.get('url')}]({r.get('url', '')}) ({'已抓取' if r.get('ok') else '仅链接记录'})")
            if r.get("summary"):
                lines.append(f"  - 要点: {r['summary']}")
    else:
        lines.append("- 来源正文未发现高价值外链，或未开启引用展开。")
    lines.extend(["", "## 延伸知识与本地关联"])
    local_rel, web_rel = enrichment.get("local_related") or [], enrichment.get("web_related") or []
    if local_rel:
        lines.extend(["### 本地知识库关联", *(f"- [[{i['title']}]] ({i.get('source', 'local')}) — {_clean_snippet(i.get('snippet', ''))}" for i in local_rel)])
    if web_rel:
        lines.extend(["### 联网背景补充", *(f"- [{i.get('title', i.get('url', ''))}]({i.get('url', '')}) — {_clean_snippet(i.get('snippet', ''))}" for i in web_rel)])
    if not local_rel and not web_rel:
        lines.append("- 暂无额外关联结果。")
    lines.extend(["", "## 待思考问题与行动建议", *(f"- ❓ {q}" for q in knowledge.get("open_questions") or []), *(f"- [ ] {a}" for a in knowledge.get("action_items") or []), *(f"- ⚠ {r}" for r in knowledge.get("risks") or [])])
    if not (knowledge.get("open_questions") or knowledge.get("action_items") or knowledge.get("risks")):
        lines.append("- [ ] 复核原始来源并补充个人思考批注。")
    src_text = "\n\n".join(b.get("text", "") for b in (knowledge.get("content_blocks") or []) if b.get("text")).strip()
    lines.extend(["", "## 原始来源与内容档案", f"- 原始位置: {source_ref or 'N/A'}", f"- 提取器: {extractor_name}"])
    if has_source_archive and (figs or len(src_text) > 1500):
        lines.append("- 完整原文归档: [[source|查看完整带图原文存档]]")
        for fig in figs[:8]:
            lines.extend(["", *_format_figure_block(fig)])
    else:
        if has_source_archive:
            lines.append("- 完整原文归档: [[source|查看完整带图原文存档]]")
        lines.extend(["", src_text])
    return "\n".join(lines).strip() + "\n"


def generate_note(material, template: str = "article", note_title: str | None = None, **kwargs: Any) -> dict[str, Any]:
    return NoteGenerator().generate(material, source_type=template, note_title=note_title, **kwargs)


def _find_existing_note(notes_root: Path, note_id: str, knowledge: dict[str, Any]) -> dict[str, Any] | None:
    for md_path in sorted(notes_root.rglob(f"{note_id}.md")):
        kp = md_path.with_suffix(".knowledge.json")
        if kp.exists():
            try:
                ko = json.loads(kp.read_text(encoding="utf-8"))
                if ko.get("object_id") == knowledge.get("object_id"):
                    dom = md_path.parent.parent.name if md_path.parent.parent.resolve() != notes_root.resolve() else "personal"
                    return {"note_id": note_id, "note_path": str(md_path), "knowledge_path": str(kp), "domain": dom, "title": knowledge.get("title", note_id), "analysis": ko, "dedup": True}
            except (json.JSONDecodeError, OSError):
                continue
    return None
