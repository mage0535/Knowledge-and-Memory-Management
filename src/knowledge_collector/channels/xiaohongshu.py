"""Xiaohongshu (RedNote) SSR + keyframe OCR channel adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Any

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, fail_content, register_adapter
from ._http import DEFAULT_HEADERS, extract_markdown_links, get_pooled_session, http_get, read_limited_bytes, validate_public_url

XHS_BLOCK_MARKERS = ("安全验证", "请登录后查看", "访问异常", "captcha")


class XiaohongshuAdapter(ChannelAdapter):
    platform = "xiaohongshu"

    def can_handle(self, url_or_id: str) -> bool:
        return "xiaohongshu.com" in url_or_id or "xhslink.com" in url_or_id or "rednote" in url_or_id.lower()

    def fetch(self, url_or_id: str) -> ChannelContent:
        try:
            _c, final_url, html = http_get(url_or_id, timeout=20, impersonate=True, headers={"Referer": "https://www.xiaohongshu.com/"})
        except Exception as exc:
            return fail_content("xiaohongshu", url_or_id, str(exc), title="Xiaohongshu Post")
        st, soup = _extract_initial_state(html), BeautifulSoup(html, "html.parser")
        t_el, d_el = soup.select_one("title"), soup.select_one("#detail-desc") or soup.select_one(".desc") or soup.select_one(".note-text")
        title = (st.get("title") or (t_el.get_text(strip=True) if t_el else "") or "Xiaohongshu Post").strip()
        desc = (st.get("desc") or (d_el.get_text(" ", strip=True) if d_el else "")).strip()
        author, images = str(st.get("author") or "").strip(), list(st.get("images") or ())
        if not images:
            for img in soup.select("img"):
                s = str(img.get("src") or img.get("data-src") or "")
                if s and "data:image" not in s and "avatar" not in s.lower():
                    s = f"https:{s}" if s.startswith("//") else s
                    if s not in images:
                        images.append(s)
        if not desc and not images:
            blocked = any(m in soup.get_text(" ", strip=True) for m in XHS_BLOCK_MARKERS)
            return fail_content("xiaohongshu", final_url or url_or_id, "xiaohongshu_verification_required" if blocked else "no Xiaohongshu content extracted", title="Xiaohongshu Verification Required" if blocked else title, blocked=blocked)
        img_md = "\n\n".join(f"![配图{i}]({src})" for i, src in enumerate(images[:15], 1))
        body_txt = f"# {title}\n" + (f"Author: {author}\n" if author else "") + f"\n{desc}" + (f"\n\n{img_md}" if img_md else "")
        blocks: list[dict[str, Any]] = [{"type": "text", "text": body_txt.strip(), "order": 0, "source_ref": final_url or url_or_id}]
        if os.environ.get("KMM_XHS_INLINE_OCR") == "1":
            for src in images[:12]:
                if (ocr := _ocr_image_url(src)):
                    blocks.append({"type": "image", "text": f"Image: {src}\nOCR: {ocr}", "order": len(blocks), "metadata": {"url": src}})
        return ChannelContent(source_platform="xiaohongshu", source_url=final_url or url_or_id, title=title[:200], author=author, language="zh", content_blocks=blocks, image_assets=images, extraction_quality="high" if desc else "medium", metadata={"image_count": len(images), "outbound_links": extract_markdown_links(desc)})


def _extract_initial_state(html: str) -> dict[str, Any]:
    if not (m := re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", html, flags=re.DOTALL)):
        return {}
    try:
        nmap = ((json.loads(m.group(1).replace(":undefined", ":null")).get("note") or {}).get("noteDetailMap")) or {}
    except ValueError:
        return {}
    for entry in (nmap.values() if isinstance(nmap, dict) else ()):
        if isinstance(note := ((entry or {}).get("note") if isinstance(entry, dict) else None), dict):
            imgs = [str(u) for item in (note.get("imageList") or ()) if isinstance(item, dict) and (u := item.get("urlDefault") or item.get("url"))]
            return {"title": str(note.get("title") or ""), "desc": str(note.get("desc") or ""), "author": str(((note.get("user") or {}).get("nickname")) or ""), "images": imgs}
    return {}


def _ocr_image_url(url: str) -> str:
    try:
        validate_public_url(url, check_dns=False)
        with TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "frame.png"
            resp = get_pooled_session().get(url, timeout=10, stream=True, headers={"User-Agent": DEFAULT_HEADERS["User-Agent"], "Referer": "https://www.xiaohongshu.com/"})
            resp.raise_for_status()
            img_path.write_bytes(read_limited_bytes(resp, max_bytes=8 * 1024 * 1024))
            return _ocr_image_file(str(img_path))
    except Exception:
        return ""


def _ocr_image_file(path: str) -> str:
    from ..scene_detector import ocr_frame
    return ocr_frame(path)


register_adapter(XiaohongshuAdapter())
