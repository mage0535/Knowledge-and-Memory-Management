"""GitHub repository, blob, issue/PR, and gist channel adapter."""

from __future__ import annotations

import os
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from . import ChannelAdapter, ChannelContent, fail_content, register_adapter
from ._http import extract_markdown_links, http_get, http_get_json

GITHUB_HOSTS = {"github.com", "www.github.com", "gist.github.com", "raw.githubusercontent.com"}


class GitHubAdapter(ChannelAdapter):
    platform = "github"

    def can_handle(self, url_or_id: str) -> bool:
        return urlparse((url_or_id or "").strip()).netloc.lower() in GITHUB_HOSTS

    def fetch(self, url_or_id: str) -> ChannelContent:
        parsed = urlparse(url_or_id.strip())
        host, parts = parsed.netloc.lower(), [p for p in parsed.path.strip("/").split("/") if p]
        try:
            if host == "raw.githubusercontent.com":
                return self._fetch_raw(url_or_id)
            if host == "gist.github.com":
                return self._fetch_html_discussion(url_or_id, "GitHub Gist")
            if len(parts) >= 4 and parts[2] == "blob":
                return self._fetch_raw(f"https://raw.githubusercontent.com/{parts[0]}/{parts[1]}/{parts[3]}/{'/'.join(parts[4:])}", source_url=url_or_id)
            if len(parts) >= 4 and parts[2] in {"issues", "pull", "discussions"}:
                return self._fetch_html_discussion(url_or_id, f"{parts[0]}/{parts[1]} #{parts[3]}")
            if len(parts) >= 2:
                return self._fetch_repo(parts[0], parts[1], url_or_id, parts)
        except Exception as exc:
            return fail_content("github", url_or_id, str(exc), title="GitHub Resource")
        return fail_content("github", url_or_id, "unsupported GitHub path", title="GitHub")

    def _fetch_raw(self, raw_url: str, source_url: str | None = None) -> ChannelContent:
        text = http_get(raw_url, timeout=20)[2]
        title = (m.group(1).strip() if (m := re.search(r"^#\s+(.+)$", text, flags=re.MULTILINE)) else (raw_url.rsplit("/", 1)[-1] or raw_url))
        src = source_url or raw_url
        return ChannelContent(source_platform="github", source_url=src, title=title[:180], content_blocks=[{"type": "text", "text": text, "order": 0, "source_ref": src}], extraction_quality="high" if text.strip() else "low", metadata={"outbound_links": extract_markdown_links(text)})

    def _fetch_repo(self, owner: str, repo: str, url: str, parts: list[str]) -> ChannelContent:
        ref = parts[3] if len(parts) >= 4 and parts[2] == "tree" else ""
        description, topics, html_links, title = "", [], [], f"{owner}/{repo}"
        if (pat := (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()):
            try:
                api = http_get_json(f"https://api.github.com/repos/{owner}/{repo}", headers={"Authorization": f"Bearer {pat}"}, timeout=15)
                description, topics, ref = str(api.get("description") or "").strip(), list(api.get("topics") or []), ref or str(api.get("default_branch") or "")
                if api.get("homepage"):
                    html_links.append({"url": str(api["homepage"]), "text": "Homepage"})
            except Exception:
                pass
        readme_html = ""
        try:
            soup = BeautifulSoup(http_get(url, timeout=20, impersonate=True)[2], "html.parser")
            if not description and (md := soup.find("meta", attrs={"name": "description"})) and md.get("content"):
                description = str(md["content"]).strip()
            topics.extend(t for el in soup.select("a.topic-tag") if (t := el.get_text(" ", strip=True)) and t not in topics)
            html_links.extend({"url": str(a["href"]), "text": a.get_text(" ", strip=True)[:100]} for a in soup.select("div.BorderGrid a[href^='http']") if a.get("href"))
            if (art := soup.select_one("article.markdown-body")):
                readme_html = art.get_text("\n", strip=True)
        except Exception:
            pass
        readme_md, resolved_ref = "", ref
        for suffix in ([f"{ref}/README.md", f"{ref}/readme.md"] if ref else ["HEAD/README.md", "main/README.md", "master/README.md", "main/readme.md", "master/readme.md", "HEAD/README.zh-CN.md"]):
            try:
                if (cand := http_get(f"https://raw.githubusercontent.com/{owner}/{repo}/{suffix}", timeout=15)[2].strip()):
                    readme_md = cand
                    resolved_ref = resolved_ref or suffix.split("/", 1)[0]
                    break
            except Exception:
                continue
        body_core = readme_md or readme_html
        if not body_core and not description:
            return fail_content("github", url, "failed to fetch GitHub repository README or HTML", title=title)
        if body_core:
            raw_base = f"https://raw.githubusercontent.com/{owner}/{repo}/{resolved_ref or 'HEAD'}/"

            def _abs_gh_img(m: re.Match[str]) -> str:
                alt, rel = m.group(1), m.group(2).strip()
                if not rel or rel.startswith(("http://", "https://", "data:", "#")):
                    return m.group(0)
                clean_rel = re.sub(r"^(?:\./)+", "", rel).lstrip("/")
                return f"![{alt}]({raw_base}{clean_rel})"

            body_core = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", _abs_gh_img, body_core)
        images = list(dict.fromkeys(u for u in re.findall(r"!\[[^\]]*\]\((https?://[^)\s]+)\)", body_core or "") if not u.lower().endswith(".svg")))[:20]
        lines = [f"# {title}", *([f"\n> {description}"] if description else []), *([f"\nTopics: {', '.join(topics[:15])}"] if topics else []), f"\nRepository: https://github.com/{owner}/{repo}", *(["\n## README\n\n" + body_core] if body_core else [])]
        return ChannelContent(source_platform="github", source_url=url, title=title, author=owner, content_blocks=[{"type": "text", "text": "\n".join(lines).strip(), "order": 0, "source_ref": url}], image_assets=images, extraction_quality="high" if readme_md else "medium", metadata={"repo": title, "topics": topics, "outbound_links": (html_links + extract_markdown_links(body_core))[:30]})

    def _fetch_html_discussion(self, url: str, title_fallback: str) -> ChannelContent:
        soup = BeautifulSoup(http_get(url, timeout=20, impersonate=True)[2], "html.parser")
        t_el = soup.select_one("bdi.js-issue-title") or soup.select_one("h1") or soup.title
        title = t_el.get_text(" ", strip=True) if t_el else title_fallback
        comments, links = [], []
        for b in soup.select(".comment-body, .markdown-body")[:15]:
            links.extend({"url": str(a["href"]), "text": a.get_text(" ", strip=True)[:120]} for a in b.find_all("a", href=True) if str(a.get("href") or "").startswith(("http://", "https://")))
            if (txt := b.get_text("\n", strip=True)):
                comments.append(txt)
        if not comments:
            return fail_content("github", url, "no GitHub content body found", title=title)
        return ChannelContent(source_platform="github", source_url=url, title=title[:180], content_blocks=[{"type": "text", "text": f"# {title}\n\nSource: {url}\n\n" + "\n\n---\n\n".join(comments), "order": 0, "source_ref": url}], extraction_quality="high", metadata={"outbound_links": links[:30]})


register_adapter(GitHubAdapter())
