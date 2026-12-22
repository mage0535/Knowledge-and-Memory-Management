#!/usr/bin/env python3
"""Zero-dependency MCP stdio-to-HTTP proxy for sandboxed agents and local runtimes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


def _load_token() -> str:
    val = os.environ.get("KMM_SERVICE_TOKEN", "").strip()
    if val:
        return val
    token_file = os.environ.get("KMM_SERVICE_TOKEN_FILE", "").strip()
    if token_file and Path(token_file).is_file():
        return Path(token_file).read_text(encoding="utf-8").strip()
    return ""


def main() -> int:
    service_url = os.environ.get("KMM_SERVICE_URL", "http://127.0.0.1:18860").rstrip("/")
    endpoint = f"{service_url}/mcp"
    bearer = _load_token()
    timeout = float(os.environ.get("KMM_PROXY_TIMEOUT", "180"))
    opener = build_opener(ProxyHandler({}))

    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue

        method = payload.get("method", "")
        rpc_id = payload.get("id")
        if method in ("notifications/initialized", "notifications/cancelled") and rpc_id is None:
            continue

        headers = {"Content-Type": "application/json"}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"

        req = Request(endpoint, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        try:
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
            if rpc_id is not None and body.strip():
                print(body.strip(), flush=True)
        except HTTPError as exc:
            if rpc_id is not None:
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {"code": -32000, "message": f"KMM service HTTP {exc.code}: {exc.reason}"},
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
        except (URLError, TimeoutError, OSError) as exc:
            if rpc_id is not None:
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {"code": -32000, "message": f"KMM service unreachable: {exc}"},
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
