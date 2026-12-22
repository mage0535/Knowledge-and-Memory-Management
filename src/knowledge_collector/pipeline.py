"""Unified parallel knowledge ingestion pipeline with bounded cache and single dry-run/live path (KMM v0.4.0)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import logging
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlparse

from runtime_support import resolve_notes_root, validate_local_path_for_context
from .analysis import _keywords, analyze_material
from .citation_expander import expand_citations, extract_candidate_citations
from .document import DocumentCollector, DocumentConverter
from .knowledge_enricher import enrich_knowledge
from .llm_analyzer import LlmKnowledgeAnalyzer
from .media_assets import analyze_diagrams_vlm, download_article_images, finalize_assets_dir, rewrite_markdown_image_urls
from .note_generator import NoteGenerator, render_obsidian_note, resolve_obsidian_target
from .taxonomy import load_taxonomy, resolve_obsidian_note_path, sanitize_topic_name, validate_remote_target
from .video import detect_platform, fetch_video_material
from .web import fetch_url_material

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".mp3", ".m4a", ".wav"}
logger = logging.getLogger(__name__)
_CACHE_LOCK, _INFLIGHT_LOCK = threading.Lock(), threading.Lock()
_EXTRACT_CACHE: dict[tuple[str, str, bool], tuple[float, dict[str, Any]]] = {}
_INFLIGHT_EVENTS: dict[tuple[str, str, bool], threading.Event] = {}
_HEAVY_SEM = threading.BoundedSemaphore(max(1, int(os.environ.get("KMM_MAX_HEAVY_JOBS", "2"))))


def _is_cacheable_extraction(source_kind: str, extracted: dict[str, Any]) -> bool:
    if source_kind == "video":
        meta = extracted.get("metadata") or {}
        return bool(meta.get("_metadata_ok") or (extracted.get("transcript") or "").strip())
    if source_kind == "web":
        return bool((extracted.get("content") or "").strip())
    return False


def clear_extract_cache() -> None:
    with _CACHE_LOCK:
        _EXTRACT_CACHE.clear()


def _extract_cache_ttl(*, use_cache: bool | None) -> float:
    if use_cache is False or (use_cache is None and os.environ.get("PYTEST_CURRENT_TEST")):
        return 0.0
    try:
        return max(0.0, float(os.environ.get("KMM_EXTRACT_CACHE_TTL", "300").strip()))
    except ValueError:
        return 300.0


def detect_source_kind(url_or_path: str) -> str:
    if not (raw := (url_or_path or "").strip()):
        raise ValueError("url_or_path is required")
    if raw.startswith(("http://", "https://")):
        return "video" if (detect_platform(raw) != "generic" or Path(urlparse(raw).path).suffix.lower() in VIDEO_EXTENSIONS) else "web"
    p = validate_local_path_for_context(raw)
    return "video" if p.suffix.lower() in VIDEO_EXTENSIONS else ("document" if (p.exists() or DocumentConverter.is_supported(str(p))) else "text")


def _extract_material(
    url_or_path: str,
    *,
    source_kind: str,
    strategy: str = "auto",
    include_keyframes: bool = False,
    use_cache: bool | None = None,
    keep_keyframes_dir: str | Path | None = None,
) -> tuple[dict[str, Any], bool]:
    ttl, cache_key = _extract_cache_ttl(use_cache=use_cache), (url_or_path, f"{source_kind}:{strategy}", bool(include_keyframes))
    cache_enabled = ttl > 0 and source_kind in {"web", "video"} and keep_keyframes_dir is None
    waiter: threading.Event | None = None
    for _attempt in range(2):
        if cache_enabled:
            with _CACHE_LOCK:
                if (hit := _EXTRACT_CACHE.get(cache_key)) is not None and (time.monotonic() - hit[0]) < ttl:
                    return copy.deepcopy(hit[1]), True
            with _INFLIGHT_LOCK:
                if (inflight := _INFLIGHT_EVENTS.get(cache_key)) is None:
                    waiter = _INFLIGHT_EVENTS[cache_key] = threading.Event()
                    break
            inflight.wait(timeout=60.0)
        else:
            break

    try:
        if source_kind == "video":
            with _HEAVY_SEM:
                if keep_keyframes_dir is not None:
                    extracted = fetch_video_material(url_or_path, extract_subtitles_flag=(strategy != "metadata_only"), use_asr=(strategy != "metadata_only"), include_keyframes=include_keyframes, keep_keyframes_dir=keep_keyframes_dir)
                else:
                    extracted = fetch_video_material(url_or_path, extract_subtitles_flag=(strategy != "metadata_only"), use_asr=(strategy != "metadata_only"), include_keyframes=include_keyframes)
        elif source_kind == "document":
            with _HEAVY_SEM:
                doc = DocumentCollector().collect(url_or_path)
            extracted = {"title": doc.title, "content": doc.text_content, "source_type": "document", "source_ref": doc.source_path, "extractor": doc.metadata.get("engine", "document"), "metadata": {"source_format": doc.source_format, **doc.metadata}}
        elif source_kind == "web":
            raw = fetch_url_material(url_or_path, strategy=strategy)
            meta = raw.get("metadata") or {}
            extracted = {
                "title": raw["title"],
                "content": raw["content"],
                "content_blocks": raw.get("content_blocks", []),
                "source_type": "web",
                "source_ref": url_or_path,
                "extractor": raw.get("extractor", "web"),
                "metadata": meta,
                "image_assets": raw.get("image_assets") or meta.get("image_entries") or [],
            }
        else:
            extracted = {"title": "Quick Knowledge Note", "content": url_or_path, "source_type": "note", "source_ref": "", "extractor": "raw_text", "metadata": {}}

        if cache_enabled and _is_cacheable_extraction(source_kind, extracted):
            with _CACHE_LOCK:
                if len(_EXTRACT_CACHE) >= 128:
                    _EXTRACT_CACHE.pop(min(_EXTRACT_CACHE, key=lambda k: _EXTRACT_CACHE[k][0]), None)
                _EXTRACT_CACHE[cache_key] = (time.monotonic(), copy.deepcopy(extracted))
        return extracted, False
    finally:
        if waiter is not None:
            waiter.set()
            with _INFLIGHT_LOCK:
                if _INFLIGHT_EVENTS.get(cache_key) is waiter:
                    _INFLIGHT_EVENTS.pop(cache_key, None)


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
    use_cache: bool | None = None,
    download_images: bool = True,
    vlm_diagrams: bool = True,
    deep_note: bool = True,
    save_source_archive: bool = True,
    model_profile: str = "auto",
    model: str | None = None,
) -> dict[str, Any]:
    """Unified parallel pipeline: extract -> concurrent (citations + LLM/analysis + enrichment + media/VLM) -> deep note -> sync."""
    t_start = time.monotonic()
    timings: dict[str, float] = {}
    source_kind = detect_source_kind(url_or_path)
    kf_tmp: str | None = tempfile.mkdtemp(prefix="kmm-kf-") if (not dry_run and source_kind == "video" and include_keyframes) else None
    stage_tmp: str | None = None
    try:
        t_ext = time.monotonic()
        if kf_tmp is not None:
            extracted, cache_hit = _extract_material(url_or_path, source_kind=source_kind, strategy=strategy, include_keyframes=include_keyframes, use_cache=use_cache, keep_keyframes_dir=kf_tmp)
        else:
            extracted, cache_hit = _extract_material(url_or_path, source_kind=source_kind, strategy=strategy, include_keyframes=include_keyframes, use_cache=use_cache)
        timings["extract_s"] = round(time.monotonic() - t_ext, 3)
        if source_kind == "video":
            vmeta = extracted.get("metadata") or {}
            if not vmeta.get("_metadata_ok") and not (extracted.get("transcript") or "").strip():
                raise RuntimeError(f"Video extraction failed ({vmeta.get('platform') or 'video'}): {vmeta.get('extraction_error') or 'failed'}")

        title, content = extracted["title"], extracted["content"]
        meta = extracted.get("metadata") or {}
        raw_links = meta.get("outbound_links") or []
        raw_images = extracted.get("image_assets") or meta.get("image_entries") or []
        clamped_refs, taxonomy_cfg = max(0, min(int(max_citations), 10)), load_taxonomy()
        llm_analyzer = LlmKnowledgeAnalyzer() if use_llm else None
        source_markdown = "\n\n".join(b.get("text", "") for b in (extracted.get("content_blocks") or []) if b.get("text")).strip() or content

        def _run_citations() -> list[dict[str, Any]]:
            if not expand_citations_flag or clamped_refs <= 0:
                return []
            cands = extract_candidate_citations(content, raw_links=raw_links, source_url=url_or_path if url_or_path.startswith(("http://", "https://")) else "", max_refs=clamped_refs)
            return expand_citations(cands, max_refs=clamped_refs)

        def _run_analysis() -> dict[str, Any]:
            if llm_analyzer is not None and llm_analyzer.available:
                if deep_note:
                    return llm_analyzer.analyze(extracted, source_type=extracted["source_type"], allowed_categories=taxonomy_cfg.allowed_names, fast_mode=True).to_dict()
                return llm_analyzer.analyze(extracted, source_type=extracted["source_type"], allowed_categories=taxonomy_cfg.allowed_names).to_dict()
            return analyze_material(extracted, source_type=extracted["source_type"])

        def _run_enrichment() -> dict[str, Any]:
            if not (enrich_local_flag or enrich_web_flag):
                return {"local_related": [], "web_related": [], "wikilinks": []}
            topic_hint = sanitize_topic_name(topic or title)
            return enrich_knowledge(
                title,
                keywords=_keywords(f"{title}\n{content[:4000]}", limit=6),
                exclude_titles=[title, topic_hint],
                search_local=enrich_local_flag,
                search_web=enrich_web_flag,
            )

        stage_tmp = tempfile.mkdtemp(prefix="kmm-assets-") if (not dry_run and download_images and raw_images) else None

        def _run_media() -> tuple[list[dict[str, Any]], float]:
            if not stage_tmp or not raw_images:
                return [], 0.0
            tm0 = time.monotonic()
            figs = download_article_images(raw_images, Path(stage_tmp), source_url=extracted.get("source_ref", ""))
            if figs and vlm_diagrams:
                figs = analyze_diagrams_vlm(figs, title=title, context_text=source_markdown)
            return figs, round(time.monotonic() - tm0, 3)

        t_s1 = time.monotonic()
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_refs = pool.submit(_run_citations)
            f_ko = pool.submit(_run_analysis)
            f_enr = pool.submit(_run_enrichment)
            f_media = pool.submit(_run_media)
            references, knowledge, enrichment = f_refs.result(), f_ko.result(), f_enr.result()
            downloaded_figs, media_vlm_s = f_media.result()
        timings["stage1_and_media_s"] = round(time.monotonic() - t_s1, 3)
        timings["media_vlm_s"] = media_vlm_s

        notes_root = resolve_notes_root()
        remote_target = sync_remote if sync_remote is not None else os.environ.get("KMM_SYNC_REMOTE", "").strip()
        if dry_run:
            chosen_cat, cat_conf, cat_method, clean_topic, _, _, note_path, _ = resolve_obsidian_target(
                notes_root,
                title,
                content,
                requested_category=category,
                suggested_category=knowledge.get("metadata", {}).get("suggested_category"),
                requested_topic=topic or title,
                source_ref=extracted.get("source_ref", ""),
                object_id=str(knowledge.get("object_id") or ""),
                config=taxonomy_cfg,
                check_collision=False,
            )
            preview_md = render_obsidian_note(title=title, topic=clean_topic, category=chosen_cat, category_confidence=cat_conf, category_method=cat_method, source_type=extracted["source_type"], source_ref=extracted["source_ref"], tags=list(tags or knowledge.get("keywords", [])[:6]), knowledge=knowledge, references=references, enrichment=enrichment, metadata=meta)
            timings["total_s"] = round(time.monotonic() - t_start, 3)
            return {
                "ok": True, "dry_run": True, "cache_hit": cache_hit, "source_kind": source_kind, "extractor": extracted.get("extractor", ""),
                "title": title, "category": chosen_cat, "category_confidence": cat_conf, "category_method": cat_method,
                "topic": clean_topic, "note_path": str(note_path), "remote_note_path": f"{validate_remote_target(remote_target).rstrip('/')}/{chosen_cat}/{clean_topic}/{clean_topic}.md" if remote_target else "",
                "references_count": len(references), "images_detected": len(raw_images), "references": references, "enrichment": enrichment, "markdown_preview": preview_md[:3000], "content_chars": len(content), "timings": timings,
            }

        chosen_cat, _, _, resolved_topic, _, note_dir, _, _ = resolve_obsidian_target(
            notes_root,
            title,
            content,
            requested_category=category,
            suggested_category=knowledge.get("metadata", {}).get("suggested_category"),
            requested_topic=topic or title,
            source_ref=extracted.get("source_ref", ""),
            object_id=str(knowledge.get("object_id") or ""),
            config=taxonomy_cfg,
            check_collision=True,
        )
        if downloaded_figs:
            downloaded_figs = finalize_assets_dir(downloaded_figs, note_dir / "assets")
            source_markdown, _ = rewrite_markdown_image_urls(source_markdown, downloaded_figs)

        compiled_md, model_used, model_fallback_from = "", "", ""
        t_c0 = time.monotonic()
        if use_llm and deep_note:
            compiler = llm_analyzer if llm_analyzer is not None else LlmKnowledgeAnalyzer()
            if compiler.available or model:
                compiled_md, model_used = compiler.compile_study_note(
                    title=title,
                    content=source_markdown or content,
                    source_type=extracted["source_type"],
                    source_ref=extracted.get("source_ref", ""),
                    author=str(meta.get("author") or meta.get("uploader") or ""),
                    published_at=str(meta.get("published_at") or meta.get("created_at") or ""),
                    category=chosen_cat,
                    knowledge=knowledge,
                    references=references,
                    enrichment=enrichment,
                    figures=downloaded_figs,
                    model_profile=model_profile,
                    model_override=model,
                )
                model_fallback_from = getattr(compiler, "last_compile_fallback_from", "") or ""
        timings["compile_s"] = round(time.monotonic() - t_c0, 3)

        t_w0 = time.monotonic()
        note = NoteGenerator().generate(
            {**extracted, "topic": resolved_topic, "tags": list(tags or ())},
            source_type=extracted["source_type"],
            use_llm=False,
            layout="obsidian",
            category=chosen_cat,
            references=references,
            enrichment=enrichment,
            precomputed_knowledge=knowledge,
            compiled_markdown=compiled_md,
            figures=downloaded_figs,
            source_markdown=source_markdown,
            save_source_archive=save_source_archive,
            model_used=model_used,
        )
        from notes_rag.index import invalidate_notes_index
        invalidate_notes_index(resolve_notes_root())
        timings["write_s"] = round(time.monotonic() - t_w0, 3)
    finally:
        for d in (stage_tmp, kf_tmp):
            if d:
                shutil.rmtree(d, ignore_errors=True)

    sync_status: dict[str, Any] = {"status": "skipped"}
    t_sy0 = time.monotonic()
    if remote_target:
        from cloud_sync import join_remote_path, sync_to_cloud, verify_remote_file
        target_remote = join_remote_path(remote_target, note["category"], note["topic"])
        note_dir = str(Path(note["note_path"]).parent)
        if os.environ.get("KMM_ASYNC_SYNC", "").strip() == "1" and sync_remote is None:
            def _bg_sync() -> None:
                try:
                    proc = sync_to_cloud(note_dir, target_remote)
                    if getattr(proc, "returncode", 0) != 0:
                        logger.warning("Background cloud sync failed (rc=%s): %s", proc.returncode, getattr(proc, "stderr", "")[:200])
                except Exception as exc:
                    logger.warning("Background cloud sync crashed: %s", exc)

            threading.Thread(target=_bg_sync, daemon=True).start()
            sync_status = {"status": "queued", "remote": f"{target_remote}/{note['topic']}.md"}
        else:
            proc = sync_to_cloud(note_dir, target_remote)
            sync_status = {
                "status": "ok" if proc.returncode == 0 else "error",
                "returncode": proc.returncode,
                "remote": f"{target_remote}/{note['topic']}.md",
                "stderr": getattr(proc, "stderr", "")[:300],
            }
            if proc.returncode == 0:
                ver = verify_remote_file(target_remote, f"{note['topic']}.md")
                sync_status["remote_verified"] = bool(ver.get("verified"))
                if ver.get("size") is not None:
                    sync_status["remote_size"] = ver["size"]
                if ver.get("mod_time") is not None:
                    sync_status["remote_mod_time"] = ver["mod_time"]
                if ver.get("id") is not None:
                    sync_status["remote_id"] = ver["id"]
                if not ver.get("verified") and ver.get("error"):
                    sync_status["verification_error"] = ver["error"]

    compact_refs = [
        {"title": r.get("title") or r.get("url", ""), "url": r.get("url", ""), "ok": bool(r.get("ok")), "summary": str(r.get("summary") or "")[:160]}
        for r in references
    ]
    compact_local = [
        {**item, "snippet": str(item.get("snippet") or "")[:80]}
        for item in (enrichment.get("local_related") or [])[:3]
    ]
    compact_enrichment = {
        "wikilinks": (enrichment.get("wikilinks") or [])[:5],
        "local_related": compact_local,
        "local_related_count": len(enrichment.get("local_related") or []),
        "web_related_count": len(enrichment.get("web_related") or []),
    }
    timings["sync_s"] = round(time.monotonic() - t_sy0, 3) if remote_target else 0.0
    timings["total_s"] = round(time.monotonic() - t_start, 3)
    return {
        "ok": True,
        "dry_run": False,
        "title": note["title"],
        "category": note["category"],
        "topic": note["topic"],
        "note_path": note["note_path"],
        "knowledge_path": note["knowledge_path"],
        "source_archive_path": note.get("source_archive_path", ""),
        "sync": sync_status,
        "content_chars": len(content),
        "references_count": len(references),
        "images_downloaded": len(downloaded_figs),
        "vlm_diagrams_analyzed": sum(1 for f in downloaded_figs if f.get("vlm_caption") or f.get("vlm_markdown")),
        "model_used": model_used,
        **({"model_fallback_from": model_fallback_from} if model_fallback_from else {}),
        "timings": timings,
        "summary": str(knowledge.get("summary") or "")[:600],
        "extractor": extracted.get("extractor", ""),
        "cache_hit": cache_hit,
        "source_kind": source_kind,
        "category_confidence": note["category_confidence"],
        "category_method": note["category_method"],
        "references": compact_refs,
        "enrichment": compact_enrichment,
    }


def read_note(
    note_path: str | None = None,
    *,
    category: str | None = None,
    topic: str | None = None,
    max_chars: int = 4000,
    verify_remote: bool = True,
    remote: str | None = None,
) -> dict[str, Any]:
    """Read back an archived Markdown note strictly within KMM_NOTES_DIR and optionally verify remote upload."""
    notes_root = resolve_notes_root().resolve()
    if note_path is not None and str(note_path).strip():
        resolved = Path(str(note_path).strip()).expanduser().resolve()
    elif category and topic:
        _, resolved = resolve_obsidian_note_path(notes_root, category, topic, config=load_taxonomy())
    else:
        raise ValueError("Either note_path or both category and topic are required")

    if not resolved.is_relative_to(notes_root):
        raise PermissionError(f"Note path is outside KMM_NOTES_DIR: {resolved}")
    if resolved.suffix.lower() != ".md":
        raise PermissionError(f"Only Markdown (.md) notes may be read: {resolved.name}")
    if not resolved.is_file():
        raise FileNotFoundError(f"Note not found: {resolved}")

    limit = max(200, min(int(max_chars), 12000))
    text = resolved.read_text(encoding="utf-8", errors="replace")
    relative_path = resolved.relative_to(notes_root).as_posix()
    rel_parent = resolved.parent.relative_to(notes_root).as_posix()

    if verify_remote and (rem := (remote if remote is not None else os.environ.get("KMM_SYNC_REMOTE", "").strip())):
        from cloud_sync import join_remote_path, verify_remote_file
        remote_dir = join_remote_path(rem, rel_parent)
        remote_verification = verify_remote_file(remote_dir, resolved.name)
    else:
        remote_verification = {
            "verified": False,
            "skipped": True,
            "reason": "verify_remote=false" if not verify_remote else "KMM_SYNC_REMOTE not configured",
        }

    return {
        "ok": True,
        "exists": True,
        "note_path": str(resolved),
        "relative_path": relative_path,
        "size_bytes": resolved.stat().st_size,
        "line_count": len(text.splitlines()),
        "total_chars": len(text),
        "truncated": len(text) > limit,
        "remote_verification": remote_verification,
        "content": text[:limit],
    }
