#!/usr/bin/env python3
"""Hardened unified HTTP + MCP service daemon for KMM v0.4.0."""

from __future__ import annotations

import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
from typing import Any
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from knowledge_collector.pipeline import ingest_link
from knowledge_collector.taxonomy import load_taxonomy
from mcp_server import SERVER_INFO, TOOLS, handle_tool_call, process_rpc_request
from runtime_support import http_request_context


def load_service_token() -> str:
    if (val := os.environ.get("KMM_SERVICE_TOKEN", "").strip()):
        return val
    tf = os.environ.get("KMM_SERVICE_TOKEN_FILE", "").strip()
    return Path(tf).read_text(encoding="utf-8").strip() if (tf and Path(tf).is_file()) else ""


def _is_authorized(headers: Any, expected_token: str) -> bool:
    if not expected_token:
        return True
    return hmac.compare_digest(str(headers.get("Authorization") or "").strip().encode("utf-8"), f"Bearer {expected_token}".encode("utf-8"))


class _HardenedHTTPServer(ThreadingHTTPServer):
    daemon_threads, allow_reuse_address, request_queue_size = True, True, 32


def create_service_server(host: str | None = None, port: int | None = None, *, token: str | None = None, allow_unauth: bool = False, anonymous: bool = False) -> ThreadingHTTPServer:
    bind_host, bind_port = host or os.environ.get("KMM_SERVICE_HOST", "127.0.0.1"), port if port is not None else int(os.environ.get("KMM_SERVICE_PORT", "18860"))
    expected = "" if anonymous else (load_service_token() if token is None else token)
    if not expected and not (allow_unauth or anonymous) and os.environ.get("KMM_ALLOW_UNAUTHENTICATED", "").strip() != "1":
        raise RuntimeError("KMM service requires KMM_SERVICE_TOKEN or KMM_SERVICE_TOKEN_FILE (fail-closed)")

    req_sem = threading.BoundedSemaphore(max(1, int(os.environ.get("KMM_MAX_CONCURRENT_REQUESTS", "16"))))
    sock_timeout = float(os.environ.get("KMM_HTTP_SOCKET_TIMEOUT", "30"))

    class KmmServiceHandler(BaseHTTPRequestHandler):
        server_version = "KMMService/0.4"

        def setup(self) -> None:
            super().setup()
            try:
                self.connection.settimeout(sock_timeout)
            except OSError:
                pass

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
            parsed = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON object expected")
            return parsed

        def _require_auth(self) -> bool:
            if _is_authorized(self.headers, expected):
                return True
            self._write_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
            return False

        def do_GET(self) -> None:
            if not self._require_auth():
                return
            req_path = urlparse(self.path).path
            if req_path in ("/", "/health", "/categories"):
                cfg = load_taxonomy()
                base = {"ok": True, "categories": list(cfg.allowed_names), "fallback_category": cfg.fallback_category}
                extra = {"confidence_threshold": cfg.confidence_threshold} if req_path == "/categories" else {"status": "ok", "version": SERVER_INFO["version"], "transport": "http", "tools": sorted(TOOLS)}
                self._write_json(HTTPStatus.OK, {**base, **extra})
                return
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            if not self._require_auth():
                return
            if not req_sem.acquire(blocking=False):
                self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "server busy; concurrent request limit reached"})
                return
            try:
                req_path = urlparse(self.path).path
                try:
                    body = self._read_json()
                except Exception as exc:
                    self._write_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
                    return

                with http_request_context(True):
                    if req_path in ("/", "/mcp", "/rpc"):
                        resp = process_rpc_request(body)
                        self._write_json(HTTPStatus.OK, resp if resp is not None else {"jsonrpc": "2.0", "result": {}})
                        return
                    if req_path == "/v1/ingest":
                        if not (uop := str(body.get("url_or_path") or body.get("url") or "").strip()):
                            self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "url_or_path is required"})
                            return
                        try:
                            res = ingest_link(
                                uop, category=body.get("category"), topic=body.get("topic"), tags=body.get("tags"),
                                expand_citations_flag=bool(body.get("expand_citations", True)), max_citations=max(0, min(int(body.get("max_citations", 5)), 10)),
                                enrich_local_flag=bool(body.get("enrich_local", True)), enrich_web_flag=bool(body.get("enrich_web", False)),
                                use_llm=bool(body.get("use_llm", True)), include_keyframes=bool(body.get("include_keyframes", False)),
                                strategy=str(body.get("strategy", "auto")), sync_remote=body.get("sync_remote"), dry_run=bool(body.get("dry_run", False)),
                                download_images=bool(body.get("download_images", True)), vlm_diagrams=bool(body.get("vlm_diagrams", True)),
                                deep_note=bool(body.get("deep_note", True)), save_source_archive=bool(body.get("save_source_archive", True)),
                                model_profile=str(body.get("model_profile", "auto")), model=body.get("model"),
                            )
                            self._write_json(HTTPStatus.OK, res)
                        except PermissionError as exc:
                            self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
                        except ValueError as exc:
                            self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                        except Exception as exc:
                            self._write_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                        return
                    if req_path.startswith("/v1/tools/"):
                        args = body["arguments"] if isinstance(body.get("arguments"), dict) else body
                        self._write_json(HTTPStatus.OK, handle_tool_call(req_path[len("/v1/tools/"):].strip("/"), args))
                        return
                self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            finally:
                req_sem.release()

        def log_message(self, format: str, *args: Any) -> None:
            return

    return _HardenedHTTPServer((bind_host, bind_port), KmmServiceHandler)


def main() -> int:
    server = create_service_server()
    print(f"KMM HTTP+MCP service listening on http://{server.server_address[0]}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
