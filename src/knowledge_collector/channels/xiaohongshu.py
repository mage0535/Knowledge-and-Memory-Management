"""Xiaohongshu (RedNote) image-first and note SSR channel adapter."""

from __future__ import annotations

import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Any

from bs4 import BeautifulSoup
import requests

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import DEFAULT_HEADERS, extract_markdown_links, http_get


XHS_BLOCK_MARKERS = ("安全验证", "请登录后查看", "访问异常", "captcha")


class XiaohongshuAdapter(ChannelAdapter):
    platform = "xiaohongshu"

    def can_handle(self, url_or_id: str) -> bool:
        return (
            "xiaohongshu.com" in url_or_id
            or "xhslink.com" in url_or_id
            or "rednote" in url_or_id.lower()
        )

    def fetch(self, url_or_id: str) -> ChannelContent:
        try:
            _code, final_url, html = http_get(
                url_or_id,
                timeout=20,
                impersonate=True,
                headers={"Referer": "https://www.xiaohongshu.com/"},
            )
        except Exception as exc:
            return ChannelContent(
                source_platform="xiaohongshu",
                source_url=url_or_id,
                title="Xiaohongshu Post",
                extraction_quality="failed",
                metadata={"error": str(exc)},
            )

        state_data = _extract_initial_state(html)
        soup = BeautifulSoup(html, "html.parser")
        title_elem = soup.select_one("title")
        title = (state_data.get("title") or (title_elem.get_text(strip=True) if title_elem else "") or "Xiaohongshu Post").strip()

        desc_elem = soup.select_one("#detail-desc") or soup.select_one(".desc") or soup.select_one(".note-text")
        description = (state_data.get("desc") or (desc_elem.get_text(" ", strip=True) if desc_elem else "")).strip()
        author = str(state_data.get("author") or "").strip()

        images: list[str] = list(state_data.get("images") or ())
        if not images:
            for img in soup.select("img"):
                src = img.get("src") or img.get("data-src", "")
                if not src or "data:image" in src or "avatar" in str(src).lower():
                    continue
                if src.startswith("//"):
                    src = f"https:{src}"
                if src not in images:
                    images.append(src)

        page_text = soup.get_text(" ", strip=True)
        if not description and not images and any(m in page_text for m in XHS_BLOCK_MARKERS):
            return ChannelContent(
                source_platform="xiaohongshu",
                source_url=final_url or url_or_id,
                title="Xiaohongshu Verification Required",
                extraction_quality="failed",
                metadata={"error": "xiaohongshu_verification_required", "blocked": True},
            )
        if not description and not images:
            return ChannelContent(
                source_platform="xiaohongshu",
                source_url=final_url or url_or_id,
                title=title,
                extraction_quality="failed",
                metadata={"error": "no Xiaohongshu content extracted"},
            )

        blocks: list[dict[str, Any]] = [{
            "type": "text",
            "text": f"# {title}\n" + (f"Author: {author}\n" if author else "") + f"\n{description}",
            "order": 0,
            "source_ref": final_url or url_or_id,
        }]

        for src in images[:12]:
            ocr_text = _ocr_image_url(src)
            if ocr_text:
                blocks.append({
                    "type": "image",
                    "text": f"Image: {src}\nOCR: {ocr_text}",
                    "order": len(blocks),
                    "metadata": {"url": src},
                })

        return ChannelContent(
            source_platform="xiaohongshu",
            source_url=final_url or url_or_id,
            title=title[:200],
            author=author,
            language="zh",
            content_blocks=blocks,
            image_assets=images,
            extraction_quality="high" if description else "medium",
            metadata={
                "image_count": len(images),
                "outbound_links": extract_markdown_links(description),
            },
        )


def _extract_initial_state(html: str) -> dict[str, Any]:
    match = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", html, flags=re.DOTALL)
    if not match:
        return {}
    raw_json = match.group(1).replace(":undefined", ":null")
    try:
        data = json.loads(raw_json)
    except ValueError:
        return {}
    note_map = ((data.get("note") or {}).get("noteDetailMap")) or {}
    if not isinstance(note_map, dict):
        return {}
    for entry in note_map.values():
        note = (entry or {}).get("note") if isinstance(entry, dict) else None
        if not isinstance(note, dict):
            continue
        imgs = []
        for item in note.get("imageList") or ():
            if isinstance(item, dict):
                url = item.get("urlDefault") or item.get("url") or ""
                if url:
                    imgs.append(str(url))
        return {
            "title": str(note.get("title") or ""),
            "desc": str(note.get("desc") or ""),
            "author": str(((note.get("user") or {}).get("nickname")) or ""),
            "images": imgs,
        }
    return {}


def _ocr_image_url(url: str) -> str:
    try:
        with TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "frame.png"
            resp = requests.get(
                url,
                timeout=10,
                headers={"User-Agent": DEFAULT_HEADERS["User-Agent"], "Referer": "https://www.xiaohongshu.com/"},
            )
            resp.raise_for_status()
            img_path.write_bytes(resp.content)
            return _ocr_image_file(str(img_path))
    except Exception:
        return ""


def _ocr_image_file(path: str) -> str:
    from ..scene_detector import ocr_frame
    return ocr_frame(path)


register_adapter(XiaohongshuAdapter())
