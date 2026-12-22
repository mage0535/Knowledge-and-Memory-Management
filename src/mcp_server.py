#!/usr/bin/env python3
"""MCP server for KMM v0.4.0 (stdio JSON-RPC 2.0 & shared HTTP delegation)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

REPO = Path(__file__).resolve().parent.parent
for _p in (REPO, REPO / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from cloud_sync import list_cloud_drives
from knowledge_collector import analyze_material, collect_article, collect_document, collect_video, collect_web
from knowledge_collector.citation_expander import expand_citations, extract_candidate_citations
from knowledge_collector.pipeline import ingest_link, read_note
from knowledge_collector.query_rewrite import preprocess_query
from knowledge_collector.taxonomy import load_taxonomy
from notes_rag import create_note, search_notes, sync_notes_to_cloud

SERVER_INFO, SUPPORTED_PROTOCOL_VERSION = {"name": "kmm-mcp", "version": "0.5.2"}, "2024-11-05"


def _schema(desc: str, props: dict[str, Any] | None = None, req: list[str] | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {"type": "object", "properties": props or {}}
    if req:
        s["required"] = req
    return {"description": desc, "inputSchema": s}


TOOLS = {
    "kmm_ingest_link": _schema(
        "Full pipeline: extract any web/video/article/document URL, expand citations, enrich, classify into closed-set category, write Obsidian note, and optionally sync.",
        {
            "url_or_path": {"type": "string"}, "category": {"type": "string"}, "topic": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}}, "expand_citations": {"type": "boolean", "default": True},
            "max_citations": {"type": "integer", "default": 5}, "enrich_local": {"type": "boolean", "default": True},
            "enrich_web": {"type": "boolean", "default": False}, "use_llm": {"type": "boolean", "default": True},
            "include_keyframes": {"type": "boolean", "default": False}, "strategy": {"type": "string", "default": "auto"},
            "sync_remote": {"type": "string"}, "dry_run": {"type": "boolean", "default": False},
            "download_images": {"type": "boolean", "default": True}, "vlm_diagrams": {"type": "boolean", "default": True},
            "deep_note": {"type": "boolean", "default": True}, "save_source_archive": {"type": "boolean", "default": True},
            "model_profile": {"type": "string", "default": "auto"}, "model": {"type": "string"},
        },
        ["url_or_path"],
    ),
    "kmm_collect_web": _schema("Collect web page content and generate a structured note", {"url": {"type": "string"}, "strategy": {"type": "string", "default": "auto"}}, ["url"]),
    "kmm_collect_video": _schema("Collect video metadata, subtitles or ASR transcript, and optional keyframe OCR", {"url": {"type": "string"}, "strategy": {"type": "string", "default": "auto"}}, ["url"]),
    "kmm_collect_article": _schema("Collect article content by source and keyword or URL", {"source": {"type": "string"}, "keyword": {"type": "string"}}, ["source", "keyword"]),
    "kmm_collect_document": _schema("Parse PDF, Office, HTML, image, or Markdown document", {"path": {"type": "string"}}, ["path"]),
    "kmm_expand_citations": _schema("Extract and fetch depth-1 outbound reference links from source text/URL", {"content": {"type": "string"}, "source_url": {"type": "string", "default": ""}, "max_refs": {"type": "integer", "default": 5}}, ["content"]),
    "kmm_search": _schema("Multi-layer fused knowledge search across local notes, state FTS5, Hindsight, and gbrain", {"query": {"type": "string"}, "domains": {"type": "array", "items": {"type": "string"}}}, ["query"]),
    "kmm_analyze": _schema("Analyze text and return structured knowledge object", {"text": {"type": "string"}, "title": {"type": "string"}, "source_type": {"type": "string", "default": "article"}}, ["text"]),
    "kmm_create_note": _schema("Create a structured note and JSON sidecar", {"title": {"type": "string"}, "content": {"type": "string"}, "domain": {"type": "string", "default": "personal"}, "category": {"type": "string"}, "layout": {"type": "string", "default": "legacy"}, "tags": {"type": "array", "items": {"type": "string"}}}, ["title", "content"]),
    "kmm_list_categories": _schema("List allowed closed-set note categories and fallback policy"),
    "kmm_health": _schema("Get KMM health status including note counts, sync state, and services"),
    "kmm_list_drives": _schema("List configured cloud storage drives"),
    "kmm_sync_notes": _schema("Sync notes to configured cloud remote (enforces KMM_ALLOWED_REMOTE_PREFIXES)", {"remote": {"type": "string"}}),
    "kmm_read_note": _schema(
        "Read back an archived Obsidian note from KMM_NOTES_DIR and optionally verify its presence/size on the configured cloud remote (e.g. OneDrive).",
        {
            "note_path": {"type": "string"},
            "category": {"type": "string"},
            "topic": {"type": "string"},
            "max_chars": {"type": "integer", "default": 4000},
            "verify_remote": {"type": "boolean", "default": True},
            "remote": {"type": "string"},
        },
    ),
}


def _tool_text(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}], **({"isError": True} if is_error else {})}


def _handle_collect_result(res: Any, *, include_subtitles: bool = False) -> dict[str, Any]:
    return {"title": res.title, "note_path": res.note_path, "source_type": res.source_type, "extractor": res.extractor, "metadata": res.metadata, **({"subtitles_count": len(res.subtitles)} if include_subtitles else {})}


def _handle_create_note(args: dict[str, Any]) -> Any:
    if args.get("category") or args.get("layout") == "obsidian":
        from knowledge_collector.note_generator import generate_note
        return generate_note({"title": args["title"], "content": args["content"], "tags": args.get("tags") or []}, template="note", layout="obsidian", category=args.get("category"))
    return create_note(args["title"], args["content"], domain=args.get("domain", "personal"), tags=args.get("tags"))


def _handle_categories(_args: dict[str, Any]) -> dict[str, Any]:
    cfg = load_taxonomy()
    return {"categories": list(cfg.allowed_names), "fallback_category": cfg.fallback_category, "confidence_threshold": cfg.confidence_threshold}


def _handle_expand(args: dict[str, Any]) -> dict[str, Any]:
    max_refs = max(0, min(int(args.get("max_refs", 5)), 10))
    cands = extract_candidate_citations(args["content"], source_url=str(args.get("source_url", "")), max_refs=max_refs)
    return {"candidates": cands, "references": expand_citations(cands, max_refs=max_refs)}


def _handle_health(_args: dict[str, Any]) -> Any:
    from scripts.kmm_health_check import collect_health
    return collect_health()


def _handle_search(args: dict[str, Any]) -> dict[str, Any]:
    q = preprocess_query(args["query"])
    return {"query": q, "results": search_notes(q["original"], domains=args.get("domains"))[:10]}


def _handle_read_note(args: dict[str, Any]) -> dict[str, Any]:
    try:
        return read_note(
            args.get("note_path"),
            category=args.get("category"),
            topic=args.get("topic"),
            max_chars=int(args["max_chars"]) if args.get("max_chars") is not None else 4000,
            verify_remote=bool(args.get("verify_remote", True)),
            remote=args.get("remote"),
        )
    except FileNotFoundError as exc:
        return {"ok": False, "exists": False, "error": str(exc)}


_DISPATCH = {
    "kmm_ingest_link": lambda a: ingest_link(
        a["url_or_path"], category=a.get("category"), topic=a.get("topic"), tags=a.get("tags"),
        expand_citations_flag=bool(a.get("expand_citations", True)), max_citations=max(0, min(int(a.get("max_citations", 5)), 10)),
        enrich_local_flag=bool(a.get("enrich_local", True)), enrich_web_flag=bool(a.get("enrich_web", False)),
        use_llm=bool(a.get("use_llm", True)), include_keyframes=bool(a.get("include_keyframes", False)),
        strategy=str(a.get("strategy", "auto")), sync_remote=a.get("sync_remote"), dry_run=bool(a.get("dry_run", False)),
        download_images=bool(a.get("download_images", True)), vlm_diagrams=bool(a.get("vlm_diagrams", True)),
        deep_note=bool(a.get("deep_note", True)), save_source_archive=bool(a.get("save_source_archive", True)),
        model_profile=str(a.get("model_profile", "auto")), model=a.get("model"),
    ),
    "kmm_collect_web": lambda a: _handle_collect_result(collect_web(a["url"], strategy=str(a.get("strategy", "auto")))),
    "kmm_collect_video": lambda a: _handle_collect_result(collect_video(a["url"], strategy=str(a.get("strategy", "auto"))), include_subtitles=True),
    "kmm_collect_article": lambda a: _handle_collect_result(collect_article(a["source"], a["keyword"])),
    "kmm_collect_document": lambda a: _handle_collect_result(collect_document(a["path"])),
    "kmm_expand_citations": _handle_expand,
    "kmm_search": _handle_search,
    "kmm_analyze": lambda a: analyze_material({"title": a.get("title", "cli-input"), "content": a["text"]}, source_type=a.get("source_type", "article")),
    "kmm_create_note": _handle_create_note,
    "kmm_list_categories": _handle_categories,
    "kmm_health": _handle_health,
    "kmm_list_drives": lambda _a: {"drives": list_cloud_drives()},
    "kmm_sync_notes": lambda a: sync_notes_to_cloud(remote=a.get("remote")),
    "kmm_read_note": _handle_read_note,
}


def handle_tool_call(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if (handler := _DISPATCH.get(name)) is None:
        return _tool_text({"error": f"unknown tool: {name}"}, is_error=True)
    try:
        return _tool_text(handler(dict(arguments or {})))
    except Exception as exc:
        return _tool_text({"error": str(exc)}, is_error=True)


def process_rpc_request(request: dict[str, Any]) -> dict[str, Any] | None:
    method, rpc_id = request.get("method", ""), request.get("id")
    if method == "initialize":
        proto = (request.get("params") or {}).get("protocolVersion") or SUPPORTED_PROTOCOL_VERSION
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {"protocolVersion": proto, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO}}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None if rpc_id is None else {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": [{"name": n, **s} for n, s in TOOLS.items()]}}
    if method == "tools/call":
        p = request.get("params") or {}
        return {"jsonrpc": "2.0", "id": rpc_id, "result": handle_tool_call(p.get("name", ""), p.get("arguments", {}))}
    return None if rpc_id is None else {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": f"unknown method: {method}"}}


def serve_stdio() -> None:
    for line in sys.stdin:
        if not (raw := line.strip()):
            continue
        try:
            req = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if (resp := process_rpc_request(req)) is not None:
            print(json.dumps(resp, ensure_ascii=False), flush=True)


def create_http_server(host: str = "127.0.0.1", port: int = 9797):
    from http_service import create_service_server
    return create_service_server(host=host, port=port, anonymous=True)


def serve_http(host: str = "127.0.0.1", port: int = 9797) -> int:
    server = create_http_server(host=host, port=port)
    if (pf := os.environ.get("KMM_MCP_PORT_FILE", "")):
        Path(pf).write_text(str(server.server_address[1]), encoding="utf-8")
    print(f"KMM MCP HTTP listening on http://{host}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="KMM MCP server")
    p.add_argument("--host", default=os.environ.get("KMM_MCP_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("KMM_MCP_PORT", "9797")))
    a = p.parse_args(argv)
    if (t := os.environ.get("KMM_MCP_TRANSPORT", "stdio").strip().lower()) == "stdio":
        serve_stdio()
        return 0
    if t == "http":
        return serve_http(host=a.host, port=a.port)
    print(f"Unsupported KMM_MCP_TRANSPORT: {t}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
