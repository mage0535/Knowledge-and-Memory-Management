#!/usr/bin/env python3
"""Unified HTTP + MCP service daemon for KMM v0.3.0.

Exposes Bearer-authenticated JSON endpoints on loopback (`127.0.0.1:18860`)
so sandboxed local clients (such as multi-agent sandboxes and Hermes) share
one extraction/refinement/sync engine cleanly.
"""

from __future__ import annotations

import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlparse


REPO = Path(__file__).resolve().parent.parent
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from knowledge_collector.pipeline import ingest_link
from knowledge_collector.taxonomy import load_taxonomy
from mcp_server import SERVER_INFO, TOOLS, handle_tool_call, process_rpc_request


def load_service_token() -> str:
    val = os.environ.get("KMM_SERVICE_TOKEN", "").strip()
    if val:
        return val
    token_file = os.environ.get("KMM_SERVICE_TOKEN_FILE", "").strip()
    if token_file and Path(token_file).is_file():
        return Path(token_file).read_text(encoding="utf-8").strip()
    return ""


def _is_authorized(headers: Any, expected_token: str) -> bool:
    if not expected_token:
        return True
    auth_header = str(headers.get("Authorization") or "").strip()
    expected_header = f"Bearer {expected_token}"
    return hmac.compare_digest(auth_header.encode("utf-8"), expected_header.encode("utf-8"))


def create_service_server(
    host: str | None = None,
    port: int | None = None,
    *,
    token: str | None = None,
) -> ThreadingHTTPServer:
    bind_host = host or os.environ.get("KMM_SERVICE_HOST", "127.0.0.1")
    bind_port = port if port is not None else int(os.environ.get("KMM_SERVICE_PORT", "18860"))
    expected_bearer = load_service_token() if token is None else token

    class KmmServiceHandler(BaseHTTPRequestHandler):
        server_version = "KMMService/0.3"

        def _write_json(self, status: HTTPStatus, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length < 0 or length > 2 * 1024 * 1024:
                raise ValueError("request body length invalid or too large")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON object expected")
            return parsed

        def _require_auth(self) -> bool:
            if _is_authorized(self.headers, expected_bearer):
                return True
            self._write_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
            return False

        def do_GET(self) -> None:
            req_path = urlparse(self.path).path
            if req_path in ("/", "/health"):
                if not self._require_auth():
                    return
                cfg = load_taxonomy()
                self._write_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "status": "ok",
                        "version": SERVER_INFO["version"],
                        "categories": list(cfg.allowed_names),
                        "fallback_category": cfg.fallback_category,
                        "tools": sorted(TOOLS.keys()),
                    },
                )
                return
            if req_path == "/categories":
                if not self._require_auth():
                    return
                cfg = load_taxonomy()
                self._write_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "categories": list(cfg.allowed_names),
                        "fallback_category": cfg.fallback_category,
                        "confidence_threshold": cfg.confidence_threshold,
                    },
                )
                return
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            if not self._require_auth():
                return
            req_path = urlparse(self.path).path
            try:
                body = self._read_json()
            except Exception as exc:
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}},
                )
                return

            if req_path in ("/mcp", "/rpc"):
                resp = process_rpc_request(body)
                self._write_json(HTTPStatus.OK, resp if resp is not None else {"jsonrpc": "2.0", "result": {}})
                return

            if req_path == "/v1/ingest":
                url_or_path = str(body.get("url_or_path") or body.get("url") or "").strip()
                if not url_or_path:
                    self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "url_or_path is required"})
                    return
                try:
                    result = ingest_link(
                        url_or_path,
                        category=body.get("category"),
                        topic=body.get("topic"),
                        tags=body.get("tags"),
                        expand_citations_flag=bool(body.get("expand_citations", True)),
                        max_citations=int(body.get("max_citations", 5)),
                        enrich_local_flag=bool(body.get("enrich_local", True)),
                        enrich_web_flag=bool(body.get("enrich_web", False)),
                        use_llm=bool(body.get("use_llm", True)),
                        include_keyframes=bool(body.get("include_keyframes", False)),
                        strategy=str(body.get("strategy", "auto")),
                        sync_remote=body.get("sync_remote"),
                        dry_run=bool(body.get("dry_run", False)),
                    )
                    self._write_json(HTTPStatus.OK, result)
                except Exception as exc:
                    self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if req_path.startswith("/v1/tools/"):
                tool_name = req_path[len("/v1/tools/"):].strip("/")
                args = body["arguments"] if isinstance(body.get("arguments"), dict) else body
                result = handle_tool_call(tool_name, args)
                self._write_json(HTTPStatus.OK, result)
                return

            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((bind_host, bind_port), KmmServiceHandler)


def main() -> int:
    server = create_service_server()
    host, port = server.server_address
    print(f"KMM HTTP+MCP service listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
