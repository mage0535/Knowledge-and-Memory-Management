"""AnySearch MCP Streamable HTTP direct client."""

from __future__ import annotations

import json
import logging
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

logger = logging.getLogger("kmm.augmentation.anysearch")


class AnySearchError(Exception):
    pass


class AnySearchClient:
    def __init__(self, api_key: str = "", endpoint: str = "https://api.anysearch.com/mcp"):
        self.endpoint = endpoint.rstrip("/")
        self.headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {api_key}"} if api_key else {})}
        self._initialized = False

    def search(self, query: str, domain: str = "", sub_domain: str = "", max_results: int = 10, freshness: str = "", content_types: Optional[list[str]] = None) -> list[dict]:
        args = {"query": query, "max_results": max_results, **({k: v for k, v in (("domain", domain), ("sub_domain", sub_domain), ("freshness", freshness), ("content_types", content_types)) if v})}
        return self._call_tool("search", args)

    def batch_search(self, queries: list[dict]) -> list[list[dict]]:
        res = self._call_tool("batch_search", {"queries": queries})
        return res if isinstance(res, list) else [res]

    def list_domains(self) -> list[dict]:
        return self._call_tool("list_domains", {})

    def extract_detail(self, url: str) -> dict[str, str]:
        res = self._call_tool("extract", {"url": url})
        if isinstance(res, dict):
            return {"url": str(res.get("url") or url), "title": str(res.get("title") or ""), "content": str(res.get("content") or "")}
        if isinstance(res, list):
            return {"url": url, "title": "", "content": "\n".join(str(r.get("text") or "") for r in res if isinstance(r, dict) and r.get("text"))}
        return {"url": url, "title": "", "content": str(res or "")}

    def extract(self, url: str) -> str:
        return self.extract_detail(url)["content"]

    def _call_tool(self, tool_name: str, arguments: dict) -> Any:
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}}).encode("utf-8")
        try:
            with urlopen(Request(self.endpoint, data=payload, headers=self.headers, method="POST"), timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            raise AnySearchError(f"HTTP {e.code}: {e.reason}") from e
        except URLError as e:
            raise AnySearchError(f"网络错误: {e.reason}") from e
        except json.JSONDecodeError as e:
            raise AnySearchError(f"响应不是合法 JSON: {e}") from e
        except TimeoutError:
            raise AnySearchError("请求超时 (30s)")
        if "error" in body:
            err = body["error"]
            raise AnySearchError(f"MCP 错误 [{err.get('code', '?')}]: {err.get('message', '未知')}")
        content = body.get("result", {}).get("content", [])
        return self._parse_content(content) or content

    @staticmethod
    def _parse_content(content: list) -> Any:
        for item in content:
            if text := item.get("text", ""):
                try:
                    return json.loads(text)
                except (json.JSONDecodeError, TypeError):
                    continue
        return None
