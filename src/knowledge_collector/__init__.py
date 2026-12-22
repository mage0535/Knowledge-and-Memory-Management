"""Knowledge Collector package public API (v0.4.0)."""

from __future__ import annotations

__version__ = "0.4.1"

from .analysis import (
    SCHEMA_VERSIONS,
    KnowledgeAnalyzer,
    analyze_material,
    extract_relations as extract_knowledge_relations,
    migrate_knowledge_object,
    render_knowledge_note,
)
from .article import collect_article
from .channels import CHANNEL_REGISTRY, ChannelAdapter, ChannelContent, collect_from_channel, list_supported_platforms
from .citation_expander import expand_citations, extract_candidate_citations
from .document import (
    SUPPORTED_EXTENSIONS,
    SUPPORTED_FORMATS,
    DocumentCollector,
    DocumentConversionError,
    DocumentConverter,
    DocumentResult,
    collect_book,
    collect_document,
)
from .hybrid_search import hybrid_search, rrf_fusion, vector_search
from .knowledge_enricher import enrich_knowledge
from .llm_analyzer import LlmKnowledgeAnalyzer, analyze_material_llm
from .note_generator import generate_note, render_obsidian_note
from .note_translator import translate_note_content
from .parse_router import ENGINE_REGISTRY, batch_parse, parse_with_routing, score_engine_for_file
from .pipeline import clear_extract_cache, detect_source_kind, ingest_link
from .query_rewrite import detect_language, expand_query, extract_entities, preprocess_query
from .reranker import rerank as rerank_results
from .scene_detector import detect_scenes, extract_timeline_chunks, ocr_frame, select_keyframes
from .taxonomy import classify_category, load_taxonomy, resolve_obsidian_note_path, sanitize_topic_name, validate_remote_target
from .video import collect_video, fetch_video_material, transcribe_video_asr
from .web import collect_web, fetch_url_material


def on_collect(payload: dict | None = None) -> dict:
    """Manifest hook used after collection jobs complete."""
    out = dict(payload or {})
    out.setdefault("status", "ok")
    out.setdefault("module", "knowledge_collector")
    return out


__all__ = [
    "CHANNEL_REGISTRY", "ChannelAdapter", "ChannelContent", "DocumentCollector", "DocumentConversionError", "DocumentConverter",
    "DocumentResult", "ENGINE_REGISTRY", "KnowledgeAnalyzer", "LlmKnowledgeAnalyzer", "SCHEMA_VERSIONS", "SUPPORTED_EXTENSIONS",
    "SUPPORTED_FORMATS", "analyze_material", "analyze_material_llm", "batch_parse", "classify_category", "clear_extract_cache",
    "collect_article", "collect_book", "collect_document", "collect_from_channel", "collect_video", "collect_web", "detect_language",
    "detect_scenes", "detect_source_kind", "enrich_knowledge", "expand_citations", "expand_query", "extract_candidate_citations",
    "extract_entities", "extract_knowledge_relations", "extract_timeline_chunks", "fetch_url_material", "fetch_video_material",
    "generate_note", "hybrid_search", "ingest_link", "list_supported_platforms", "load_taxonomy", "migrate_knowledge_object",
    "ocr_frame", "on_collect", "parse_with_routing", "preprocess_query", "render_knowledge_note", "render_obsidian_note",
    "rerank_results", "resolve_obsidian_note_path", "rrf_fusion", "sanitize_topic_name", "score_engine_for_file", "select_keyframes",
    "transcribe_video_asr", "translate_note_content", "validate_remote_target", "vector_search",
]
