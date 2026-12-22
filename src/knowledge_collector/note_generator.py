"""Note generation and knowledge-object persistence for KMM (legacy + Obsidian v0.3 layout)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import yaml

from runtime_support import ensure_directory, render_note_markdown, resolve_notes_root, stable_note_id
from .analysis import analyze_material, dumps_knowledge, render_knowledge_note
from .llm_analyzer import LlmKnowledgeAnalyzer
from .taxonomy import load_taxonomy, resolve_category_with_suggestion, resolve_obsidian_note_path, sanitize_topic_name


class NoteGenerator:
    """Generate readable Markdown notes plus machine-readable knowledge objects."""

    PIPELINE = {
        "step1_collect": {
            "title": "Collect source material",
            "description": "Acquire raw content from web, video, article, document, or other source adapters.",
            "tools": ["WebCollector", "VideoCollector", "ArticleCollector", "DocumentCollector"],
        },
        "step2_analyze": {
            "title": "Analyze knowledge object",
            "description": "Normalize source content and extract concepts, claims, actions, questions, risks, timeline hints, and quality signals.",
            "output": "kmm.knowledge_object.v1",
        },
        "step3_render": {
            "title": "Render readable note",
            "description": "Turn the knowledge object into Markdown while preserving source content.",
        },
        "step4_store": {
            "title": "Store note and knowledge JSON",
            "description": "Write Markdown and JSON under the KMM notes root for sidecar indexing and sync.",
        },
    }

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
    ) -> dict[str, Any]:
        """Generate a structured note and sidecar knowledge object."""
        payload = dict(material or {}) if not isinstance(material, str) else {"content": material}
        if note_title:
            payload["title"] = note_title
        payload.setdefault("source_type", source_type)

        title = str(payload.get("title") or f"{source_type}-note").strip()
        content = str(payload.get("content") or payload.get("material") or payload.get("text") or "")
        if not content.strip():
            raise ValueError("material content is required")

        source_ref = str(payload.get("source_ref") or payload.get("url") or payload.get("path") or "")
        tags = list(payload.get("tags") or ())
        metadata = dict(payload.get("metadata") or {})

        taxonomy_cfg = load_taxonomy() if layout == "obsidian" else None
        if use_llm:
            analyzer = LlmKnowledgeAnalyzer()
            allowed = taxonomy_cfg.allowed_names if taxonomy_cfg else None
            knowledge = analyzer.analyze(payload, source_type=source_type, allowed_categories=allowed).to_dict()
        else:
            knowledge = analyze_material(payload, source_type=source_type)

        knowledge["title"] = title
        knowledge["source_ref"] = source_ref
        if tags:
            knowledge.setdefault("metadata", {})["tags"] = tags

        notes_root = resolve_notes_root()
        if layout == "obsidian":
            assert taxonomy_cfg is not None
            chosen_cat, cat_conf, cat_method = resolve_category_with_suggestion(
                title,
                content,
                requested_category=category,
                suggested_category=knowledge.get("metadata", {}).get("suggested_category"),
                config=taxonomy_cfg,
            )

            topic_name = sanitize_topic_name(str(payload.get("topic") or title))
            note_dir, note_path = resolve_obsidian_note_path(notes_root, chosen_cat, topic_name, config=taxonomy_cfg)
            ensure_directory(note_dir)
            knowledge_path = note_dir / f"{topic_name}.knowledge.json"
            note_id = stable_note_id(topic_name, content)
            rendered = render_obsidian_note(
                title=title,
                topic=topic_name,
                category=chosen_cat,
                category_confidence=cat_conf,
                category_method=cat_method,
                source_type=source_type,
                source_ref=source_ref,
                tags=tags or knowledge.get("keywords", [])[:6],
                knowledge=knowledge,
                references=references or [],
                enrichment=enrichment or {},
                metadata=metadata,
            )
            knowledge.setdefault("metadata", {})["category"] = chosen_cat
            knowledge["metadata"]["topic"] = topic_name
            knowledge["metadata"]["knowledge_object"] = str(knowledge_path)
            note_path.write_text(rendered, encoding="utf-8")
            knowledge_path.write_text(dumps_knowledge(knowledge), encoding="utf-8")
            return {
                "note_id": note_id,
                "note_path": str(note_path),
                "knowledge_path": str(knowledge_path),
                "domain": chosen_cat,
                "category": chosen_cat,
                "category_confidence": cat_conf,
                "category_method": cat_method,
                "topic": topic_name,
                "title": title,
                "analysis": knowledge,
                "markdown": rendered,
            }

        domain = str(payload.get("domain") or "personal")
        rendered_content = render_knowledge_note(knowledge)
        note_id = stable_note_id(title, rendered_content)
        dedup_result = _find_existing_note(notes_root, note_id, knowledge)
        if dedup_result:
            return dedup_result

        note_dir = ensure_directory(notes_root / domain / note_id)
        note_path = note_dir / f"{note_id}.md"
        knowledge_path = note_dir / f"{note_id}.knowledge.json"

        metadata["knowledge_object"] = {
            "schema_version": knowledge["schema_version"],
            "object_id": knowledge["object_id"],
            "path": str(knowledge_path),
            "quality": knowledge.get("quality", {}),
            "keywords": knowledge.get("keywords", []),
        }

        note_path.write_text(
            render_note_markdown(
                title=title,
                content=rendered_content,
                domain=domain,
                source_type=source_type,
                source_ref=source_ref,
                tags=tags,
                metadata=metadata,
            ),
            encoding="utf-8",
        )
        knowledge_path.write_text(dumps_knowledge(knowledge), encoding="utf-8")

        return {
            "note_id": note_id,
            "note_path": str(note_path),
            "knowledge_path": str(knowledge_path),
            "domain": domain,
            "title": title,
            "analysis": knowledge,
        }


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
) -> str:
    """Render an Obsidian-ready Markdown knowledge note with citations and backlinks."""
    wikilinks = enrichment.get("wikilinks") or []
    frontmatter = {
        "title": title,
        "topic": topic,
        "category": category,
        "category_confidence": category_confidence,
        "category_method": category_method,
        "source_type": source_type,
        "source_ref": source_ref,
        "author": metadata.get("author") or metadata.get("uploader") or "",
        "tags": list(dict.fromkeys(str(t) for t in tags if str(t).strip())),
        "related": wikilinks,
        "quality_score": (knowledge.get("quality") or {}).get("score", 0.0),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    lines = [
        "---",
        yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip(),
        "---",
        "",
        f"# {title}",
        "",
        "## 核心结论与摘要",
        knowledge.get("summary") or "暂无摘要。",
        "",
        "## 关键知识点拆解",
    ]
    concepts = knowledge.get("concepts") or []
    if concepts:
        for item in concepts:
            desc = item.get("description") or item.get("evidence") or ""
            lines.append(f"- **{item.get('name', '')}**: {desc}" if desc else f"- **{item.get('name', '')}**")
    else:
        lines.append("- 暂无显著概念提取。")

    lines.extend(["", "## 核心论点与证据"])
    claims = knowledge.get("claims") or []
    if claims:
        for item in claims:
            lines.append(f"- {item.get('text', '')}")
            if item.get("evidence") and item.get("evidence") != item.get("text"):
                lines.append(f"  - 依据: {item['evidence']}")
    else:
        lines.append("- 暂无显著论点。")

    lines.extend(["", "## 参考与引用链接展开"])
    if references:
        for ref in references:
            status = "已抓取" if ref.get("ok") else "仅链接记录"
            ref_title = ref.get("title") or ref.get("url")
            lines.append(f"- [{ref_title}]({ref.get('url', '')}) ({status})")
            if ref.get("summary"):
                lines.append(f"  - 要点: {ref['summary']}")
    else:
        lines.append("- 来源正文未发现高价值外链，或未开启引用展开。")

    lines.extend(["", "## 延伸知识与本地关联"])
    local_related = enrichment.get("local_related") or []
    web_related = enrichment.get("web_related") or []
    if local_related:
        lines.append("### 本地知识库关联")
        for item in local_related:
            lines.append(f"- [[{item['title']}]] ({item.get('source', 'local')}) — {item.get('snippet', '')[:160]}")
    if web_related:
        lines.append("### 联网背景补充")
        for item in web_related:
            lines.append(f"- [{item.get('title', item.get('url', ''))}]({item.get('url', '')}) — {item.get('snippet', '')[:160]}")
    if not local_related and not web_related:
        lines.append("- 暂无额外关联结果。")

    lines.extend(["", "## 待思考问题与行动建议"])
    for q in knowledge.get("open_questions") or []:
        lines.append(f"- ❓ {q}")
    for act in knowledge.get("action_items") or []:
        lines.append(f"- [ ] {act}")
    for risk in knowledge.get("risks") or []:
        lines.append(f"- ⚠ {risk}")
    if not (knowledge.get("open_questions") or knowledge.get("action_items") or knowledge.get("risks")):
        lines.append("- [ ] 复核原始来源并补充个人思考批注。")

    source_text = "\n\n".join(
        block.get("text", "") for block in (knowledge.get("content_blocks") or []) if block.get("text")
    ).strip()
    lines.extend(
        [
            "",
            "## 原始来源与内容档案",
            f"- 原始位置: {source_ref or 'N/A'}",
            f"- 提取器: {metadata.get('extractor', knowledge.get('metadata', {}).get('extractor', 'unknown'))}",
            "",
            source_text,
        ]
    )
    return "\n".join(lines).strip() + "\n"


def generate_note(
    material,
    template: str = "article",
    note_title: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return NoteGenerator().generate(material, source_type=template, note_title=note_title, **kwargs)


def _find_existing_note(notes_root: Path, note_id: str, knowledge: dict[str, Any]) -> dict[str, Any] | None:
    """Return existing note if note_id already exists and knowledge matches."""
    for md_path in sorted(notes_root.rglob(f"{note_id}.md")):
        knowledge_path = md_path.with_suffix(".knowledge.json")
        if knowledge_path.exists():
            try:
                existing_ko = json.loads(knowledge_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if existing_ko.get("object_id") == knowledge.get("object_id"):
                return {
                    "note_id": note_id,
                    "note_path": str(md_path),
                    "knowledge_path": str(knowledge_path),
                    "domain": md_path.parent.parent.name if md_path.parent.parent.resolve() != notes_root.resolve() else "personal",
                    "title": knowledge.get("title", note_id),
                    "analysis": existing_ko,
                    "dedup": True,
                }
    return None
