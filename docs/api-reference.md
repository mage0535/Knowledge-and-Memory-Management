# KMM API Reference

Version 0.5.2

## Unified Pipeline, Dual-File Notes, Multi-Model Routing & Indexing (v0.5.2)

### Multi-Model Adaptive Routing & Protocol Modes (`knowledge_collector.llm_analyzer`)

- `LlmKnowledgeAnalyzer`: Builds an ordered target pool from `KMM_LLM_*` -> `KMM_LLM_FALLBACK_*` -> `KMM_LLM_FALLBACKS` -> dynamic `KMM_MODEL_SELECTION_FILE`, covering standard Chat Completions and `openai-responses` / `codex-responses` SSE streams (`_extract_sse_text` with strict UTF-8 byte decoding via `_decode_response_text`).
- `select_targets(task_kind, model_profile, model_override)` & `compile_study_note(...)`: Dynamically selects models across providers according to `model_profile` (`"auto"`, `"deep"`, `"fast"`), active Hermes/OpenMausBot selection, or explicit `model` override without single-model lock-in; exposes `last_compile_fallback_from`, `fast_mode=True` single-pass pre-analysis, 60s circuit breakers, SenseNova `disable_thinking`, and DeepSeek `json_mode`.
- `media_assets` (`download_article_images`, `analyze_diagrams_vlm`, `finalize_assets_dir`): Downloads validated article images or local keyframes (`>=120px`, SHA-256 dedup, `0644` perms, stale `img_*` orphan cleanup), scores diagrams by contrast/luma + nearby text keywords (up to 6 figures), and runs single-batch VLM diagram caption/table extraction with RapidOCR fallback.

### `ingest_link(url_or_path, *, ..., download_images=True, vlm_diagrams=True, deep_note=True, save_source_archive=True, model_profile="auto", model=None) -> dict`

End-to-end link/video/document ingestion: bounded URL extraction cache -> concurrent depth-1 citation expansion, `fast_mode` pre-analysis, local KB enrichment (excluding self & `source.md`), and staged media download + batched VLM -> deep Obsidian note compilation (`<notes_root>/<category>/<topic>/<topic>.md` + `<topic>/source.md` + `assets/`) -> allowlisted `rclone` sync (`--transfers`/`--checkers`) + stage `timings` telemetry. Web extraction uses `KMM_WEB_BUDGET_SECONDS` (default `60`), preserves full `attempts` context on failure, and `XAdapter` performs a `12s` -> `10s` retry -> `10s` direct `proxy=""` fallback when env proxy nodes stall.

### `read_note(note_path=None, *, category=None, topic=None, max_chars=4000, verify_remote=True, remote=None) -> dict`

Strict `KMM_NOTES_DIR`-contained readback of compiled Markdown notes (`<category>/<topic>/<topic>.md` or direct `note_path`) with optional remote `rclone` size verification (`"ok": True, "exists": True`). In `mcp_server.py`, `kmm_read_note` translates missing files (`FileNotFoundError`) into non-error `{"ok": False, "exists": False, "error": ...}` (`isError=False`) while preserving `isError=True` for containment (`PermissionError`) and invalid argument (`ValueError`) errors.

### `LocalNotesIndex` & `notes_rag.index`

- `default_index_path(notes_root) -> Path`: Places the incremental SQLite WAL + FTS5 database outside `notes_root` (`notes_root.parent / ".kmm_fts.sqlite3"`) and excludes `source.md` archives from `LocalNotesIndex._scan_markdown_files()`.
- `get_notes_index(notes_root)` / `invalidate_notes_index(notes_root=None)`: Thread-safe FTS5 index lookup and write-time invalidation with `contextlib.closing` connection cleanup. Auto-migrates `meta.schema_ver` to `v2_cjk_bigram` to index overlapping CJK 2-grams inside `unicode61`.
- `escape_fts_query(query, max_terms=8, *, expand_cjk_bigrams=False) -> str`: Escapes user queries into quoted FTS5 tokens to prevent operator syntax injection; `LocalNotesIndex.search` enables `expand_cjk_bigrams=True` for direct CJK substring recall while preserving exact matching for `book_fts` / `state.db`.
- `NotesRAGManager._search_local_markdown(query, domains=None)`: Rejects directory-traversal `domains` escaping `notes_root` via `ValueError`.

### Security, SSRF & Runtime Controls (`runtime_support.py`, `channels/_http.py`, `http_service.py`)

- `validate_public_url(url, *, check_dns=True) -> str`: Rejects non-HTTP(S) schemes, loopback/private/CGNAT/link-local/metadata IPs, and SSRF redirects (enforced across manual 7-hop redirect loops; bypasses DNS lookup only when explicit env proxies are active while still blocking literal private IPs/hostnames). Set `KMM_ALLOW_PRIVATE_URLS=1` only for local tests.
- `validate_local_path_for_context(path) -> Path`: Under HTTP service requests (`http_request_context(True)`), blocks local file reads outside `KMM_ALLOWED_LOCAL_ROOTS` with `PermissionError`.
- `src/http_service.py`: Fail-closed Bearer token enforcement (`KMM_SERVICE_TOKEN` or `KMM_SERVICE_TOKEN_FILE`); `GET /health` returns `401` unauthenticated and `200` (`version: "0.5.2"`) when authorized; `POST /v1/ingest` maps SSRF `ValueError` -> `400`, disallowed local path `PermissionError` -> `403`, and valid requests -> `200`.

### Unified CLI (`scripts/kmm_cli.py` / `src/kmm_cli.py`)

Consolidates 10 operational subcommands under one entrypoint: `analyze`, `fetch`, `parse`, `recall`, `shadow-compare`, `gbrain-orphans`, `gbrain-compact`, `book-index`, `distill`, `gray-validate`.

### `classify_category(title, content="", *, requested_category=None, config=None) -> tuple[str, float, str]`

Enforce closed-set category selection from `KMM_TAXONOMY_FILE` / `KMM_CATEGORIES`. Raises `ValueError` for unauthorized explicit categories and falls back to `fallback_category` when confidence is below threshold.

### `validate_remote_target(remote_target, *, allowed_prefixes=None) -> str`

Validate `remote:path` syntax, reject path traversal/quotes, and enforce `KMM_ALLOWED_REMOTE_PREFIXES`.

## knowledge_collector

### `collect_web(url, strategy="auto") -> CollectionResult`

Collect web page content and generate a structured note.

Runtime routing path:

- 10 source-specific channel adapters (`x`, `github`, `zhihu`, `juejin`, `arxiv`, `hackernews`, `wechat`, `reddit`, `csdn`, `xiaohongshu`) when the URL matches a supported platform:
  - `zhihu`: official JSON APIs for Zhuanlan articles, single answers, and top question answers + `js-initialData` HTML fallback (optional `KMM_ZHIHU_COOKIE_FILE`)
  - `reddit`: cookie-less live subreddit/thread extraction via `AnySearchClient.extract_detail()` (UI/ad cleanup + title normalization), removed/deleted-post fallthrough to direct Arctic Shift (`/api/comments/tree`, `proxy=""`) and PullPush (8s timeout), plus optional OAuth2 / `KMM_REDDIT_COOKIE_FILE` (`old.reddit.com` HTML) / `KMM_REDDIT_PROXY`
- `trafilatura` when installed
- `readability-lxml` when installed
- `scrapling` / `curl_cffi` Chrome TLS impersonation fallback
- `r.jina.ai` Markdown reader fallback (disable via `KMM_DISABLE_JINA_READER=1`)
- BeautifulSoup fallback with JS-shell / anti-bot verification guard (`RuntimeError` raised cleanly if blocked)

Supported environment variables for ingestion, channels & video routing:

- `KMM_SYNC_REMOTE`: default cloud destination for live `ingest_link` immediate sync (must match `KMM_ALLOWED_REMOTE_PREFIXES`)
- `KMM_VIDEO_PROXY` / `KMM_CN_VIDEO_PROXY`: optional separate proxy for international (`youtube`, `tiktok`) vs. CN domestic (`bilibili`, `douyin`, `kuaishou`, default direct) video platforms (injected across `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` in downloader subprocesses)
- `KMM_REDDIT_PROXY`: optional proxy specifically for Reddit fallback paths
- `ANYSEARCH_API_KEY`: enables AnySearch vertical search and cookie-less live Web/Reddit extraction
- `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET`: optional Reddit OAuth2 credentials (not required in cookie-less mode)
- `KMM_YOUTUBE_COOKIES_FILE`, `KMM_TIKTOK_COOKIES_FILE`, `KMM_DOUYIN_COOKIES_FILE`, `KMM_BILIBILI_COOKIES_FILE`, `KMM_KUAISHOU_COOKIES_FILE`, `KMM_ZHIHU_COOKIE_FILE`, `KMM_REDDIT_COOKIE_FILE`: optional path to external Netscape/JSON cookie files kept outside the repository
- `KMM_DISABLE_JINA_READER=1`: disable remote `r.jina.ai` fallback when running strictly offline

```python
from knowledge_collector import collect_web
result = collect_web("https://example.com/article")
print(result.note_path)  # path to generated note
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `url` | str | required | Target URL |
| `strategy` | str | `"auto"` | auto / simple_page / dynamic_page / anti_bot_page / batch_site |

Returns `CollectionResult(source_type, title, content_preview, url, note_path, gbrain_slug, extractor, metadata)`.

---

### `collect_video(url) -> CollectionResult`

Create a structured capture note from a video URL across YouTube, Bilibili, Douyin (incl. cookie-less `iesdouyin.com` Safari iOS H5 `_ROUTER_DATA` watermark-free audio ASR), TikTok, and Kuaishou (`visionVideoDetail` GraphQL fallback + `curl_cffi` streaming media download).

```python
from knowledge_collector import collect_video
result = collect_video("https://www.youtube.com/watch?v=xxx")
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `url` | str | required | Video URL (YouTube, Bilibili, Douyin, TikTok, Kuaishou, plus short links) |

Returns `CollectionResult` with `metadata.video_id` and `subtitles` fields.

---

### `collect_article(source, keyword) -> CollectionResult`

Collect article content by source platform and keyword or URL.

Keyword mode now performs real discovery before falling back:

- `hackernews`: Algolia HN search API
- `wechat` / `reddit` / `csdn` / `xiaohongshu`: DuckDuckGo HTML discovery with site filters
- generic source types: DuckDuckGo HTML discovery
- if discovery fails, KMM preserves the unresolved search as a structured note

```python
from knowledge_collector import collect_article
result = collect_article("wechat", "weekly digest")
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `source` | str | required | Source platform (wechat, web, etc.) |
| `keyword` | str | required | Search keyword or URL |

---

### `collect_document(path) -> CollectionResult`

Collect document content (PDF, DOCX, MD, etc.) via MarkItDown conversion.

```python
from knowledge_collector import collect_document
result = collect_document("./report.pdf")
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `path` | str | required | Local file path |

---

### `collect_book(path) -> dict`

Trigger book-to-skill refinement pipeline.

```python
from knowledge_collector import collect_book
result = collect_book("./machine-learning.pdf")
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `path` | str | required | PDF or EPUB file path |

---

### `generate_note(material, template="article", note_title=None) -> dict`

Generate a Markdown note and knowledge JSON sidecar.

```python
from knowledge_collector import generate_note
note = generate_note(
    {"title": "My Note", "content": "KMM extracts claims and concepts."},
    template="note",
)
print(note["note_path"])      # path to .md
print(note["knowledge_path"]) # path to .knowledge.json
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `material` | dict\|str | required | `{title, content, domain, tags}` or raw string |
| `template` | str | `"article"` | article / note / video / web |
| `note_title` | str\|None | None | Override title |

Returns `{note_id, note_path, knowledge_path, domain, title, analysis, dedup}`.  
`dedup: True` when note already existed with same content hash and was returned instead of duplicated.

---

### `analyze_material(material, source_type="article") -> dict`

Analyze source material and return a knowledge object.

```python
from knowledge_collector import analyze_material
knowledge = analyze_material(
    {"title": "Layered Recall", "content": "Layered recall is a memory architecture."},
    source_type="note",
)
print(knowledge["object_id"])      # ko-layered-recall-{sha256[:16]}
print(knowledge["keywords"])       # ["layered", "recall", "memory"]
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `material` | dict\|str\|None | required | Source material |
| `source_type` | str | `"article"` | Type hint for analysis |

Returns `kmm.knowledge_object.v1` dict.

---

### `migrate_knowledge_object(obj, target_version) -> dict`

Migrate a knowledge object between schema versions.

```python
from knowledge_collector.analysis import migrate_knowledge_object
obj = migrate_knowledge_object(old_obj, "kmm.knowledge_object.v2")
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `obj` | dict | required | Source knowledge object |
| `target_version` | str | required | Target schema version string |

Raises `ValueError` if no migration path exists.

---

### `render_knowledge_note(knowledge, include_source=True) -> str`

Render a knowledge object as readable Markdown.

```python
from knowledge_collector import render_knowledge_note
md = render_knowledge_note(knowledge, include_source=True)
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `knowledge` | dict | required | Knowledge object dict |
| `include_source` | bool | True | Include source content at end |

---

## notes_rag

### `create_note(title, content, domain="personal", tags=None) -> dict`

Create a note and returns its location info plus analysis.

```python
from notes_rag import create_note
note = create_note("Agent Memory", "Layered memory design", domain="shared")
```

### `search_notes(query, domains=None) -> list[dict]`

Multi-layer fused search across local notes, state FTS5, Hindsight, gbrain.

```python
from notes_rag import search_notes
results = search_notes("agent memory architecture", domains=["shared"])
for r in results:
    print(r["source"], r["title"], r["score"])
```

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `query` | str | required | Search query |
| `domains` | list[str]\|None | all | personal, shared, archive |

Returns list of `{title, content, score, url, source}`.

### `sync_notes_to_cloud(remote=None) -> dict`

Sync local notes to configured cloud remote.

```python
from notes_rag import sync_notes_to_cloud
result = sync_notes_to_cloud()  # uses KMM_SYNC_REMOTE env
```

---

## cloud_sync

### `list_cloud_drives() -> list[str]`

List configured rclone remotes.

```python
from cloud_sync import list_cloud_drives
drives = list_cloud_drives()
```

### `sync_to_cloud(local, remote) -> subprocess.CompletedProcess`

Copy local directory to cloud. `remote` format: `"remote:path"`.

### `sync_from_cloud(remote, local) -> subprocess.CompletedProcess`

Copy from cloud to local directory.

### `bidirectional_sync(remote, local=None, resync=False) -> subprocess.CompletedProcess`

Bisync between local and cloud. First run requires `resync=True`.

```python
from cloud_sync import bidirectional_sync
bidirectional_sync("onedrive:notebooks/notes", local="/data/notes", resync=True)
```

---

## knowledge_augmentation

### `AugmentedSearch.search(query, domain="", local_only=False, web_only=False) -> dict`

Local-first search with AnySearch web fallback.

```python
from knowledge_augmentation import AugmentedSearch
searcher = AugmentedSearch()
result = searcher.search("China GDP 2026", domain="finance")
print(result["source"])  # "local", "web", or "hybrid"
```

Returns `{query, source, local_weight, results, augmented}`.

### `AugmentedSearch.list_domains() -> list[dict]`

List available AnySearch vertical domains.

### `AnySearchClient.extract_detail(url) -> dict[str, str]`

Extract structured URL content (`{"url", "title", "content"}`) via AnySearch MCP HTTP endpoint. Used by cookie-less Reddit extraction and Web fallback.

### `AnySearchClient.extract(url) -> str`

Convenience wrapper returning cleaned Markdown body text from `extract_detail(url)["content"]`.

---

## MCP Server

### `python src/mcp_server.py`

Supported transports:

- `KMM_MCP_TRANSPORT=stdio`
- `KMM_MCP_TRANSPORT=http`

HTTP mode defaults:

- host: `127.0.0.1`
- port: `9797`

HTTP endpoints:

- `GET /health`
- `POST /mcp`
- `POST /rpc`

POST uses the same JSON-RPC request shape as stdio mode:

```json
{"jsonrpc":"2.0","id":1,"method":"tools/list"}
```

Tool names (14 tools):

- `kmm_ingest_link`
- `kmm_read_note`
- `kmm_collect_web`
- `kmm_collect_video`
- `kmm_collect_article`
- `kmm_collect_document`
- `kmm_expand_citations`
- `kmm_search`
- `kmm_analyze`
- `kmm_create_note`
- `kmm_list_categories`
- `kmm_health`
- `kmm_list_drives`
- `kmm_sync_notes`

---

## Compiled Checksums & Verification

```bash
python3 -m compileall -q src scripts tests
pytest -q                          # 162 passed (v0.5.2)
python3 scripts/kmm_e2e_smoke.py   # end-to-end validation
python3 scripts/sensitive_scan.py  # privacy scan
```
