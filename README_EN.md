<div align="center">

# Knowledge and Memory Management

**Go beyond "remembering" — a full-chain plugin for knowledge collection → note generation → semantic search → cloud sync.**

> 📦 **Positioning**: Capability extension layer for [hermes-memory-installer](https://github.com/mage0535/hermes-memory-installer).
> The base handles "remembering". KMM handles "where knowledge comes from and how to use it".

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![Version 0.5.2](https://img.shields.io/badge/Version-0.5.2-blue)](plugin.yaml)
[![yt-dlp 2026.12](https://img.shields.io/badge/yt--dlp-2026.12-green)](https://github.com/yt-dlp/yt-dlp)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](https://github.com/mage0535/Knowledge-and-Memory-Management/pulls)

[**中文文档**](README.md) | [**Collection Pipeline**](docs/collection-pipeline.md) | [**API Reference**](docs/api-reference.md)

</div>

---

## What's New in v0.5.2 / v0.5.1 / v0.5.0

- **Resilient `kmm_read_note` & X Proxy Failover (`channels/x.py` + `web.py` + `mcp_server.py` + `pipeline.py`)**:
  - `XAdapter` uses `_fetch_x_json` (`12s` initial try -> `10s` fresh-socket retry -> `10s` direct `proxy=""` fallback when env proxy is set, catching only retryable network/timeout exceptions), paired with `KMM_WEB_BUDGET_SECONDS=60` default and full `attempts` error diagnostics.
  - Fixed `read_note(category=..., topic=...)` missing `resolve_obsidian_note_path` import and added `"exists": True`; `kmm_read_note` maps `FileNotFoundError` to non-error `{"ok": False, "exists": False, "error": ...}` (`isError=False`) so existence checks do not trip agent MCP circuit breakers while path containment/validation errors still fail closed.

- **Dual-File Obsidian Notes & Local Asset Archiving (`note_generator.py` + `media_assets.py` + `pipeline.py`)**:
  - Splits every Obsidian note cleanly into a distilled study note (`<notes_root>/<Category>/<Topic>/<Topic>.md` with executive summary table, Mermaid architecture diagram, structured deep breakdown, explicit `【原文依据】` vs. `【延伸扩展】` provenance tags, `[[wikilinks]]`, and embedded diagrams) and a complete illustrated original archive (`source.md` + `assets/img_XX.ext`) linked via `[[source|...]]`.
  - Downloads validated article images (SSRF-guarded, `<120px` icons skipped, SHA-256 deduplicated, `0644` permissions, orphan cleanup on re-ingest) across **X Long Articles (Draft.js `MEDIA` + `media_entities`), WeChat, Zhihu, Juejin, CSDN, GitHub READMEs, Xiaohongshu, generic HTML, and optional video keyframes**; excludes `source.md` from `notes_rag` FTS5 indexing and discovery so archives never pollute RAG recall.
- **Smart Batched VLM Diagram Extraction & Adaptive Multi-Model Routing (`media_assets.py` + `llm_analyzer.py`)**:
  - Filters dark/low-contrast video frames via thumbnail luma/contrast statistics and scores nearby diagram keywords to pick up to 6 key figures for a single batched multimodal VLM call (primary -> fallback VLM -> RapidOCR fallback).
  - Removes single-model lock-in: selects dynamically across configured providers/models (OpenAI Responses, DeepSeek, SenseNova, etc.) using `model_profile` (`"auto"|"deep"|"fast"`), optional `model` override, and live `KMM_MODEL_SELECTION_FILE` updates with 60s circuit-breaking and `model_fallback_from` visibility.
  - Decodes `text/event-stream` SSE payloads strictly as UTF-8 bytes, overlaps media download + VLM with fast pre-analysis/citations/enrichment, exposes `timings` telemetry, and adds `kmm_read_note` (`14` MCP tools total) plus `kmm_ingest_link` options (`download_images`, `vlm_diagrams`, `deep_note`, `save_source_archive`, `model_profile`, `model`).

## What's New in v0.4.0

- **Incremental FTS5 Engine & Parallel Pipeline (`notes_rag/index.py` + `pipeline.py`)**:
  - Added an incremental SQLite WAL + FTS5 local note index stored outside `notes_root` (`.kmm_fts.sqlite3` in the parent directory so rclone/OneDrive never syncs SQLite files), with write-time invalidation and `contextlib.closing` FD cleanup.
  - Verified 200-note benchmark: FTS5 warm search averages `1.219 ms` (vs. `2.381 ms` naive scan), and bounded URL extraction TTL cache (`KMM_EXTRACT_CACHE_TTL`) reduces repeat ingestion from `54.84 ms` to `1.39 ms` (`39.3x` speedup).
  - Pooled `requests.Session` HTTP reuse, `mtime`-cached taxonomy/cookie loaders, cached `rclone` checks, concurrent `ThreadPoolExecutor` synthesis (citations + LLM/rule analysis + local/web enrichment), and 30s sidecar circuit-breakers for Hindsight/gbrain.
- **Security & Concurrency Hardening**: Unified SSRF protection (`validate_public_url` + 7-hop manual redirect validation), HTTP local-path allowlisting (`KMM_ALLOWED_LOCAL_ROOTS`), fail-closed Bearer auth in `src/http_service.py`, `domains` traversal checks, atomic `os.replace` writes with Obsidian topic collision disambiguation, Windows reserved filename guards + Unicode NFC, locked `_WHISPER_CACHE` / `_OAUTH_CACHE`, HTTP streaming byte caps, DuckDuckGo redirect unwrapping, and logged `llm_fallback_reason`.
- **~49% LOC Consolidation & Unified CLI (`scripts/kmm_cli.py`)**: Reduced `src/` + `scripts/` from `13,008` LOC (67 `.py` files) to `6,678` LOC (52 `.py` files, `-48.7%`) while keeping 100% of channels, 5-platform video support, and 13 MCP tools intact; consolidated 10 standalone operational scripts into `scripts/kmm_cli.py` (`141 passed` + `kmm_e2e_smoke.py` `ok: true`).
- **Unified Multimodal Ingestion (`ingest_link`)**: Single entry point for web, 10 social/article adapters (**X/Twitter incl. X Long Articles, GitHub, Zhihu JSON APIs, Juejin, arXiv, cookie-less Reddit via AnySearch + Arctic Shift/PullPush, Hacker News, WeChat, CSDN, Xiaohongshu**), 5 video platforms (**YouTube, Bilibili, Douyin cookie-less `iesdouyin.com` H5, TikTok, Kuaishou** with proxy split, `faster-whisper` ASR & RapidOCR), depth-1 citations, local `[[wikilinks]]`, and closed-set `<notes_root>/<Category>/<Topic>/<Topic>.md` archiving.

---

## Architecture Overview

```
Inputs (Web · 10 Social/Article Channels · 5 Video Platforms · PDF/Office/Images)
   │
   ▼
[1] Collection Layer (channels/* + web.py + video.py + document.py)
   ├─ Social/Article Adapters: X/Twitter (incl. Draft.js Articles), GitHub, Zhihu, Juejin, arXiv, WeChat, Reddit, HN, CSDN, Xiaohongshu
   ├─ Video Platforms: YouTube / Bilibili / Douyin (cookie-less H5) / TikTok / Kuaishou (proxy split + subtitles + faster-whisper ASR + keyframes)
   └─ Web & Documents: trafilatura / readability / Scrapling / curl_cffi / r.jina.ai / MarkItDown / Docling / OCR
   │
   ▼
[2] Parallel Synthesis, Media & Adaptive VLM (pipeline.py + media_assets.py + llm_analyzer.py)
   ├─ Parallel Pre-Work: depth-1 citation expansion + local/AnySearch enrichment + fast_mode pre-analysis
   ├─ Assets & Batched VLM: SSRF-checked downloads to assets/ (0644/dedup/orphan cleanup) -> contrast/keyword rank ≤6 figures -> VLM/OCR
   └─ Adaptive Compilation: auto / deep / fast model routing (OpenAI Responses / DeepSeek / SenseNova), 60s breakers + tagged claims
   │
   ▼
[3] Dual-File Obsidian Storage, FTS5 Index & Cloud Sync (note_generator.py + notes_rag/ + cloud_sync/)
   ├─ <notes_root>/<Category>/<Topic>/<Topic>.md   <- Distilled note (Mermaid diagrams, VLM tables, [[wikilinks]])
   ├─ <notes_root>/<Category>/<Topic>/source.md     <- Full illustrated original archive (excluded from RAG & discovery)
   ├─ <notes_root>/<Category>/<Topic>/assets/img_*  <- Localized images & video keyframes (relative Markdown paths)
   ├─ <notes_root>/../.kmm_fts.sqlite3              <- External SQLite WAL + CJK 2-gram FTS5 (outside cloud-synced folder)
   └─ rclone Cloud Sync (12+ drivers, concurrent transfers) + optional Hindsight / gbrain 3-tier recall
   │
   ▼
[4] Interfaces: 14 MCP Tools (src/mcp_server.py + scripts/kmm_mcp_proxy.py) · Bearer HTTP (src/http_service.py) · Unified CLI (scripts/kmm_cli.py)
```

---

## Modules

| Module | Path | Description |
|--------|------|-------------|
| **Knowledge Collector** | `src/knowledge_collector/` | `pipeline.py`, `media_assets.py`, `llm_analyzer.py`, `note_generator.py`, `citation_expander.py`, `knowledge_enricher.py`, `taxonomy.py`, `web.py`, `video.py`, `document.py`, `scene_detector.py`, and `channels/` |
| **Notes RAG & FTS5** | `src/notes_rag/` | External WAL + CJK 2-gram FTS5 index (`index.py`), 3-tier recall, `source.md` exclusion |
| **MCP & HTTP Service** | `src/mcp_server.py` / `src/http_service.py` / `scripts/kmm_mcp_proxy.py` | 14 MCP tools (incl. `kmm_read_note`), fail-closed Bearer auth & zero-dep stdio proxy |
| **Cloud Sync** | `src/cloud_sync/` | Unified `rclone` driver (12+ cloud providers, concurrent sync & remote readback `verify_remote_file`) |
| **Knowledge Augmentation** | `src/knowledge_augmentation/` | Local-first search + AnySearch vertical search & web extraction fallback |
| **Unified CLI & Ops** | `src/kmm_cli.py` / `scripts/` | Consolidated 10-subcommand `kmm_cli.py`, `knowledge_discovery.py`, `book_to_skill.py`, `nightly_maintenance.py` |
| **Documentation** | `docs/` | [API Reference](docs/api-reference.md), [Collection Pipeline](docs/collection-pipeline.md), [Cloud Sync](docs/cloud-sync.md), [Quick Start](docs/quick-start.md), [Tool Versions](docs/tool-versions.md) |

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
| **book_cache_manager** | ⭐⭐⭐⭐ | On-demand book cache, keyword index & auto-refinement |

### 📝 Article & Social Channels (10 adapters)

X / Twitter (incl. X Long Articles) / GitHub (repo README, Blob, Issue/PR, Gist) / Zhihu (Zhuanlan articles, single answers & top question answers via official JSON APIs + `js-initialData` fallback, optional `KMM_ZHIHU_COOKIE_FILE`) / Juejin / arXiv (Atom + HTML5 sections) / WeChat Official Accounts / Reddit (cookie-less live extraction via `AnySearchClient.extract_detail()` with UI/ad cleanup, removed-post fallthrough to direct Arctic Shift `/api/comments/tree` & PullPush 8s fallback, plus optional OAuth2 / `KMM_REDDIT_COOKIE_FILE` + `old.reddit.com` HTML / `KMM_REDDIT_PROXY`) / Hacker News / CSDN / Xiaohongshu (images + OCR)

### 🔬 Knowledge Analysis (7 tools)

web_search / web_extract / NLI fact checking / comment summarization / news enrichment / keyword extraction / cross-validation

### 🧠 Knowledge Management (4 tools) — NEW

| Tool | Rating | Description |
|------|--------|-------------|
| **kmm_cli (unified CLI)** | ⭐⭐⭐⭐⭐ | Consolidated subcommands (`recall`, `parse`, `analyze`, `fetch`, `book-index`, `gbrain-orphans`, `gbrain-compact`, `distill`, `shadow-compare`, `gray-validate`) |
| **knowledge_discovery** | ⭐⭐⭐⭐⭐ | Auto-scan recent local notes → gbrain ingestion |
| **onedrive_bidirectional_sync** | ⭐⭐⭐⭐⭐ | OneDrive bidirectional incremental sync (every 4h) |
| **nightly_maintenance** | ⭐⭐⭐⭐⭐ | Night maintenance orchestrator (`knowledge_discovery`, `onedrive_bidirectional_sync`, and `kmm_cli recall`) |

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

### End-to-End Dual-File Ingestion (`ingest_link` + `read_note`)

```text
<notes_root>/../.kmm_fts.sqlite3                 # External SQLite WAL + CJK 2-gram FTS5 (outside cloud sync)
<notes_root>/<Category>/<Topic>/
├── <Topic>.md                                   # Distilled study note (summary, Mermaid, VLM tables, wikilinks)
├── source.md                                    # Full illustrated original archive (excluded from RAG/discovery)
├── <Topic>.knowledge.json                       # Structured claims, keywords & citations
└── assets/
    ├── img_01.jpg ...                           # Localized article images / video keyframes (0644 perms)
```

```python
from knowledge_collector import ingest_link, read_note

# 1) Collect Web / X Long Article / WeChat / Zhihu / GitHub / Video end-to-end
res = ingest_link(
    "https://example.com/article",
    model_profile="auto",          # auto / deep / fast
    deep_note=True,
    save_source_archive=True,
    sync_remote="onedrive:Obsidian/Study Notes",
)
print(res["category"], res["note_path"], res["timings"])

# 2) Read back locally and verify cloud upload
verified = read_note(res["note_path"], verify_remote=True)
print(verified["exists"], verified["remote_verification"]["verified"])
```

### Document Analysis

```bash
# MarkItDown document collection (recommended)
python3 -m knowledge_collector.document report.pdf
python3 -m knowledge_collector.document --batch ./docs/ --progress

# SenseNova PDF / PPT / Word dispatch
python3 scripts/sensenova_dispatcher.py pdf report.pdf
python3 scripts/sensenova_dispatcher.py ppt presentation.pptx
python3 scripts/sensenova_dispatcher.py word document.docx
```

### Book Auto-Refinement

```bash
# Full pipeline (recommended)
python3 scripts/book_to_skill.py all book.pdf --name machine-learning

# Auto-triggered via cache manager
python3 scripts/book_cache_manager.py cache book.pdf
# → automatically triggers refinement pipeline
```

### Knowledge Retrieval & Unified CLI

```bash
# 3-tier recall (external WAL+FTS5 + state.db + Hindsight + gbrain)
python3 scripts/kmm_cli.py recall --query "Agent memory system design" --limit 10

# Parse documents / analyze material / query book index
python3 scripts/kmm_cli.py parse report.pdf --json
python3 scripts/kmm_cli.py analyze ./source.md --markdown
python3 scripts/kmm_cli.py book-index search "guide"

# gbrain semantic search
gbrain search "knowledge graph" --limit 5
```

### Knowledge Discovery (automated)

Runs automatically via `scripts/nightly_maintenance.py`. Manual trigger:

```bash
python3 scripts/knowledge_discovery.py
```

### HTTP + MCP Shared Service (v0.5.2)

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

**14 Exposed MCP Tools (`src/mcp_server.py`):**
- Ingestion & readback: `kmm_ingest_link`, `kmm_read_note`, `kmm_collect_web`, `kmm_collect_video`, `kmm_collect_article`, `kmm_collect_document`
- Search & synthesis: `kmm_search`, `kmm_expand_citations`, `kmm_analyze`
- Notes, taxonomy & cloud sync: `kmm_create_note`, `kmm_list_categories`, `kmm_list_drives`, `kmm_sync_notes`, `kmm_health`

### Environment Variables Reference

| Variable | Description |
|----------|-------------|
| `KMM_TAXONOMY_FILE` / `KMM_CATEGORIES` | Closed-set category allowlist configuration |
| `KMM_ALLOWED_REMOTE_PREFIXES` / `KMM_SYNC_REMOTE` | Cloud sync remote prefix allowlist and default destination |
| `KMM_ALLOWED_LOCAL_ROOTS` | Local root directory allowlist enforced under HTTP service mode |
| `KMM_EXTRACT_CACHE_TTL` | Bounded in-memory TTL cache duration (seconds) for extracted pipeline URLs |
| `KMM_MAX_HEAVY_JOBS` | Bounded concurrency semaphore for heavy video ASR / document jobs (default `2`) |
| `KMM_ASYNC_SYNC` | Set to `1` to run post-write cloud sync in the background without blocking ingestion response |
| `KMM_BROKER_URL` / `KMM_BROKER_API_KEY_ENV` / `KMM_MODEL_SELECTION_FILE` | Multi-model broker base URL, key env var name, and dynamic active-model selection JSON path |
| `KMM_VISION_URL` / `KMM_VISION_MODEL` / `KMM_VISION_FALLBACK_URL` / `KMM_VISION_FALLBACK_MODEL` | Primary & fallback batched VLM endpoints and model IDs (up to 6 figures per call) |
| `KMM_RCLONE_TRANSFERS` / `KMM_RCLONE_CHECKERS` | Concurrency flags for `rclone copy` (`--transfers` / `--checkers`, defaults `6` / `8`) |
| `KMM_WEB_BUDGET_SECONDS` | Per-URL web extraction budget in seconds (default `60`, paired with `XAdapter` retry & direct fallback) |
| `KMM_PROXY_TIMEOUT` | MCP stdio proxy request timeout in seconds (default `360`) |
| `KMM_SEARCH_TIMEOUT` | Outer concurrency budget (seconds) for multi-layer `search_notes` aggregation (default `8`) |
| `KMM_LLM_FALLBACK_PROVIDER` / `KMM_LLM_FALLBACK_BASE_URL` / `KMM_LLM_FALLBACK_MODEL` / `KMM_LLM_FALLBACK_API_KEY` | Secondary LLM failover target with per-endpoint 60s circuit breaker |
| `KMM_LLM_FALLBACKS` | Ordered JSON failover list supporting `openai-responses` SSE, `disable_thinking`, `json_mode`, and `timeout` |
| `KMM_LLM_DISABLE_THINKING` / `KMM_LLM_JSON_MODE` | Explicit no-think (auto-enabled on SenseNova) and JSON object mode (auto-enabled on DeepSeek) |
| `KMM_SERVICE_TOKEN` / `KMM_SERVICE_TOKEN_FILE` | Fail-closed Bearer authentication token for `http_service.py` |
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
| `ingest_link(url_or_path, ...)` | End-to-end ingestion, citation expansion, enrichment, batched VLM, dual-file archive & optional sync |
| `read_note(note_path, *, category, topic, ...)` | Strict `KMM_NOTES_DIR` readback with optional remote check (`kmm_read_note`) |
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

### v0.5.2 (2026-12-22 — Reliability Hotfix: kmm_read_note & X Proxy Fallback)

- **`kmm_read_note` Fix & Circuit-Breaker Protection (`pipeline.py`, `mcp_server.py`)**: Imported missing `resolve_obsidian_note_path` for `category`/`topic` lookups and added `"exists": True`; updated MCP `_handle_read_note` to return non-error `{"ok": False, "exists": False, "error": ...}` on `FileNotFoundError` while keeping `PermissionError`/`ValueError` as MCP errors.
- **`XAdapter` Proxy Retry / Direct Fallback & Budget Hardening (`channels/x.py`, `web.py`)**: Added `_fetch_x_json` (`12s` -> `10s` socket retry -> `10s` `proxy=""` direct fallback under env proxies), raised default `KMM_WEB_BUDGET_SECONDS` to `60s`, preserved `http_err + attempts` on extraction failure, and aligned `plugin.yaml`, `install.sh`, docs, and tests (`162 passed`).

### v0.5.1 / v0.5.0 (2026-12-22 — Dual-File Illustrated Notes, Batched VLM, Adaptive Multi-Model Routing)

- **Dual-File Notes & Asset Pipeline**: Separated distilled compiled study notes (`<Topic>.md`) from cleaned full-text illustrated original archives (`source.md` + `assets/img_XX.ext` with `0644` permissions and orphan cleanup on re-ingest); excluded `source.md` from `notes_rag` and `knowledge_discovery`.
- **Inline Media & Smart VLM Selection**: Preserved inline images for X Draft.js `MEDIA`/`media_entities`, WeChat, Zhihu, Juejin, CSDN, GitHub README relative paths, Xiaohongshu, generic HTML (`readability`/`bs4`), and persisted video keyframes; added frame brightness/contrast filtering + context-keyword scoring to choose up to 6 key figures for single-batch VLM diagram extraction + RapidOCR fallback.
- **Adaptive Multi-Model & Reliability Hardening**: Added task/profile/selection-file adaptive routing (`model_profile`, `model`) across OpenAI Responses, DeepSeek, and SenseNova without lock-in, UTF-8 byte decoding for `text/event-stream` responses, parallel media staging + `fast_mode` pre-analysis, `rclone --transfers/--checkers`, stripped bare X citation URLs, added `kmm_read_note` (`14` MCP tools), `timings` telemetry, `360s` proxy timeout, and synced `plugin.yaml` / `install.sh` / docs to `v0.5.1`.

### v0.4.1 (2026-12-22 — Multi-Model Failover, CJK FTS5 Bigrams & Hardening)

- **Multi-Model LLM Failover & Fast-Fail (`llm_analyzer.py`)**: Supports primary + `KMM_LLM_FALLBACK_*` + `KMM_LLM_FALLBACKS` JSON chains across standard Chat Completions and `openai-responses` SSE streams, with per-endpoint 60s circuit-breaking, auto `json_mode` for DeepSeek, auto `thinking: {"type": "disabled"}` for SenseNova, fenced JSON slicing, and skipping Reduce when all Map chunks fail.
- **CJK 2-Gram FTS5 Search & Outer Deadline (`notes_rag/index.py`, `notes_rag/__init__.py`)**: Adds CJK bigram expansion to `docs_fts` and queries (with automatic `v2_cjk_bigram` schema migration while preserving exact matching for `book_fts` / `state.db`), plus bounded `KMM_SEARCH_TIMEOUT` across multi-layer search futures.
- **No-Negative Cache, Singleflight & Pooled Clients (`pipeline.py`, `video.py`, `knowledge_enricher.py`)**: Blocks caching failed/empty extractions, enforces `copy.deepcopy` isolation, deduplicates concurrent same-key extractions via singleflight events, limits heavy ASR/document tasks via `KMM_MAX_HEAVY_JOBS`, reuses `get_pooled_session`, and cleans up retired script names in secondary docs.

### v0.4.0 (2026-12-22 — Performance Overhaul, Security Hardening & ~49% LOC Consolidation)

- **Incremental FTS5 Engine & Pipeline Speedups**: Added `src/notes_rag/index.py` (SQLite WAL + FTS5 index placed at `<notes_root>/../.kmm_fts.sqlite3` so rclone/OneDrive never syncs SQLite files), write-time invalidation, and `contextlib.closing` connection cleanup. Verified 200-note synthetic benchmark: warm FTS5 search averages `1.219 ms` (vs. `2.381 ms` naive scan), and bounded URL extraction TTL cache (`KMM_EXTRACT_CACHE_TTL`) speeds repeat `ingest_link` calls from `54.84 ms` down to `1.39 ms` (`39.3x`). Added `ThreadPoolExecutor` parallel synthesis, pooled `requests.Session`, `mtime`-cached taxonomy/cookie loaders, cached `rclone` check, and 30s sidecar circuit-breakers.
- **Security & Edge-Case Hardening**: Enforced `validate_public_url` SSRF validation across channel/citation/redirect hops (7-hop cap, proxy-aware), HTTP local-path allowlisting (`KMM_ALLOWED_LOCAL_ROOTS`), fail-closed Bearer auth in `http_service.py`, `domains` traversal rejection, atomic `os.replace` writes + Obsidian topic collision disambiguation, Windows reserved filename suffixes + Unicode NFC, locked `_WHISPER_CACHE` / `_OAUTH_CACHE`, HTTP streaming byte limits, DuckDuckGo redirect unwrapping, and logged `llm_fallback_reason`.
- **Code Consolidation (-48.7% LOC)**: Pruned 13 dead/redundant modules and scripts (`13,008` LOC / 67 `.py` files -> `6,678` LOC / 52 `.py` files) while unifying 10 standalone operational scripts into `scripts/kmm_cli.py`; verified in isolated staging (`141 passed`, `kmm_e2e_smoke.py` `ok: true`, `sensitive_scan.py` clean).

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
