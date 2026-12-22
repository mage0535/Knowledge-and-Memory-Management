<div align="center">

# Knowledge and Memory Management

**Go beyond "remembering" — a full-chain plugin for knowledge collection → note generation → semantic search → cloud sync.**

> 📦 **Positioning**: Capability extension layer for [hermes-memory-installer](https://github.com/mage0535/hermes-memory-installer).
> The base handles "remembering". KMM handles "where knowledge comes from and how to use it".

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![Version 0.3.0](https://img.shields.io/badge/Version-0.3.0-blue)](plugin.yaml)
[![yt-dlp 2026.12](https://img.shields.io/badge/yt--dlp-2026.12-green)](https://github.com/yt-dlp/yt-dlp)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](https://github.com/mage0535/Knowledge-and-Memory-Management/pulls)

[**中文文档**](README.md) | [**Collection Pipeline**](docs/collection-pipeline.md) | [**API Reference**](docs/api-reference.md)

---

## What's New in v0.3.0

- **Unified Ingestion Pipeline (`ingest_link`)**: Single entry point for web, social posts, academic papers, videos, and documents — 10 dedicated channel adapters (**X/Twitter incl. X Long Articles, GitHub, Zhihu official JSON APIs, Juejin, arXiv, Reddit cookie-less AnySearch extraction + Arctic Shift/PullPush archive fallback & optional OAuth2/cookie, Hacker News, WeChat, CSDN, Xiaohongshu**) + `trafilatura`/`readability`/`curl_cffi`/Scrapling/`r.jina.ai` with JS-shell & CAPTCHA block detection -> 5-platform video extraction (**YouTube, Bilibili, Douyin, TikTok, Kuaishou** with short-link resolution, CN-direct vs. international proxy routing via `ALL_PROXY`/`HTTPS_PROXY`, `--js-runtimes node`, cookie-less Douyin `iesdouyin.com` Safari iOS H5 watermark-free links, Kuaishou `visionVideoDetail` GraphQL fallback, `curl_cffi` streaming media download, subtitles + `faster-whisper` offline-first ASR + RapidOCR keyframes) -> depth-1 citation expansion -> local KB wikilinks & web enrichment -> closed-set taxonomy classification -> structured Obsidian Markdown output (`<Category>/<Topic>/<Topic>.md`).
- **Closed-Set Taxonomy & Remote Path Guardrails**: Configured via `KMM_TAXONOMY_FILE` (template in `configs/taxonomy.example.yaml`) and `KMM_ALLOWED_REMOTE_PREFIXES` to prevent directory proliferation or unauthorized cloud writes.
- **Upgraded Extraction Stack**: `trafilatura` Markdown mode with `include_links=True`, Scrapling anti-bot fallback, full `yt-dlp` VTT timestamps + `youtube-transcript-api` + `faster-whisper` ASR fallback, `RapidOCR` + timestamp-aligned scene keyframes, and `Docling` OCR PDF routing.
- **Shared Loopback Service & MCP v2**: `src/http_service.py` + `scripts/kmm_mcp_proxy.py` + 13 MCP tools in `src/mcp_server.py` with standard `initialize` handshake and Bearer auth.

</div>

---

## Architecture Overview

```
Collection Layer (40+ tools)  →  Analysis Layer (AI)  →  Storage Layer (3-tier memory)
   │                              │                       │
   ├─ Web engines (9)             ├─ Auto note generation  ├─ Hot (Memory tool)
   ├─ Video engines (12)          ├─ Knowledge graph       ├─ Warm (Hindsight, 10K nodes)
   ├─ Articles/Content (10)       ├─ NLI fact checking     └─ Cold (gbrain, 11K pages)
   ├─ Documents/OCR (10)          ├─ Knowledge discovery
   ├─ Knowledge analysis (7)      └─ Book auto-refinement
   └─ Knowledge management (4)
                                             ┌─ OneDrive / Google Drive
                                             ├─ Alibaba Cloud Drive / Baidu Netdisk
              Cloud Sync (rclone, 12+ drivers)──┼─ Dropbox / Mega / pCloud
                                             ├─ WebDAV / S3 / Tianyi Cloud
                                             └─ More (all rclone-supported drivers)
```

---

## Modules

| Module | Directory | Description |
|--------|-----------|-------------|
| **Knowledge Collector** | `src/knowledge_collector/` | 9 sub-modules covering web/video/articles/documents/analysis/note generation/refinement/knowledge management |
| **Notes RAG** | `src/notes_rag/` | Semantic search, vector retrieval, 3-tier context recall |
| **Cloud Sync** | `src/cloud_sync/` | rclone unified driver, 12+ cloud storage bidirectional sync |
| **Document Collection** | `src/knowledge_collector/document.py` | Public document conversion with MarkItDown plus KMM wrappers |
| **Knowledge Augmentation** | `src/knowledge_augmentation/` | Local-first + AnySearch web fallback |
| **Pipeline Docs** | `docs/collection-pipeline.md` | **40+ tools** with detailed descriptions and pipeline diagrams |
| **Tool Versions** | `docs/tool-versions.md` | Verified toolchain version table |
| **Quick Start** | `docs/quick-start.md` | Installation and first collection |

---

## 40+ Collection & Analysis Tools

### 🌐 Web Collection (9 engines)

| Tool | Type | Rating | Use Case |
|------|------|--------|----------|
| **Scrapling** | MCP | ⭐⭐⭐⭐⭐ | Anti-detection scraping, Cloudflare bypass, stealthy/dynamic/http modes |
| **Chrome DevTools** | MCP | ⭐⭐⭐⭐⭐ | Full browser automation, JS execution, network analysis |
| **GStack Browser** | Built-in | ⭐⭐⭐⭐⭐ | Hermes native browser + visual analysis |
| **knowledge_fetch_router** | Script | ⭐⭐⭐⭐ | Smart routing (trafilatura→readability→Crawl4AI) |
| **knowledge_site_crawler** | Script | ⭐⭐⭐⭐ | Crawlee same-domain batch crawler |
| **obscura_fetch_bridge** | Bridge | ⭐⭐⭐ | Dynamic page Markdown extraction |
| **opensquilla_bridge** | Bridge | ⭐⭐⭐ | Lightweight sidecar collection |
| **web_extract** | Built-in | ⭐⭐ | Pure HTTP content extraction |
| **ripgrep_kb_scan** | Script | ⭐⭐ | Knowledge base dedup pre-screening |

### 🎬 Video Collection (5 platforms + 12 tools)

Supports **YouTube** (`youtu.be`, `/shorts`), **Bilibili** (`b23.tv`), **Douyin** (`v.douyin.com`, `iesdouyin.com` — including cookie-less H5 mobile share + Safari iOS TLS impersonation + `_ROUTER_DATA` watermark-free `playwm -> play` direct media ASR), **TikTok** (`vm/vt.tiktok.com`), and **Kuaishou** (`v.kuaishou.com` — with `visionVideoDetail` GraphQL fallback and `KMM_KUAISHOU_COOKIES_FILE`) with automatic CN-direct vs. international proxy routing (`KMM_VIDEO_PROXY` / `KMM_CN_VIDEO_PROXY`, forwarding `ALL_PROXY`/`HTTPS_PROXY`), `curl_cffi` streaming media download, `--js-runtimes node`, optional platform cookie env vars (`KMM_*_COOKIES_FILE`), SSR fallback, subtitles, `faster-whisper` ASR (with `ffmpeg` 16kHz PCM decode & `local_files_only` fast path), and optional RapidOCR keyframes.

| Tool | Type | Rating | Use Case |
|------|------|--------|----------|
| **douyin_video_intake** | Script | ⭐⭐⭐⭐⭐ | Douyin metadata + subtitles + ASR |
| **douyin_batch_transcriber** | Script | ⭐⭐⭐⭐⭐ | Douyin batch multi-video concurrent transcription |
| **social_video_intake** | Script | ⭐⭐⭐⭐⭐ | Universal social video unified entry |
| **universal-video-analyzer** | Skill | ⭐⭐⭐⭐⭐ | Multi-language OCR/face/quality/BGM/emotion |
| **media_transcriber_wrapper** | Script | ⭐⭐⭐⭐ | Universal media transcription wrapper |
| **yt-dlp** | CLI | ⭐⭐⭐⭐ | 1000+ sites video download |
| **Whisper ASR** | Engine | ⭐⭐⭐⭐ | 99+ language speech-to-text |
| **EasyOCR** | Engine | ⭐⭐⭐ | Video keyframe text extraction |
| **PaddleOCR** | Engine | ⭐⭐⭐⭐ | 70k⭐ high-accuracy OCR |
| **FFmpeg** | CLI | ⭐⭐⭐ | Video split/convert/audio extraction |
| **Tesseract OCR** | CLI | ⭐⭐⭐ | Open-source OCR (Chinese support) |
| **YouTube Analytics** | Skill | ⭐⭐⭐⭐ | Channel/video data analysis |

### 📄 Documents/OCR (10 tools) — MarkItDown + SenseNova-compatible flow

| Tool | Rating | Description |
|------|--------|-------------|
| **MarkItDown** | ⭐⭐⭐⭐⭐ | Unified conversion for PDF / Office / HTML / CSV / JSON / XML / images / mail |
| **SenseNova PDF Analysis** | ⭐⭐⭐⭐⭐ | Text+scan PDFs, tables/charts/multi-page extraction |
| **SenseNova PPT Analysis** | ⭐⭐⭐⭐⭐ | Full slide text/tables/charts/embedded images |
| **SenseNova Word Analysis** | ⭐⭐⭐⭐⭐ | Body/tables/highlights/formatting/multi-document comparison |
| **umi_ocr_bridge** | ⭐⭐⭐⭐ | Chinese OCR enhancement bridge |
| **doc_parse_router** | ⭐⭐⭐⭐ | Multi-format routing (PDF/HTML/MD/Office) |
| **Magic-PDF** | ⭐⭐⭐⭐ | PDF → Markdown conversion |
| **MinerU** | ⭐⭐⭐⭐ | Document content intelligent extraction |
| **PaddleOCR** | ⭐⭐⭐⭐ | Baidu open-source high-accuracy OCR (70k⭐) |
| **book_cache_manager** | ⭐⭐⭐⭐ | 710+ book index + on-demand cache + auto-refinement |

### 📝 Article & Social Channels (10 adapters)

X / Twitter (incl. X Long Articles) / GitHub (repo README, Blob, Issue/PR, Gist) / Zhihu (Zhuanlan articles, single answers & top question answers via official JSON APIs + `js-initialData` fallback, optional `KMM_ZHIHU_COOKIE_FILE`) / Juejin / arXiv (Atom + HTML5 sections) / WeChat Official Accounts / Reddit (cookie-less live extraction via `AnySearchClient.extract_detail()` with UI/ad cleanup, removed-post fallthrough to direct Arctic Shift `/api/comments/tree` & PullPush 8s fallback, plus optional OAuth2 / `KMM_REDDIT_COOKIE_FILE` + `old.reddit.com` HTML / `KMM_REDDIT_PROXY`) / Hacker News / CSDN / Xiaohongshu (images + OCR)

### 🔬 Knowledge Analysis (7 tools)

web_search / web_extract / NLI fact checking / comment summarization / news enrichment / keyword extraction / cross-validation

### 🧠 Knowledge Management (4 tools) — NEW

| Tool | Rating | Description |
|------|--------|-------------|
| **knowledge_discovery** | ⭐⭐⭐⭐⭐ | Weekly auto-scan OneDrive→local→gbrain ingestion |
| **lightweight_recall** | ⭐⭐⭐⭐⭐ | 3-tier cross-layer recall (FTS5 + Hindsight + gbrain) |
| **onedrive_bidirectional_sync** | ⭐⭐⭐⭐⭐ | OneDrive bidirectional incremental sync (every 4h) |
| **nightly_maintenance** | ⭐⭐⭐⭐⭐ | Night maintenance orchestrator (discovery + orphan links + compact) |

---

## Quick Install

```bash
# Optional: point to an existing sidecar-compatible agent home
export AGENT_HOME="${AGENT_HOME:-$HOME/.hermes}"

# Clone the repo
git clone https://github.com/mage0535/Knowledge-and-Memory-Management.git
cd Knowledge-and-Memory-Management

# Run installer
bash install.sh
```

The installer automatically:
1. Detects the agent environment (`AGENT_HOME` / `HERMES_HOME`, gbrain, Hindsight)
2. Installs/upgrades Python dependencies (yt-dlp, scrapling, paddleocr, etc.)
3. Detects system tools (ffmpeg, tesseract, rclone)
4. Configures cloud drive bidirectional sync rules
5. Registers scheduled knowledge collection cron jobs
6. Configures knowledge discovery auto pipeline

---

## Usage

### Document Analysis

```bash
# MarkItDown document collection (recommended)
python3 -m knowledge_collector.document report.pdf
python3 -m knowledge_collector.document --batch ./docs/ --progress

# SenseNova PDF — if the host provides the dispatcher scripts
python3 sensenova_dispatcher.py pdf report.pdf

# SenseNova PPT — full slide extraction
python3 sensenova_dispatcher.py ppt presentation.pptx

# SenseNova Word — body + tables + formatting
python3 sensenova_dispatcher.py word document.docx
```

### Book Auto-Refinement

```bash
# Full pipeline (recommended)
python3 book_to_skill.py all book.pdf --name machine-learning

# Auto-triggered via cache manager
python3 book_cache_manager.py cache book.pdf
# → automatically triggers refinement pipeline
```

### Knowledge Retrieval

```bash
# 3-tier recall (FTS5 + Hindsight + gbrain)
python3 lightweight_recall.py --query "Agent memory system design" --limit 10

# gbrain semantic search
gbrain search "knowledge graph" --limit 5
```

### Knowledge Discovery (automated)

Runs automatically every Sunday. Manual trigger:

```bash
python3 knowledge_discovery.py
```

### HTTP + MCP Shared Service (v0.3.0)

```bash
# Start unified backend service with Bearer Token authentication
export KMM_TAXONOMY_FILE=/path/to/taxonomy.yaml
export KMM_ALLOWED_REMOTE_PREFIXES="onedrive:MyVault/Notes"
export KMM_SERVICE_TOKEN_FILE=/path/to/bearer.key
python3 src/http_service.py

# Connect from sandboxed agent side via zero-dependency MCP stdio proxy
KMM_SERVICE_URL=http://127.0.0.1:18860 KMM_SERVICE_TOKEN_FILE=/path/to/bearer.key \
  python3 scripts/kmm_mcp_proxy.py
```

### Environment Variables Reference

| Variable | Description |
|----------|-------------|
| `KMM_TAXONOMY_FILE` / `KMM_CATEGORIES` | Closed-set category allowlist configuration |
| `KMM_ALLOWED_REMOTE_PREFIXES` / `KMM_SYNC_REMOTE` | Cloud sync remote prefix allowlist and default destination |
| `KMM_VIDEO_PROXY` / `KMM_CN_VIDEO_PROXY` | Proxy routing split for international (YouTube/TikTok) vs. CN domestic (Bilibili/Douyin/Kuaishou, default direct) video platforms |
| `KMM_REDDIT_PROXY` | Dedicated Reddit proxy (selected paths reuse `KMM_VIDEO_PROXY` when unset) |
| `ANYSEARCH_API_KEY` | Enables AnySearch vertical search and cookie-less live Web/Reddit extraction |
| `KMM_ZHIHU_COOKIE_FILE` / `KMM_KUAISHOU_COOKIES_FILE` / `KMM_DOUYIN_COOKIES_FILE` / `KMM_TIKTOK_COOKIES_FILE` / `KMM_BILIBILI_COOKIES_FILE` / `KMM_YOUTUBE_COOKIES_FILE` / `KMM_REDDIT_COOKIE_FILE` | Optional external per-platform cookie file paths (stored outside repository) |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` | Optional Reddit OAuth2 credentials (leave unset for cookie-less mode) |
| `KMM_DISABLE_JINA_READER` | Set to `1` to disable remote `r.jina.ai` fallback |

---

## Cloud Sync

Supports 12+ cloud storage drivers via rclone:

| Cloud | Auth | Sync Mode |
|-------|------|-----------|
| OneDrive | OAuth | Bidirectional incremental (every 4h) |
| Google Drive | OAuth | One-way + on-demand |
| Alibaba Cloud Drive | Token | One-way backup |
| Baidu Netdisk | OAuth | One-way backup |
| Dropbox / Mega / pCloud / Tianyi Cloud / 123 Cloud / S3 / WebDAV | Per rclone standard | Configurable |

---

## Knowledge Augmentation

**When local notes aren't enough, auto-fallback to AnySearch vertical search.**

```
User search → search_notes("BYD 2026Q1 earnings")
    │
    ├─ Local hit (score ≥ 0.6) → return note results
    │
    └─ Local insufficient (score < 0.6) → AnySearch vertical search
         ├─ domain=finance (financial data)
         ├─ domain=academic (papers)
         └─ Results auto-tagged source: web, importable to notes
```

---

## API Reference

### knowledge_collector

| Function | Description |
|----------|-------------|
| `ingest_link(url_or_path, ...)` | End-to-end ingestion, citation expansion, enrichment, taxonomy classification, and optional cloud sync |
| `collect_web(url)` | Collect web content → knowledge base |
| `collect_video(url)` | Collect video content (OCR+ASR) |
| `collect_article(source, keyword)` | Collect article content |
| `generate_note(material, template)` | Generate structured note |

### notes_rag

| Function | Description |
|----------|-------------|
| `create_note(title, content, domain)` | Create note |
| `search_notes(query, domains)` | Cross-domain search (3-tier recall) |
| `sync_notes_to_cloud()` | Sync notes to cloud |

### cloud_sync

| Function | Description |
|----------|-------------|
| `list_cloud_drives()` | List configured cloud drives |
| `sync_to_cloud(local, remote)` | Local → cloud |
| `sync_from_cloud(remote, local)` | Cloud → local |

### knowledge_augmentation

| Function | Description |
|----------|-------------|
| `AugmentedSearch.search(query, domain)` | Local-first search with AnySearch fallback |
| `AugmentedSearch.list_domains()` | Query all AnySearch vertical domains |
| `AnySearchClient.extract_detail(url)` | Extract structured Web/Reddit content (`{url, title, content}`) |
| `AnySearchClient.extract(url)` | Extract cleaned Markdown body |

---

## Changelog

### v0.3.x (2026-12-22 — Multi-Channel, 5-Platform Video & Cookie-Less Reddit)

- **10 Web & Social Channel Adapters**: Added `x.py` (FxTwitter/VxTwitter + Draft.js X Long Articles & outbound link resolution), `github.py` (Raw/HTML rate-limit-free priority), `zhihu.py`, `juejin.py`, and `arxiv.py`, and unified `reddit.py`, `hackernews.py`, `wechat.py`, `csdn.py`, and `xiaohongshu.py` onto a shared HTTP transport supporting `socks5h`, `NO_PROXY`, and `curl_cffi` TLS impersonation.
- **Zhihu Official JSON APIs & Douyin/Kuaishou Deep Support**: `zhihu.py` adds JSON APIs for Zhuanlan articles, single answers, and top question answers with optional `KMM_ZHIHU_COOKIE_FILE`; `video.py` adds cookie-less Douyin `iesdouyin.com` Safari iOS H5 `_ROUTER_DATA` watermark-free audio ASR, Kuaishou `visionVideoDetail` GraphQL fallback, `curl_cffi` streaming media downloads, and subprocess `ALL_PROXY`/`all_proxy` proxy propagation.
- **Multi-Tier Cookie-Less Reddit Pipeline**: Added `AnySearchClient.extract_detail()` (and fixed `extract()` returning clean Markdown); `reddit.py` extracts live subreddits and post comment threads cookie-lessly via AnySearch (with UI/ad cleanup and title normalization), falls through removed/deleted posts to direct Arctic Shift (`proxy=""` + `/api/comments/tree`) and PullPush (8s timeout), and retains optional OAuth2 + `KMM_REDDIT_COOKIE_FILE` (`old.reddit.com` HTML) support.
- **Anti-Shell Detection & Jina Reader Fallback**: `web.py` adds `_is_blocked_or_js_shell` and optional `r.jina.ai` Markdown fallback (disable via `KMM_DISABLE_JINA_READER=1`).

### v0.3.0 (2026-12-22)

- **Full-Modality Extraction Fixes & Upgrades**: Removed dead code and 4000-char truncation in `video.py`, added `youtube-transcript-api` + `faster-whisper` ASR (`ffmpeg` 16kHz PCM decode & `local_files_only` fast path) and proxy routing; fixed `scene_detector.py` temp-dir lifecycle and timestamp alignment, prioritizing RapidOCR.
- **Citation Expansion & Knowledge Enrichment**: Added `citation_expander.py` (parallel depth-1 high-value outbound link expansion) and `knowledge_enricher.py` (local `[[wikilinks]]` + Tavily/AnySearch enrichment); switched `web.py` to `include_links=True` Markdown mode with Scrapling fallback.
- **Closed-Set Taxonomy & Cloud Sync Guardrails**: Added `taxonomy.py` + `configs/taxonomy.example.yaml` enforcing `<Category>/<Topic>/<Topic>.md` and `KMM_ALLOWED_REMOTE_PREFIXES` allowlisting; updated `parse_router.py` with Docling integration and failure-free caching.
- **Unified Pipeline & Multi-Agent Service**: Added `pipeline.ingest_link`, `src/http_service.py`, and `scripts/kmm_mcp_proxy.py`, expanding `mcp_server.py` to 13 tools with full `initialize` handshake support.

### v0.1.0 (2026-06-29)

- Unified public baseline across local, GitHub, and server checkout
- Public MarkItDown-based document collection added to the repository runtime
- **Knowledge management module**: Auto-discovery + 3-tier recall + bidirectional cloud sync
- **Video collection expanded**: douyin_batch_transcriber + media_transcriber_wrapper
- **10 cron compact system**: 34→10, night maintenance orchestrates all maintenance
- **Knowledge refinement auto-trigger**: `book_cache_manager` download auto-triggers refinement

### v0.0.1 (2026-06-04)

- Initial release: knowledge collection, notes RAG, cloud sync full chain
- 30+ collection & analysis tools panorama
- rclone 12+ cloud drive unified interface

---

## License

MIT License © 2026

---

## Related Projects

- **[hermes-memory-installer](https://github.com/mage0535/hermes-memory-installer)** — Memory base layer. gbrain + Hindsight + 3-tier recall. Agent-agnostic memory sidecar that handles the "remembering" part. KMM extends it.
- [hermes-agent](https://github.com/nousresearch/hermes-agent) — Hermes Agent framework
- [gbrain](https://github.com/nousresearch/gbrain) — Knowledge graph engine
- [book-to-skill](https://github.com/virgiliojr94/book-to-skill) — Knowledge structuring concept (inspiration)
