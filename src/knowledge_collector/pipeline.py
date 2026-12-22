"""Unified end-to-end knowledge ingestion pipeline (KMM v0.3.0)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from runtime_support import resolve_notes_root
from .citation_expander import expand_citations, extract_candidate_citations
from .document import DocumentCollector, DocumentConverter
from .knowledge_enricher import enrich_knowledge
from .note_generator import NoteGenerator, render_obsidian_note
from .taxonomy import (
    load_taxonomy,
    resolve_category_with_suggestion,
    resolve_obsidian_note_path,
    sanitize_topic_name,
    validate_remote_target,
)
from .video import detect_platform, fetch_video_material
from .web import fetch_url_material


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".mp3", ".m4a", ".wav"}


def detect_source_kind(url_or_path: str) -> str:
    raw = (url_or_path or "").strip()
    if not raw:
        raise ValueError("url_or_path is required")
    if raw.startswith(("http://", "https://")):
        if detect_platform(raw) != "generic":
            return "video"
        parsed = urlparse(raw)
        suffix = Path(parsed.path).suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            return "video"
        return "web"
    p = Path(raw).expanduser()
    if p.suffix.lower() in VIDEO_EXTENSIONS:
        return "video"
    if p.exists() or DocumentConverter.is_supported(str(p)):
        return "document"
    return "text"


def _extract_material(
    url_or_path: str,
    *,
    source_kind: str,
    strategy: str = "auto",
    include_keyframes: bool = False,
) -> dict[str, Any]:
    if source_kind == "video":
        return fetch_video_material(
            url_or_path,
            extract_subtitles_flag=(strategy != "metadata_only"),
            use_asr=(strategy != "metadata_only"),
            include_keyframes=include_keyframes,
        )
    if source_kind == "document":
        doc = DocumentCollector().collect(url_or_path)
        return {
            "title": doc.title,
            "content": doc.text_content,
            "source_type": "document",
            "source_ref": doc.source_path,
            "extractor": doc.metadata.get("engine", "document"),
            "metadata": {"source_format": doc.source_format, **doc.metadata},
        }
    if source_kind == "web":
        extracted = fetch_url_material(url_or_path, strategy=strategy)
        return {
            "title": extracted["title"],
            "content": extracted["content"],
            "content_blocks": extracted.get("content_blocks", []),
            "source_type": "web",
            "source_ref": url_or_path,
            "extractor": extracted.get("extractor", "web"),
            "metadata": extracted.get("metadata", {}),
        }
    return {
        "title": "Quick Knowledge Note",
        "content": url_or_path,
        "source_type": "note",
        "source_ref": "",
        "extractor": "raw_text",
        "metadata": {},
    }


def ingest_link(
    url_or_path: str,
    *,
    category: str | None = None,
    topic: str | None = None,
    tags: list[str] | None = None,
    expand_citations_flag: bool = True,
    max_citations: int = 5,
    enrich_local_flag: bool = True,
    enrich_web_flag: bool = False,
    use_llm: bool = True,
    include_keyframes: bool = False,
    strategy: str = "auto",
    sync_remote: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Full KMM v2 pipeline: extract -> expand citations -> enrich -> classify -> write Obsidian note -> optional sync."""
    source_kind = detect_source_kind(url_or_path)
    extracted = _extract_material(
        url_or_path,
        source_kind=source_kind,
        strategy=strategy,
        include_keyframes=include_keyframes,
    )

    if source_kind == "video":
        vmeta = extracted.get("metadata") or {}
        if not vmeta.get("_metadata_ok") and not (extracted.get("transcript") or "").strip():
            plat = vmeta.get("platform") or "video"
            reason = vmeta.get("extraction_error") or "failed to extract video metadata or transcript"
            raise RuntimeError(f"Video extraction failed ({plat}): {reason}")

    title = extracted["title"]
    content = extracted["content"]
    raw_links = (extracted.get("metadata") or {}).get("outbound_links") or []

    references: list[dict[str, Any]] = []
    if expand_citations_flag:
        candidates = extract_candidate_citations(
            content,
            raw_links=raw_links,
            source_url=url_or_path if url_or_path.startswith(("http://", "https://")) else "",
            max_refs=max_citations,
        )
        references = expand_citations(candidates, max_refs=max_citations)

    taxonomy_cfg = load_taxonomy()
    if dry_run:
        from .analysis import analyze_material
        from .llm_analyzer import LlmKnowledgeAnalyzer

        analyzer = LlmKnowledgeAnalyzer() if use_llm else None
        if analyzer and analyzer.available:
            knowledge = analyzer.analyze(extracted, source_type=extracted["source_type"], allowed_categories=taxonomy_cfg.allowed_names).to_dict()
        else:
            knowledge = analyze_material(extracted, source_type=extracted["source_type"])
        chosen_cat, cat_conf, cat_method = resolve_category_with_suggestion(
            title,
            content,
            requested_category=category,
            suggested_category=knowledge.get("metadata", {}).get("suggested_category"),
            config=taxonomy_cfg,
        )
        clean_topic = sanitize_topic_name(topic or title)
        notes_root = resolve_notes_root()
        _, note_path = resolve_obsidian_note_path(notes_root, chosen_cat, clean_topic, config=taxonomy_cfg)
        enrichment = enrich_knowledge(
            title,
            keywords=knowledge.get("keywords"),
            search_local=enrich_local_flag,
            search_web=enrich_web_flag,
        ) if (enrich_local_flag or enrich_web_flag) else {"local_related": [], "web_related": [], "wikilinks": []}
        preview_md = render_obsidian_note(
            title=title,
            topic=clean_topic,
            category=chosen_cat,
            category_confidence=cat_conf,
            category_method=cat_method,
            source_type=extracted["source_type"],
            source_ref=extracted["source_ref"],
            tags=list(tags or knowledge.get("keywords", [])[:6]),
            knowledge=knowledge,
            references=references,
            enrichment=enrichment,
            metadata=extracted.get("metadata") or {},
        )
        remote_target = sync_remote if sync_remote is not None else os.environ.get("KMM_SYNC_REMOTE", "").strip()
        remote_note_path = ""
        if remote_target:
            validated = validate_remote_target(remote_target)
            remote_note_path = f"{validated.rstrip('/')}/{chosen_cat}/{clean_topic}/{clean_topic}.md"
        return {
            "ok": True,
            "dry_run": True,
            "source_kind": source_kind,
            "extractor": extracted.get("extractor", ""),
            "title": title,
            "category": chosen_cat,
            "category_confidence": cat_conf,
            "category_method": cat_method,
            "topic": clean_topic,
            "note_path": str(note_path),
            "remote_note_path": remote_note_path,
            "references_count": len(references),
            "references": references,
            "enrichment": enrichment,
            "markdown_preview": preview_md[:3000],
            "content_chars": len(content),
        }

    # Live mode: enrich first so backlinks go directly into written Markdown
    from .analysis import analyze_material
    quick_kw = analyze_material(extracted, source_type=extracted["source_type"]).get("keywords", [])
    enrichment = (
        enrich_knowledge(
            title,
            keywords=quick_kw,
            search_local=enrich_local_flag,
            search_web=enrich_web_flag,
        )
        if (enrich_local_flag or enrich_web_flag)
        else {"local_related": [], "web_related": [], "wikilinks": []}
    )

    material_payload = {
        **extracted,
        "topic": topic or title,
        "tags": list(tags or ()),
    }
    note = NoteGenerator().generate(
        material_payload,
        source_type=extracted["source_type"],
        use_llm=use_llm,
        layout="obsidian",
        category=category,
        references=references,
        enrichment=enrichment,
    )

    remote_target = sync_remote if sync_remote is not None else os.environ.get("KMM_SYNC_REMOTE", "").strip()
    sync_status: dict[str, Any] = {"status": "skipped"}
    if remote_target:
        from cloud_sync import sync_to_cloud

        validated_base = validate_remote_target(remote_target)
        rel_dir = f"{note['category']}/{note['topic']}"
        target_remote = f"{validated_base.rstrip('/')}/{rel_dir}"
        note_dir = str(Path(note["note_path"]).parent)
        proc = sync_to_cloud(note_dir, target_remote)
        sync_status = {
            "status": "ok" if proc.returncode == 0 else "error",
            "returncode": proc.returncode,
            "remote": f"{target_remote}/{note['topic']}.md",
            "stderr": getattr(proc, "stderr", "")[:300],
        }

    return {
        "ok": True,
        "dry_run": False,
        "source_kind": source_kind,
        "extractor": extracted.get("extractor", ""),
        "title": note["title"],
        "category": note["category"],
        "category_confidence": note["category_confidence"],
        "category_method": note["category_method"],
        "topic": note["topic"],
        "note_path": note["note_path"],
        "knowledge_path": note["knowledge_path"],
        "references_count": len(references),
        "references": references,
        "enrichment": enrichment,
        "sync": sync_status,
        "content_chars": len(content),
    }
