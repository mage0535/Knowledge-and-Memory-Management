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
    if (val := os.environ.get("KMM_SERVICE_TOKEN", "").strip()):
        return val
    tf = os.environ.get("KMM_SERVICE_TOKEN_FILE", "").strip()
    return Path(tf).read_text(encoding="utf-8").strip() if (tf and Path(tf).is_file()) else ""


def main() -> int:
    endpoint = f"{os.environ.get('KMM_SERVICE_URL', 'http://127.0.0.1:18860').rstrip('/')}/mcp"
    bearer, timeout, opener = _load_token(), float(os.environ.get("KMM_PROXY_TIMEOUT", "180")), build_opener(ProxyHandler({}))
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {bearer}"} if bearer else {})}

    for line in sys.stdin:
        if not (raw := line.strip()):
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        rpc_id = payload.get("id")
        if payload.get("method") in ("notifications/initialized", "notifications/cancelled") and rpc_id is None:
            continue
        req = Request(endpoint, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        try:
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8").strip()
            if rpc_id is not None and body:
                print(body, flush=True)
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            if rpc_id is not None:
                msg = f"KMM service HTTP {exc.code}: {exc.reason}" if isinstance(exc, HTTPError) else f"KMM service unreachable: {exc}"
                print(json.dumps({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32000, "message": msg}}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
