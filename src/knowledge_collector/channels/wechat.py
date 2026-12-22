"""WeChat Official Account article channel adapter."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, fail_content, register_adapter
from ._http import http_get

WECHAT_BLOCK_MARKERS = ("当前环境异常", "环境异常", "完成验证", "去验证", "该内容已被发布者删除")


class WechatAdapter(ChannelAdapter):
    platform = "wechat"

    def can_handle(self, url_or_id: str) -> bool:
        return "mp.weixin.qq.com" in url_or_id or url_or_id.startswith("wechat:")

    def fetch(self, url_or_id: str) -> ChannelContent:
        url = url_or_id.replace("wechat:", "", 1).strip()
        try:
            _c, final_url, html = http_get(url, timeout=20, impersonate=True, headers={"Referer": "https://mp.weixin.qq.com/"})
        except Exception as exc:
            return fail_content("wechat", url, str(exc), title="WeChat Article")

        soup = BeautifulSoup(html, "html.parser")
        txt = lambda sel: (el.get_text(strip=True) if (el := soup.select_one(sel)) else "") or ""
        title, author, published_at = txt("#activity-name"), txt("#js_name"), txt("#publish_time")
        ce = soup.select_one("#js_content")
        body = ce.get_text("\n", strip=True) if ce else ""
        if not body and any(m in soup.get_text(" ", strip=True) for m in WECHAT_BLOCK_MARKERS):
            return fail_content("wechat", final_url or url, "wechat_verification_required", title="WeChat Verification Required", blocked=True)
        if not body:
            return fail_content("wechat", final_url or url, "empty #js_content body", title=title or "WeChat Article")

        outbound = [{"url": h, "text": a.get_text(" ", strip=True)[:120]} for a in ce.find_all("a", href=True) if (h := str(a.get("href") or "").strip()).startswith(("http://", "https://"))]
        images = [s for img in ce.select("img") if (s := img.get("data-src") or img.get("src", ""))]
        return ChannelContent(
            source_platform="wechat", source_url=final_url or url, title=title or "WeChat Article", author=author, published_at=published_at,
            language="zh" if re.search(r"[\u4e00-\u9fff]", body) else "unknown",
            content_blocks=[{"type": "text", "text": f"# {title or 'WeChat Article'}\n\nAuthor: {author} | Published: {published_at}\n\n{body}", "order": 0, "source_ref": url}],
            image_assets=images, extraction_quality="high", metadata={"outbound_links": outbound[:25]},
        )


register_adapter(WechatAdapter())
