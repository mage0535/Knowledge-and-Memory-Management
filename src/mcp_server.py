#!/usr/bin/env python3
"""MCP server for KMM v0.3.0 (stdio JSON-RPC 2.0 & HTTP JSON-RPC)."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
from typing import Any


REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from cloud_sync import list_cloud_drives
from knowledge_collector import (
    analyze_material,
    collect_article,
    collect_document,
    collect_video,
    collect_web,
)
from knowledge_collector.citation_expander import expand_citations, extract_candidate_citations
from knowledge_collector.pipeline import ingest_link
from knowledge_collector.query_rewrite import preprocess_query
from knowledge_collector.taxonomy import load_taxonomy
from notes_rag import create_note, search_notes, sync_notes_to_cloud


SERVER_INFO = {"name": "kmm-mcp", "version": "0.3.0"}
SUPPORTED_PROTOCOL_VERSION = "2024-11-05"

TOOLS = {
    "kmm_ingest_link": {
        "description": (
            "Full pipeline: extract any web/video/article/document URL, expand outbound citations, "
            "enrich with local KB + web context, classify into closed-set category, write Obsidian note, "
            "and optionally sync to cloud."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url_or_path": {"type": "string", "description": "Source URL or local document path"},
                "category": {"type": "string", "description": "Optional explicit category from allowlist"},
                "topic": {"type": "string", "description": "Optional normalized folder/note topic name"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "expand_citations": {"type": "boolean", "default": True},
                "max_citations": {"type": "integer", "default": 5},
                "enrich_local": {"type": "boolean", "default": True},
                "enrich_web": {"type": "boolean", "default": False},
                "use_llm": {"type": "boolean", "default": True},
                "include_keyframes": {"type": "boolean", "default": False},
                "strategy": {"type": "string", "default": "auto"},
                "sync_remote": {"type": "string", "description": "Optional rclone target override"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["url_or_path"],
        },
    },
    "kmm_collect_web": {
        "description": "Collect web page content and generate a structured note with knowledge object",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Target web page URL"},
                "strategy": {"type": "string", "default": "auto"},
            },
            "required": ["url"],
        },
    },
    "kmm_collect_video": {
        "description": "Collect video metadata, subtitles or Whisper ASR transcript, and optional keyframe OCR",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Target video URL"},
                "strategy": {"type": "string", "default": "auto"},
            },
            "required": ["url"],
        },
    },
    "kmm_collect_article": {
        "description": "Collect article content by source and keyword or URL",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "keyword": {"type": "string"},
            },
            "required": ["source", "keyword"],
        },
    },
    "kmm_collect_document": {
        "description": "Parse PDF, Office, HTML, image, or Markdown document via Docling/MarkItDown router",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Local document file path"},
            },
            "required": ["path"],
        },
    },
    "kmm_expand_citations": {
        "description": "Extract and fetch depth-1 outbound reference links from source text/URL",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Source text or markdown containing links"},
                "source_url": {"type": "string", "default": ""},
                "max_refs": {"type": "integer", "default": 5},
            },
            "required": ["content"],
        },
    },
    "kmm_search": {
        "description": "Multi-layer fused knowledge search across local notes, state FTS5, Hindsight, and gbrain",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional category/domain folders to filter",
                },
            },
            "required": ["query"],
        },
    },
    "kmm_analyze": {
        "description": "Analyze text and return structured knowledge object",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "title": {"type": "string"},
                "source_type": {"type": "string", "default": "article"},
            },
            "required": ["text"],
        },
    },
    "kmm_create_note": {
        "description": "Create a structured note and JSON sidecar (supports Obsidian category layout)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
                "domain": {"type": "string", "default": "personal"},
                "category": {"type": "string", "description": "If set (or layout='obsidian'), writes to <category>/<topic>/<topic>.md"},
                "layout": {"type": "string", "default": "legacy"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["title", "content"],
        },
    },
    "kmm_list_categories": {
        "description": "List allowed closed-set note categories and fallback policy",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "kmm_health": {
        "description": "Get KMM health status including note counts, sync state, and service availability",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "kmm_list_drives": {
        "description": "List configured cloud storage drives",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "kmm_sync_notes": {
        "description": "Sync notes to configured cloud remote (enforces KMM_ALLOWED_REMOTE_PREFIXES)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "remote": {"type": "string"},
            },
        },
    },
}


def _tool_text(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    resp: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}]
    }
    if is_error:
        resp["isError"] = True
    return resp


def handle_tool_call(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = dict(arguments or {})
    try:
        if name == "kmm_ingest_link":
            res = ingest_link(
                args["url_or_path"],
                category=args.get("category"),
                topic=args.get("topic"),
                tags=args.get("tags"),
                expand_citations_flag=bool(args.get("expand_citations", True)),
                max_citations=int(args.get("max_citations", 5)),
                enrich_local_flag=bool(args.get("enrich_local", True)),
                enrich_web_flag=bool(args.get("enrich_web", False)),
                use_llm=bool(args.get("use_llm", True)),
                include_keyframes=bool(args.get("include_keyframes", False)),
                strategy=str(args.get("strategy", "auto")),
                sync_remote=args.get("sync_remote"),
                dry_run=bool(args.get("dry_run", False)),
            )
            return _tool_text(res)

        if name == "kmm_collect_web":
            result = collect_web(args["url"], strategy=str(args.get("strategy", "auto")))
            return _tool_text(
                {
                    "title": result.title,
                    "note_path": result.note_path,
                    "source_type": result.source_type,
                    "extractor": result.extractor,
                    "metadata": result.metadata,
                }
            )

        if name == "kmm_collect_video":
            result = collect_video(args["url"], strategy=str(args.get("strategy", "auto")))
            return _tool_text(
                {
                    "title": result.title,
                    "note_path": result.note_path,
                    "source_type": result.source_type,
                    "extractor": result.extractor,
                    "subtitles_count": len(result.subtitles),
                    "metadata": result.metadata,
                }
            )

        if name == "kmm_collect_article":
            result = collect_article(args["source"], args["keyword"])
            return _tool_text(
                {
                    "title": result.title,
                    "note_path": result.note_path,
                    "source_type": result.source_type,
                    "metadata": result.metadata,
                }
            )

        if name == "kmm_collect_document":
            result = collect_document(args["path"])
            return _tool_text(
                {
                    "title": result.title,
                    "note_path": result.note_path,
                    "source_type": result.source_type,
                    "metadata": result.metadata,
                }
            )

        if name == "kmm_expand_citations":
            candidates = extract_candidate_citations(
                args["content"],
                source_url=str(args.get("source_url", "")),
                max_refs=int(args.get("max_refs", 5)),
            )
            expanded = expand_citations(candidates, max_refs=int(args.get("max_refs", 5)))
            return _tool_text({"candidates": candidates, "references": expanded})

        if name == "kmm_search":
            query = preprocess_query(args["query"])
            results = search_notes(query["original"], domains=args.get("domains"))
            return _tool_text({"query": query, "results": results[:10]})

        if name == "kmm_analyze":
            knowledge = analyze_material(
                {"title": args.get("title", "cli-input"), "content": args["text"]},
                source_type=args.get("source_type", "article"),
            )
            return _tool_text(knowledge)

        if name == "kmm_create_note":
            if args.get("category") or args.get("layout") == "obsidian":
                from knowledge_collector.note_generator import generate_note

                note = generate_note(
                    {"title": args["title"], "content": args["content"], "tags": args.get("tags") or []},
                    template="note",
                    layout="obsidian",
                    category=args.get("category"),
                )
            else:
                note = create_note(
                    args["title"],
                    args["content"],
                    domain=args.get("domain", "personal"),
                    tags=args.get("tags"),
                )
            return _tool_text(note)

        if name == "kmm_list_categories":
            cfg = load_taxonomy()
            return _tool_text(
                {
                    "categories": list(cfg.allowed_names),
                    "fallback_category": cfg.fallback_category,
                    "confidence_threshold": cfg.confidence_threshold,
                }
            )

        if name == "kmm_health":
            from scripts.kmm_health_check import collect_health

            return _tool_text(collect_health())

        if name == "kmm_list_drives":
            return _tool_text({"drives": list_cloud_drives()})

        if name == "kmm_sync_notes":
            return _tool_text(sync_notes_to_cloud(remote=args.get("remote")))

        return _tool_text({"error": f"unknown tool: {name}"}, is_error=True)
    except Exception as exc:
        return _tool_text({"error": str(exc)}, is_error=True)


def process_rpc_request(request: dict[str, Any]) -> dict[str, Any] | None:
    method = request.get("method", "")
    rpc_id = request.get("id")

    if method == "initialize":
        req_proto = (request.get("params") or {}).get("protocolVersion") or SUPPORTED_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "protocolVersion": req_proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None if rpc_id is None else {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {"tools": [{"name": name, **schema} for name, schema in TOOLS.items()]},
        }
    if method == "tools/call":
        params = request.get("params") or {}
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})
        return {"jsonrpc": "2.0", "id": rpc_id, "result": handle_tool_call(tool_name, arguments)}
    if rpc_id is None:
        return None
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": f"unknown method: {method}"}}


def serve_stdio() -> None:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            request = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        resp = process_rpc_request(request)
        if resp is not None:
            print(json.dumps(resp, ensure_ascii=False), flush=True)


def create_http_server(host: str = "127.0.0.1", port: int = 9797) -> ThreadingHTTPServer:
    class KmmHttpHandler(BaseHTTPRequestHandler):
        server_version = "KMMMCP/0.3"

        def _write_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path in ("/", "/health"):
                self._write_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "version": SERVER_INFO["version"],
                        "transport": "http",
                        "tools": sorted(TOOLS.keys()),
                    },
                )
                return
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            if self.path not in ("/", "/mcp", "/rpc"):
                self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                request = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "invalid json"}},
                )
                return
            resp = process_rpc_request(request)
            self._write_json(HTTPStatus.OK, resp if resp is not None else {"jsonrpc": "2.0", "result": {}})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((host, port), KmmHttpHandler)


def serve_http(host: str = "127.0.0.1", port: int = 9797) -> int:
    server = create_http_server(host=host, port=port)
    actual_port = server.server_address[1]
    port_file = os.environ.get("KMM_MCP_PORT_FILE", "")
    if port_file:
        Path(port_file).write_text(str(actual_port), encoding="utf-8")
    print(f"KMM MCP HTTP listening on http://{host}:{actual_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KMM MCP server")
    parser.add_argument("--host", default=os.environ.get("KMM_MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("KMM_MCP_PORT", "9797")))
    args = parser.parse_args(argv)

    transport = os.environ.get("KMM_MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "stdio":
        serve_stdio()
        return 0
    if transport == "http":
        return serve_http(host=args.host, port=args.port)
    print(f"Unsupported KMM_MCP_TRANSPORT: {transport}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
