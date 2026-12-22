"""GitHub repository, file blob, issue/PR, and gist channel adapter.

Uses raw.githubusercontent.com and HTML parsing first so unauthenticated runs
do not hit api.github.com's strict shared-IP rate limit (403). Uses API only
when GITHUB_TOKEN / GH_TOKEN is configured.
"""

from __future__ import annotations

import os
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, register_adapter
from ._http import extract_markdown_links, http_get, http_get_json


GITHUB_HOSTS = {"github.com", "www.github.com", "gist.github.com", "raw.githubusercontent.com"}


class GitHubAdapter(ChannelAdapter):
    platform = "github"

    def can_handle(self, url_or_id: str) -> bool:
        parsed = urlparse((url_or_id or "").strip())
        return parsed.netloc.lower() in GITHUB_HOSTS

    def fetch(self, url_or_id: str) -> ChannelContent:
        parsed = urlparse(url_or_id.strip())
        host = parsed.netloc.lower()
        parts = [p for p in parsed.path.strip("/").split("/") if p]

        try:
            if host == "raw.githubusercontent.com":
                return self._fetch_raw(url_or_id)
            if host == "gist.github.com":
                return self._fetch_html_discussion(url_or_id, title_fallback="GitHub Gist")
            if len(parts) >= 4 and parts[2] == "blob":
                owner, repo, _blob, ref = parts[0], parts[1], parts[2], parts[3]
                file_path = "/".join(parts[4:])
                raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{file_path}"
                return self._fetch_raw(raw_url, source_url=url_or_id)
            if len(parts) >= 4 and parts[2] in {"issues", "pull", "discussions"}:
                return self._fetch_html_discussion(url_or_id, title_fallback=f"{parts[0]}/{parts[1]} #{parts[3]}")
            if len(parts) >= 2:
                return self._fetch_repo(parts[0], parts[1], url_or_id, parts)
        except Exception as exc:
            return ChannelContent(
                source_platform="github",
                source_url=url_or_id,
                title="GitHub Resource",
                extraction_quality="failed",
                metadata={"error": str(exc)},
            )

        return ChannelContent(
            source_platform="github",
            source_url=url_or_id,
            title="GitHub",
            extraction_quality="failed",
            metadata={"error": "unsupported GitHub path"},
        )

    def _fetch_raw(self, raw_url: str, source_url: str | None = None) -> ChannelContent:
        _code, _final, text = http_get(raw_url, timeout=20)
        title = raw_url.rsplit("/", 1)[-1] or raw_url
        first_heading = re.search(r"^#\s+(.+)$", text, flags=re.MULTILINE)
        if first_heading:
            title = first_heading.group(1).strip()
        links = extract_markdown_links(text)
        return ChannelContent(
            source_platform="github",
            source_url=source_url or raw_url,
            title=title[:180],
            content_blocks=[{"type": "text", "text": text, "order": 0, "source_ref": source_url or raw_url}],
            extraction_quality="high" if text.strip() else "low",
            metadata={"outbound_links": links},
        )

    def _fetch_repo(self, owner: str, repo: str, url: str, parts: list[str]) -> ChannelContent:
        ref = parts[3] if len(parts) >= 4 and parts[2] == "tree" else ""
        description = ""
        topics: list[str] = []
        html_links: list[dict[str, str]] = []
        html_title = f"{owner}/{repo}"

        # Optional authenticated REST metadata when user explicitly configured a PAT.
        gh_pat = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
        if gh_pat:
            try:
                api_data = http_get_json(
                    f"https://api.github.com/repos/{owner}/{repo}",
                    headers={"Authorization": f"Bearer {gh_pat}"},
                    timeout=15,
                )
                description = str(api_data.get("description") or "").strip()
                topics = list(api_data.get("topics") or [])
                if not ref and api_data.get("default_branch"):
                    ref = str(api_data["default_branch"])
                if api_data.get("homepage"):
                    html_links.append({"url": str(api_data["homepage"]), "text": "Homepage"})
            except Exception:
                pass

        # Fetch HTML page for description/topics/about links (no rate-limit 403).
        readme_from_html = ""
        try:
            _code, _final, html = http_get(url, timeout=20, impersonate=True)
            soup = BeautifulSoup(html, "html.parser")
            meta_desc = soup.find("meta", attrs={"name": "description"})
            if meta_desc and meta_desc.get("content") and not description:
                description = str(meta_desc["content"]).strip()
            for tag in soup.select("a.topic-tag"):
                t = tag.get_text(" ", strip=True)
                if t and t not in topics:
                    topics.append(t)
            for a in soup.select("div.BorderGrid a[href^='http']"):
                href = str(a.get("href") or "").strip()
                if href:
                    html_links.append({"url": href, "text": a.get_text(" ", strip=True)[:100]})
            article = soup.select_one("article.markdown-body")
            if article:
                readme_from_html = article.get_text("\n", strip=True)
        except Exception:
            pass

        # Prefer raw Markdown README for clean structure + exact links.
        readme_md = ""
        candidates = (
            [f"{ref}/README.md", f"{ref}/readme.md"]
            if ref
            else [
                "HEAD/README.md",
                "main/README.md",
                "master/README.md",
                "main/readme.md",
                "master/readme.md",
                "HEAD/README.zh-CN.md",
            ]
        )
        for suffix in candidates:
            raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{suffix}"
            try:
                _code, _final, candidate_text = http_get(raw_url, timeout=15)
                if candidate_text and candidate_text.strip():
                    readme_md = candidate_text.strip()
                    break
            except Exception:
                continue

        body_core = readme_md or readme_from_html
        if not body_core and not description:
            return ChannelContent(
                source_platform="github",
                source_url=url,
                title=html_title,
                extraction_quality="failed",
                metadata={"error": "failed to fetch GitHub repository README or HTML"},
            )

        lines = [f"# {html_title}"]
        if description:
            lines.append(f"\n> {description}")
        if topics:
            lines.append(f"\nTopics: {', '.join(topics[:15])}")
        lines.append(f"\nRepository: https://github.com/{owner}/{repo}")
        if body_core:
            lines.append("\n## README\n\n" + body_core)
        full_text = "\n".join(lines).strip()

        outbound = html_links + extract_markdown_links(body_core)
        return ChannelContent(
            source_platform="github",
            source_url=url,
            title=html_title,
            author=owner,
            content_blocks=[{"type": "text", "text": full_text, "order": 0, "source_ref": url}],
            extraction_quality="high" if readme_md else "medium",
            metadata={"repo": f"{owner}/{repo}", "topics": topics, "outbound_links": outbound[:30]},
        )

    def _fetch_html_discussion(self, url: str, title_fallback: str) -> ChannelContent:
        _code, _final, html = http_get(url, timeout=20, impersonate=True)
        soup = BeautifulSoup(html, "html.parser")
        title_el = soup.select_one("bdi.js-issue-title") or soup.select_one("h1") or soup.title
        title = title_el.get_text(" ", strip=True) if title_el else title_fallback

        comments: list[str] = []
        links: list[dict[str, str]] = []
        for idx, block in enumerate(soup.select(".comment-body, .markdown-body")):
            if idx >= 15:
                break
            for a in block.find_all("a", href=True):
                href = str(a.get("href") or "").strip()
                if href.startswith(("http://", "https://")):
                    links.append({"url": href, "text": a.get_text(" ", strip=True)[:120]})
            text = block.get_text("\n", strip=True)
            if text:
                comments.append(text)

        if not comments:
            return ChannelContent(
                source_platform="github",
                source_url=url,
                title=title,
                extraction_quality="failed",
                metadata={"error": "no GitHub content body found"},
            )

        body = f"# {title}\n\nSource: {url}\n\n" + "\n\n---\n\n".join(comments)
        return ChannelContent(
            source_platform="github",
            source_url=url,
            title=title[:180],
            content_blocks=[{"type": "text", "text": body, "order": 0, "source_ref": url}],
            extraction_quality="high",
            metadata={"outbound_links": links[:30]},
        )


register_adapter(GitHubAdapter())
