"""Channel adapter registry and helpers for KMM content ingestion."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ChannelContent:
    source_platform: str
    source_url: str
    title: str
    author: str = ""
    published_at: str = ""
    language: str = "unknown"
    content_blocks: list[dict[str, Any]] = field(default_factory=list)
    image_assets: list[str] = field(default_factory=list)
    extraction_quality: str = "unknown"
    metadata: dict[str, Any] = field(default_factory=dict)


class ChannelAdapter(ABC):
    platform: str = "generic"

    @abstractmethod
    def can_handle(self, url_or_id: str) -> bool: ...

    @abstractmethod
    def fetch(self, url_or_id: str) -> ChannelContent: ...

    def normalize(self, content: ChannelContent) -> list[dict[str, Any]]:
        return content.content_blocks


def fail_content(platform: str, url: str, error: str, *, title: str = "", blocked: bool = False) -> ChannelContent:
    meta: dict[str, Any] = {"error": error}
    if blocked:
        meta["blocked"] = True
    return ChannelContent(source_platform=platform, source_url=url, title=title or f"{platform} error", extraction_quality="failed", metadata=meta)


CHANNEL_REGISTRY: dict[str, ChannelAdapter] = {}


def register_adapter(adapter: ChannelAdapter) -> None:
    CHANNEL_REGISTRY[adapter.platform] = adapter


def resolve_adapter(platform: str) -> ChannelAdapter | None:
    return CHANNEL_REGISTRY.get(platform)


def collect_from_channel(platform: str, url_or_id: str) -> ChannelContent | None:
    adapter = resolve_adapter(platform)
    return adapter.fetch(url_or_id) if adapter and adapter.can_handle(url_or_id) else None


def list_supported_platforms() -> list[str]:
    return list(CHANNEL_REGISTRY.keys())


for _mod in ("x", "github", "zhihu", "juejin", "arxiv", "hackernews", "wechat", "reddit", "csdn", "xiaohongshu"):
    try:
        __import__(f"knowledge_collector.channels.{_mod}", fromlist=["_"])
    except (ImportError, ModuleNotFoundError):
        pass
