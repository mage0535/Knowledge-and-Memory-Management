"""WeChat Official Account article channel adapter."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import http_get


WECHAT_BLOCK_MARKERS = (
    "当前环境异常",
    "环境异常",
    "完成验证",
    "去验证",
    "该内容已被发布者删除",
)


class WechatAdapter(ChannelAdapter):
    platform = "wechat"

    def can_handle(self, url_or_id: str) -> bool:
        return (
            "mp.weixin.qq.com" in url_or_id
            or url_or_id.startswith("wechat:")
        )

    def fetch(self, url_or_id: str) -> ChannelContent:
        url = url_or_id.replace("wechat:", "", 1).strip()
        try:
            _code, final_url, html = http_get(
                url,
                timeout=20,
                impersonate=True,
                headers={"Referer": "https://mp.weixin.qq.com/"},
            )
        except Exception as exc:
            return ChannelContent(
                source_platform="wechat",
                source_url=url,
                title="WeChat Article",
                extraction_quality="failed",
                metadata={"error": str(exc)},
            )

        soup = BeautifulSoup(html, "html.parser")
        title_elem = soup.select_one("#activity-name")
        author_elem = soup.select_one("#js_name")
        date_elem = soup.select_one("#publish_time")
        content_elem = soup.select_one("#js_content")

        title = (title_elem.get_text(strip=True) if title_elem else None) or ""
        author = (author_elem.get_text(strip=True) if author_elem else "") or ""
        published_at = (date_elem.get_text(strip=True) if date_elem else "") or ""
        body = content_elem.get_text("\n", strip=True) if content_elem else ""

        page_text = soup.get_text(" ", strip=True)
        if not body and any(marker in page_text for marker in WECHAT_BLOCK_MARKERS):
            return ChannelContent(
                source_platform="wechat",
                source_url=final_url or url,
                title="WeChat Verification Required",
                extraction_quality="failed",
                metadata={"error": "wechat_verification_required", "blocked": True},
            )
        if not body:
            return ChannelContent(
                source_platform="wechat",
                source_url=final_url or url,
                title=title or "WeChat Article",
                extraction_quality="failed",
                metadata={"error": "empty #js_content body"},
            )

        outbound_links = []
        if content_elem:
            for a in content_elem.find_all("a", href=True):
                href = str(a.get("href") or "").strip()
                if href.startswith(("http://", "https://")):
                    outbound_links.append({"url": href, "text": a.get_text(" ", strip=True)[:120]})

        blocks = [{
            "type": "text",
            "text": f"# {title or 'WeChat Article'}\n\nAuthor: {author} | Published: {published_at}\n\n{body}",
            "order": 0,
            "source_ref": url,
        }]

        images = []
        if content_elem:
            for img in content_elem.select("img"):
                src = img.get("data-src") or img.get("src", "")
                if src:
                    images.append(src)

        return ChannelContent(
            source_platform="wechat",
            source_url=final_url or url,
            title=title or "WeChat Article",
            author=author,
            published_at=published_at,
            language="zh" if bool(re.search(r"[\u4e00-\u9fff]", body)) else "unknown",
            content_blocks=blocks,
            image_assets=images,
            extraction_quality="high",
            metadata={"outbound_links": outbound_links[:25]},
        )


register_adapter(WechatAdapter())
