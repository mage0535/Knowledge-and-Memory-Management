# Knowledge and Memory Management（知识和记忆体管理）

超越「记住」——**知识采集 → 笔记生成 → 语义检索 → 云盘同步** 全链路插件扩展。

> 📦 **定位**：[hermes-memory-installer](https://github.com/mage0535/hermes-memory-installer) 的能力扩展层。
> 底座解决「记住」，KMM 解决「知识从哪来、如何用」。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![Version 0.5.2](https://img.shields.io/badge/Version-0.5.2-blue)](plugin.yaml)
[![yt-dlp 2026.12](https://img.shields.io/badge/yt--dlp-2026.12-green)](https://github.com/yt-dlp/yt-dlp)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](https://github.com/mage0535/Knowledge-and-Memory-Management/pulls)

[**English**](README_EN.md) | [**采集管线**](docs/collection-pipeline.md) | [**API 文档**](docs/api-reference.md)

---

## v0.5.2 / v0.5.1 / v0.5.0 核心升级亮点

- **X / 社媒代理容错与 `kmm_read_note` 非错误查重 (`channels/x.py` + `web.py` + `mcp_server.py` + `pipeline.py`)**：
  - `XAdapter` 新增 `_fetch_x_json`（`12s` 首试 → `10s` 新连接重试代理负载均衡器 → 启用环境代理时 `10s` `proxy=""` 直连回退；仅捕获网络超时/连接异常而不吞 `HTTPError`），搭配 `KMM_WEB_BUDGET_SECONDS` 默认 `60s` 与 `http_err + attempts` 完整报错，避免单条慢节点卡顿拖垮整次抓取。
  - 修复 `read_note(category=..., topic=...)` 缺失 `resolve_obsidian_note_path` 导入问题；`kmm_read_note` 对不存在笔记返回非错误载荷 `{"ok": False, "exists": False, "error": ...}`（目录越权或非法参数仍正常报 MCP 错误），防止 Agent 查重空笔记误触 MCP 连续失败熔断。

- **双文件知识笔记架构与本地配图归档 (`note_generator.py` + `media_assets.py` + `pipeline.py`)**：
  - 彻底告别把上万字原文塞进主笔记尾部与丢图问题：主笔记 `<notes_root>/<分类>/<主题名>/<主题名>.md` 只保存经大模型编译提炼的结构化学习笔记（元信息表格、Mermaid 架构图、按小节拆解、`【原文依据】` vs `【延伸扩展】` 严格边界标注、[[本地双向关联]]、行动清单与原位插图）；完整清洗后的带图原文归档于同目录 `source.md`（并由 `[[source|查看完整带图原文存档]]` 互链）。
  - 文章配图自动经 SSRF 防护下载至 `<主题名>/assets/img_XX.ext`（SHA-256 去重、`>=120px` 过滤图标、复采自动清理孤儿图、`0644` 权限），并在 `source.md` 与主笔记中自动改写为本地相对路径；`notes_rag` 与 `knowledge_discovery` 自动排除 `source.md` 防止检索与双链污染。
  - **全渠道配图保留与视频关键帧**：覆盖 **X Long Article Draft.js (`MEDIA`/`media_entities`/`cover_media`)、公众号、知乎、掘金、CSDN、GitHub README 相对路径、小红书与通用 HTML**，并支持视频关键帧持久化归档。
- **批量 VLM 读图 + 自适应多模型调度 (`media_assets.py` + `llm_analyzer.py`)**：
  - **智能选图与单次批量 VLM**：结合图像亮度/对比度（过滤纯黑/低信息视频帧）与邻近文本关键词加权筛选最多 6 张关键图表，单次多模态请求生成中文图注与架构/参数对比表，支持主线 VLM → 备用 VLM → RapidOCR 多级降级。
  - **自适应多模型路由（无单一模型锁死）**：支持按任务阶段、`model_profile`（`auto` / `deep` / `fast`）、会话模型选择文件（`KMM_MODEL_SELECTION_FILE`）及 `model` 指定，在 OpenAI Responses (`gpt-6.x`)、DeepSeek、SenseNova 等兼容接口间自动调度与 60s 熔断切换；新增 `text/event-stream` UTF-8 原始字节强制解码防乱码、`deep_note=True` 并发媒体抓取 + `fast_mode` 预分析及全链路耗时 telemetry（`timings`）。
- **14 个 MCP 工具与回读核验 (`mcp_server.py`)**：新增 `kmm_read_note`（支持本地读取与 `verify_remote=true` 云端回读校验）；`kmm_ingest_link` 与 `POST /v1/ingest` 新增 `download_images`、`vlm_diagrams`、`deep_note`、`save_source_archive`、`model_profile`、`model` 可选参数；`rclone copy` 默认开启并发 `--transfers`/`--checkers`。

## v0.4.0 核心升级亮点

- **性能重构与增量索引 (`notes_rag/index.py` + `pipeline.py`)**：
  - 新增增量 SQLite WAL + FTS5 本地笔记索引，索引库默认落盘于 `notes_root` 上级目录（`.kmm_fts.sqlite3`，不污染笔记目录，OneDrive/rclone 不会同步数据库文件），配合 `invalidate_notes_index` 写后即时失效与 `contextlib.closing` 确定性连接释放。
  - 200 条合成笔记基准实测：FTS5 热检索均值 `1.219 ms`（对比朴素扫描 `2.381 ms`）；命中 `KMM_EXTRACT_CACHE_TTL` 有界 URL 抽取缓存后，单条入库由 `54.84 ms` 降至 `1.39 ms`（`39.3x` 提速）。
  - 全局复用 `requests.Session` 连接池、`mtime` 缓存分类与 Cookie 配置、`rclone` 可用性缓存、`ThreadPoolExecutor` 并发合成（引用展开 + LLM/规则分析 + 本地/联网延伸）以及 30 秒 Hindsight/gbrain 侧车熔断器。
- **企业级安全与边界加固**：
  - 全链路 SSRF 防护（`validate_public_url` + 最多 7 跳手工重定向校验，拒绝私网/回环/CGNAT/元数据目标，同时兼容环境变量代理场景）。
  - HTTP 上下文强制本地路径隔离（`KMM_ALLOWED_LOCAL_ROOTS` 白名单校验）与 `domains` 路径穿越拦截；`src/http_service.py` 默认 fail-closed Bearer Token 鉴权；`os.replace` 原子写盘、Obsidian 重名主题哈希避让、Windows 保留文件名过滤与 Unicode NFC 规范化；Whisper/OAuth 缓存线程锁、流式下载字节上限、DuckDuckGo 跳转解包与 LLM 回落原因审计（`llm_fallback_reason`）。
- **约 50% 代码精简与统一 CLI (`scripts/kmm_cli.py`)**：`src/` 与 `scripts/` Python 代码由 `13,008` 行（67 个文件）收敛精简至 `6,678` 行（52 个 `.py` 文件，`-48.7%`），100% 保留全部全模态采集、10 大渠道、5 大视频平台（无 Cookie 优先 + 可选 Cookie）与 13 个 MCP 工具能力；并将 10 个独立运维/解析/召回/索引/gbrain/蒸馏脚本收口至统一子命令入口 `scripts/kmm_cli.py`。
- **完整全模态流水线 (`ingest_link`)**：输入任意网页/社交/论文/视频/文档链接 → 10 个专用渠道适配器（**X/Twitter 含 X 长文、GitHub、知乎官方 JSON API、掘金、arXiv、Reddit 无 Cookie AnySearch + Arctic Shift/PullPush、Hacker News、微信公众号、CSDN、小红书**）或 `trafilatura`/`readability`/`curl_cffi`/Scrapling/`r.jina.ai` 采集正文（自动拦截 JS 空壳与反爬验证页）→ 视频支持 **YouTube / B站 / 抖音 / TikTok / 快手**（短链解析、国内直连与海外代理分流、`--js-runtimes node`、抖音无 Cookie `iesdouyin.com` H5、快手 GraphQL、`curl_cffi` 流式下载、字幕与 `faster-whisper` ASR、可选关键帧 RapidOCR）→ depth-1 引用展开 → 本地 `[[双向链接]]` 与联网延伸 → 封闭式 `<notes_root>/<Category>/<Topic>/<Topic>.md` 归档。

---

## 架构总览

```
输入源（网页 / 10 大社媒与文章渠道 / 5 大视频平台 / PDF·Office·图片）
   │
   ▼
[1] 采集层 (channels/* + web.py + video.py + document.py)
   ├─ 渠道适配器：X/Twitter(含长文 Draft.js)、GitHub、知乎、掘金、arXiv、微信、Reddit(无Cookie)、HN、CSDN、小红书
   ├─ 知识视频：YouTube / B站 / 抖音(无Cookie H5) / TikTok / 快手（代理分流 + 字幕 + faster-whisper ASR + 关键帧）
   └─ 网页/文档：trafilatura / readability / Scrapling / curl_cffi / r.jina.ai / MarkItDown / Docling / OCR
   │
   ▼
[2] 并行增强、配图与编译层 (pipeline.py + media_assets.py + llm_analyzer.py)
   ├─ 并行预处理：depth-1 引用展开 (citation_expander) + 本地/AnySearch 延伸 + fast_mode 预分析
   ├─ 配图与 VLM：SSRF 校验下载至 assets/ (0644/去重/清孤儿) → 亮度对比度与关键词筛选 ≤6 图 → 批量 VLM/OCR
   └─ 自适应编译：auto / deep / fast 路由 (OpenAI Responses / DeepSeek / SenseNova)，60s 熔断切换 + 【原文依据/延伸扩展】
   │
   ▼
[3] 双文件 Obsidian 归档 + 增量索引 + 云同步 (note_generator.py + notes_rag/ + cloud_sync/)
   ├─ <notes_root>/<分类>/<主题>/<主题>.md        ← 精炼学习笔记（含 Mermaid 图、图注表、[[wikilinks]]）
   ├─ <notes_root>/<分类>/<主题>/source.md          ← 完整带图原文存档（notes_rag & 知识发现自动跳过）
   ├─ <notes_root>/<分类>/<主题>/assets/img_*     ← 本地配图 / 视频关键帧（相对路径引用）
   ├─ <notes_root>/../.kmm_fts.sqlite3             ← 外置 SQLite WAL + 中文 2-gram FTS5（云盘不误同步）
   └─ rclone 云盘同步（12+ 驱动，并发 --transfers/--checkers） + 可选 Hindsight / gbrain 三层召回
   │
   ▼
[4] 开放接入层：14 MCP 工具 (src/mcp_server.py + scripts/kmm_mcp_proxy.py) · Bearer HTTP (src/http_service.py) · 统一 CLI (scripts/kmm_cli.py)
```

---

## 模块组成

| 模块 | 路径 | 功能 |
|------|------|------|
| **知识采集与编译管线** | `src/knowledge_collector/` | 覆盖 `pipeline.py`、`media_assets.py`、`llm_analyzer.py`、`note_generator.py`、`citation_expander.py`、`knowledge_enricher.py`、`taxonomy.py`、`web.py`、`video.py`、`document.py`、`scene_detector.py` 与 `channels/` |
| **笔记 RAG 与 FTS5** | `src/notes_rag/` | 外置 WAL + 中文 2-gram FTS5 索引（`index.py`）、三层上下文召回、`source.md` 自动过滤 |
| **MCP 与 HTTP 服务** | `src/mcp_server.py` / `src/http_service.py` / `scripts/kmm_mcp_proxy.py` | 14 个 MCP 工具（含 `kmm_read_note`）、Fail-Closed Bearer 鉴权与零依赖 stdio 代理 |
| **云盘同步** | `src/cloud_sync/` | `rclone` 统一驱动（12+ 云盘并发同步与远端回读校验 `verify_remote_file`） |
| **知识增广** | `src/knowledge_augmentation/` | 本地笔记优先 + AnySearch 垂直搜索 / 网页抽取回落 |
| **统一 CLI 与运维脚本** | `src/kmm_cli.py` / `scripts/` | `kmm_cli.py`（10 子命令收口）、`knowledge_discovery.py`、`book_to_skill.py`、`nightly_maintenance.py` |
| **详细文档** | `docs/` | [API 文档](docs/api-reference.md)、[采集管线](docs/collection-pipeline.md)、[云同步](docs/cloud-sync.md)、[快速开始](docs/quick-start.md)、[版本表](docs/tool-versions.md) |

---

## 40+ 采集分析工具全集

### 🌐 网页采集（9 引擎）

| 工具 | 类型 | 能力 | 适用场景 |
|------|------|------|----------|
| **Scrapling** | MCP | ⭐⭐⭐⭐⭐ | 反检测采集，Cloudflare 绕过，stealthy/dynamic/http 三模式 |
| **Chrome DevTools** | MCP | ⭐⭐⭐⭐⭐ | 浏览器自动化，JS 执行，网络分析，性能追踪 |
| **GStack Browser** | 内置 | ⭐⭐⭐⭐⭐ | Hermes 内置浏览器 + 视觉分析 |
| **knowledge_fetch_router** | 脚本 | ⭐⭐⭐⭐ | 智能路由（trafilatura→readability→Crawl4AI） |
| **knowledge_site_crawler** | 脚本 | ⭐⭐⭐⭐ | Crawlee 同域名批量爬取 |
| **obscura_fetch_bridge** | 桥接 | ⭐⭐⭐ | 动态网页 Markdown 提取 |
| **opensquilla_bridge** | 桥接 | ⭐⭐⭐ | 轻量侧车采集 |
| **web_extract** | 内置 | ⭐⭐ | 纯 HTTP 内容提取 |
| **ripgrep_kb_scan** | 脚本 | ⭐⭐ | 知识库预筛去重 |

### 🎬 视频采集（12 工具）

| 工具 | 类型 | 能力 | 适用场景 |
|------|------|------|----------|
| **douyin_video_intake** | 脚本 | ⭐⭐⭐⭐⭐ | 抖音元数据+字幕+ASR |
| **douyin_batch_transcriber** | 脚本 | ⭐⭐⭐⭐⭐ | 抖音批量多视频并发转录 |
| **social_video_intake** | 脚本 | ⭐⭐⭐⭐⭐ | 通用社交视频统一入口 |
| **universal-video-analyzer** | Skill | ⭐⭐⭐⭐⭐ | 多语言OCR/人脸/质量/BGM/情感 |
| **media_transcriber_wrapper** | 脚本 | ⭐⭐⭐⭐ | 通用媒体转录包装器 |
| **yt-dlp** | CLI | ⭐⭐⭐⭐ | 1000+网站视频下载 |
| **Whisper ASR** | 引擎 | ⭐⭐⭐⭐ | 99+语言语音转文字 |
| **EasyOCR** | 引擎 | ⭐⭐⭐ | 视频关键帧文字提取 |
| **PaddleOCR** | 引擎 | ⭐⭐⭐⭐ | 70k⭐ 高精度 OCR |
| **FFmpeg** | CLI | ⭐⭐⭐ | 视频切分/转码/音频提取 |
| **Tesseract OCR** | CLI | ⭐⭐⭐ | 开源 OCR（中文支持） |
| **YouTube Analytics** | Skill | ⭐⭐⭐⭐ | 频道/视频数据分析 |

### 📄 文档/OCR（10 工具）—— MarkItDown + SenseNova 兼容

| 工具 | 能力 | 说明 |
|------|------|------|
| **MarkItDown** | ⭐⭐⭐⭐⭐ | 统一转换 PDF / Office / HTML / CSV / JSON / XML / 图片 / 邮件等公开格式 |
| **SenseNova PDF 分析** | ⭐⭐⭐⭐⭐ | 文字型+扫描型 PDF，表格/图表/多页全量提取 |
| **SenseNova PPT 分析** | ⭐⭐⭐⭐⭐ | 全 Slide 文本/表格/图表/嵌入图片提取 |
| **SenseNova Word 分析** | ⭐⭐⭐⭐⭐ | 正文/表格/高亮/格式/多文档对比 |
| **umi_ocr_bridge** | ⭐⭐⭐⭐ | 中文 OCR 增强桥接 |
| **doc_parse_router** | ⭐⭐⭐⭐ | 多格式路由（PDF/HTML/MD/Office） |
| **Magic-PDF** | ⭐⭐⭐⭐ | PDF → Markdown 转换 |
| **MinerU** | ⭐⭐⭐⭐ | 文档内容智能提取 |
| **PaddleOCR** | ⭐⭐⭐⭐ | 70k⭐ 百度开源高精度 OCR |
| **book_cache_manager** | ⭐⭐⭐⭐ | 书籍索引 + 按需缓存 + 自动精炼 |

### 📝 文章/社交渠道（10 适配器）

X / Twitter（含 X Long Articles 长文）/ GitHub（仓库 README、Blob、Issue/PR、Gist）/ 知乎（专栏文章 / 单条回答 / 问题高赞回答官方 JSON API + `js-initialData` 回落，支持可选 `KMM_ZHIHU_COOKIE_FILE`）/ 稀土掘金 / arXiv（Atom + HTML5 章节）/ 微信公众号 / Reddit（无 Cookie 优先走 `AnySearchClient.extract_detail()` 实时正文/评论与版块提取，自动清洗 UI/广告；已删帖自动回落 Arctic Shift 直连 `/api/comments/tree` 与 PullPush 8s 兜底；支持可选 OAuth2 / `KMM_REDDIT_COOKIE_FILE` + `old.reddit.com` HTML / `KMM_REDDIT_PROXY`）/ Hacker News / CSDN / 小红书（图文+OCR）

### 🎬 知识视频平台（5 平台 + 短链解析）

YouTube（含 `youtu.be`、`/shorts`）/ Bilibili（含 `b23.tv`）/ 抖音（含 `v.douyin.com`、`iesdouyin.com`，支持无 Cookie H5 移动端分享页 + Safari iOS TLS 模拟 + `_ROUTER_DATA` 无水印 `playwm -> play` 直链 ASR）/ TikTok（含 `vm/vt.tiktok.com`）/ 快手（含 `v.kuaishou.com`，支持 `visionVideoDetail` GraphQL 兜底与 `KMM_KUAISHOU_COOKIES_FILE`）；支持国内直连与海外视频代理分流（全量透传 `ALL_PROXY`/`HTTPS_PROXY`）、`curl_cffi` 流式下载、平台 Cookie 文件环境变量配置与 SSR 兜底。

### 🔬 知识分析（7 工具）

web_search / web_extract / NLI 事实核查 / 评论摘要 / 新闻丰富 / 关键词提取 / 交叉验证

### 🧠 知识管理（4 工具）—— 全新

| 工具 | 能力 | 说明 |
|------|------|------|
| **kmm_cli (unified CLI)** | ⭐⭐⭐⭐⭐ | 统一收口 `recall`/`parse`/`analyze`/`fetch`/`book-index`/`gbrain-orphans`/`gbrain-compact`/`distill`/`shadow-compare`/`gray-validate`（替代 10 个旧独立脚本） |
| **knowledge_discovery** | ⭐⭐⭐⭐⭐ | 扫描本地新笔记 → gbrain 录入 |
| **onedrive_bidirectional_sync** | ⭐⭐⭐⭐⭐ | OneDrive 双向增量同步（每4小时） |
| **nightly_maintenance** | ⭐⭐⭐⭐⭐ | 凌晨维护母脚本（调用 `knowledge_discovery`、`onedrive_bidirectional_sync` 与 `kmm_cli recall`） |

### 📚 知识精炼（6 工具）

| 工具 | 能力 | 说明 |
|------|------|------|
| **book_to_skill 管线** | ⭐⭐⭐⭐⭐ | PDF/EPUB → 结构化 Skill + KMM 笔记 |
| **pdfplumber 引擎** | ⭐⭐⭐⭐ | 表格保留提取（技术书首选） |
| **pdftotext 引擎** | ⭐⭐⭐⭐ | 快速文本提取 |
| **双引擎降级链** | ⭐⭐⭐⭐ | pdfplumber→pdftotext→pdfminer 自动降级 |
| **章节自动分割** | ⭐⭐⭐⭐ | 三层分割策略 |
| **自动触发管线** | ⭐⭐⭐⭐⭐ | `book_cache_manager` 下载后自动精炼 |

---

## 快速安装

```bash
# 可选：如已安装 hermes-memory-installer，可先指向 agent home
export AGENT_HOME="${AGENT_HOME:-$HOME/.hermes}"

# 克隆仓库
git clone https://github.com/mage0535/Knowledge-and-Memory-Management.git
cd Knowledge-and-Memory-Management

# 运行安装程序
bash install.sh
```

安装程序自动完成：
1. 检测 Agent 环境（`AGENT_HOME` / `HERMES_HOME`、gbrain、Hindsight）
2. 安装/升级 Python 依赖（yt-dlp、scrapling、paddleocr 等）
3. 检测系统工具（ffmpeg、tesseract、rclone）
4. 配置云盘双向同步规则
5. 注册定时知识采集 cron 任务
6. 配置知识发现自动管线

---

## 使用指南

### 1. 一键采集与双文件归档 (`ingest_link` + `read_note`)

```text
<notes_root>/../.kmm_fts.sqlite3                 # 外置 SQLite WAL + 中文 2-gram FTS5（脱离云同步目录）
<notes_root>/<分类>/<主题名称>/
├── <主题名称>.md                                # 结构化精炼笔记（摘要、Mermaid 图、VLM 图表、双向链接）
├── source.md                                    # 清洗后的完整带图原文存档（不参与 RAG / 发现检索）
├── <主题名称>.knowledge.json                    # 结构化知识点与元数据（claims / keywords / references）
└── assets/
    ├── img_01.jpg ...                           # 本地化文章配图 / 视频关键帧（0644，相对路径引用）
```

```python
from knowledge_collector import ingest_link, read_note

# 1) 全链路采集网页 / X 长文 / 公众号 / 知乎 / GitHub / 视频（含配图下载、批量 VLM 与云同步）
res = ingest_link(
    "https://example.com/article",
    model_profile="auto",          # auto / deep / fast
    deep_note=True,
    save_source_archive=True,
    sync_remote="onedrive:Obsidian/学习笔记",
)
print(res["category"], res["note_path"], res["timings"])

# 2) 本地读取 + 可选云端回读校验
verified = read_note(res["note_path"], verify_remote=True)
print(verified["exists"], verified["remote_verification"]["verified"])
```

```bash
# 按分类快速提取网页 / 微信公众号文章（同样走对应渠道适配器）
python3 -c "
from knowledge_collector import collect_web
result = collect_web('https://mp.weixin.qq.com/s/xxx')
print(result.title, result.note_path)
"

# 单独采集视频（自动字幕 + 关键帧 OCR + faster-whisper ASR）
python3 -c "
from knowledge_collector import collect_video
result = collect_video('https://www.youtube.com/watch?v=xxx')
print(len(result.subtitles), result.metadata)
"
```

### 2. 文档智能分析

```bash
# MarkItDown 统一文档采集（推荐）
python3 -m knowledge_collector.document report.pdf
python3 -m knowledge_collector.document --batch ./docs/ --progress

# SenseNova PDF 分析 — 如服务器环境提供对应脚本
python3 $AGENT_HOME/scripts/sensenova_dispatcher.py pdf report.pdf

# SenseNova PPT 分析 — 全Slide提取
python3 $AGENT_HOME/scripts/sensenova_dispatcher.py ppt presentation.pptx

# SenseNova Word 分析 — 正文+表格+格式
python3 $AGENT_HOME/scripts/sensenova_dispatcher.py word document.docx
```

### 3. 书籍自动精炼

```bash
# 方式一：手动触发
python3 $AGENT_HOME/scripts/book_to_skill.py all book.pdf --name machine-learning

# 方式二：通过缓存管理器（自动触发精炼）
python3 $AGENT_HOME/scripts/book_cache_manager.py cache book.pdf
# → 自动触发 book_to_skill.py all → Skill + KMM 笔记
```

### 4. 知识检索与统一 CLI

```bash
# 三层召回（外置 WAL+FTS5 + state.db + Hindsight + gbrain）
python3 $AGENT_HOME/scripts/kmm_cli.py recall --query "Agent 记忆系统设计" --limit 10

# 文档路由解析 / 知识分析 / 书籍索引检索
python3 $AGENT_HOME/scripts/kmm_cli.py parse report.pdf --json
python3 $AGENT_HOME/scripts/kmm_cli.py analyze ./source.md --markdown
python3 $AGENT_HOME/scripts/kmm_cli.py book-index search "guide"

# gbrain 语义搜索
gbrain search "知识图谱构建" --limit 5
```

### 5. 知识发现（自动化）

每周日凌晨自动执行，也可手动触发：

```bash
# 扫描本地笔记 → 自动录入 gbrain
python3 $AGENT_HOME/scripts/knowledge_discovery.py
```

### 6. 云盘双向同步

```bash
# 自动（每4小时 cron）
# 手动：
bash $AGENT_HOME/scripts/onedrive_bidirectional_sync.sh
```

---

## 知识增广（Knowledge Augmentation）

**当本地笔记不够用，自动走 AnySearch 垂直搜索补全。**

```
用户搜索 → search_notes("比亚迪 2026Q1 财报")
    │
    ├─ 本地命中 (score ≥ 0.6) → 直接返回笔记结果
    │
    └─ 本地不足 (score < 0.6) → AnySearch 垂直搜索
         ├─ domain=finance (财务数据)
         ├─ domain=academic (论文)
         └─ 结果自动标注来源 web，可导入笔记库
```

```bash
# 安装后即可使用
export ANYSEARCH_API_KEY="as_sk_xxxx"
python -c "
from knowledge_augmentation import AugmentedSearch
s = AugmentedSearch()
r = s.search('中国 2026 年 GDP 预测', domain='finance')
print(r['source'], '-', len(r['results']), '条结果')
"
```

---

## 云盘同步

支持 12+ 云盘驱动，全部通过 rclone 统一接口：

| 云盘 | 认证方式 | 同步模式 |
|------|----------|----------|
| OneDrive | OAuth | 双向增量（每4h） |
| Google Drive | OAuth | 单向 + 按需 |
| 阿里云盘 | Token | 单向备份 |
| 百度网盘 | OAuth | 单向备份 |
| Dropbox / Mega / pCloud / 天翼云 / 123云盘 / S3 / WebDAV | 按 rclone 标准 | 可配置 |

---

## 采集编排

采集不是孤立的——它与记忆体、知识图谱、笔记、云盘形成闭环：

```
采集 → 处理 → 笔记 → gbrain 知识图谱 → 云盘双向同步
  │                                              │
  └──────────── 下次采集先去重 ────────────────┘
```

### 自动化调度（核心维护与同步脚本）

| 调度 | 脚本 / 命令 | 频率 |
|------|-------------|------|
| 凌晨维护（含知识发现与三层召回） | `scripts/nightly_maintenance.py` | 每日 03:30 |
| OneDrive 双向增量同步 | `scripts/onedrive_bidirectional_sync.sh` | 每 4 小时 |
| 新笔记扫描入图谱（自动忽略 `source.md`） | `scripts/knowledge_discovery.py` | 按需 / 每周 |
| 知识图谱孤页修复 | `scripts/kmm_cli.py gbrain-orphans` | 每日 03:30 |
| 知识图谱压缩与书籍精炼缓存 | `scripts/kmm_cli.py gbrain-compact` / `scripts/book_cache_manager.py` | 每周 / 按需 |

### Skill 链路

```
knowledge-intake-collector
  → knowledge-carrier-extraction
    → knowledge-refinery-graph-ingest
      → 笔记成品 + gbrain 节点 + 云盘双向同步

knowledge-discovery（自动化）
  → OneDrive 扫描 → 本地匹配 → gbrain 自动录入
```

---

## API 接口

### knowledge_collector

| 函数 | 功能 |
|------|------|
| `ingest_link(url_or_path, ...)` | 统一全模态采集、引用展开、延伸、配图 VLM、双文件归档与可选云同步 |
| `read_note(note_path, *, category, topic, ...)` | 在 `KMM_NOTES_DIR` 白名单内回读笔记并可选校验云端（MCP `kmm_read_note`） |
| `collect_web(url)` | 采集网页内容并入库 |
| `collect_video(url)` | 采集视频内容（OCR+ASR） |
| `collect_article(source, keyword)` | 采集文章内容 |
| `generate_note(material, template)` | 生成结构化笔记 |

### notes_rag

| 函数 | 功能 |
|------|------|
| `create_note(title, content, domain)` | 创建笔记 |
| `search_notes(query, domains)` | 跨域检索（三层召回） |
| `sync_notes_to_cloud()` | 同步笔记到云盘 |

### cloud_sync

| 函数 | 功能 |
|------|------|
| `list_cloud_drives()` | 列出已配置云盘 |
| `sync_to_cloud(local, remote)` | 本地→云盘 |
| `sync_from_cloud(remote, local)` | 云盘→本地 |

### knowledge_augmentation

| 函数 | 功能 |
|------|------|
| `augmented_search(query, domain)` | 本地优先 + AnySearch 回落 |
| `augmented_search.list_domains()` | 查询 AnySearch 全部垂直领域 |
| `AnySearchClient.extract_detail(url)` | 提取结构化网页/Reddit 内容（返回 `{url, title, content}`） |
| `AnySearchClient.extract(url)` | 提取清洗后的纯 Markdown 正文 |

### 7. HTTP + MCP 多端共享服务 (v0.5.2)

```bash
# 启动带 Bearer Token 鉴权的统一后端服务
export KMM_TAXONOMY_FILE=/path/to/taxonomy.yaml
export KMM_ALLOWED_REMOTE_PREFIXES="onedrive:MyVault/Notes"
export KMM_SERVICE_TOKEN_FILE=/path/to/bearer.key
python3 src/http_service.py

# 沙箱 Agent 侧通过零依赖 MCP stdio 代理接入
KMM_SERVICE_URL=http://127.0.0.1:18860 KMM_SERVICE_TOKEN_FILE=/path/to/bearer.key \
  python3 scripts/kmm_mcp_proxy.py
```

**已暴露 14 个标准 MCP 工具（`src/mcp_server.py`）：**
- 采集与回读：`kmm_ingest_link`、`kmm_read_note`、`kmm_collect_web`、`kmm_collect_video`、`kmm_collect_article`、`kmm_collect_document`
- 检索与延伸：`kmm_search`、`kmm_expand_citations`、`kmm_analyze`
- 笔记、分类与云盘：`kmm_create_note`、`kmm_list_categories`、`kmm_list_drives`、`kmm_sync_notes`、`kmm_health`

### 8. 常用环境变量参考

| 环境变量 | 说明 |
|----------|------|
| `KMM_TAXONOMY_FILE` / `KMM_CATEGORIES` | 封闭式分类白名单配置 |
| `KMM_ALLOWED_REMOTE_PREFIXES` / `KMM_SYNC_REMOTE` | 云盘同步白名单前缀与默认目标 |
| `KMM_ALLOWED_LOCAL_ROOTS` | HTTP 服务模式下允许读取本地文档的根目录白名单 |
| `KMM_EXTRACT_CACHE_TTL` | 管线 URL 抽取结果的内存有界 TTL 缓存秒数 |
| `KMM_MAX_HEAVY_JOBS` | 视频 ASR / 文档解析等重任务的并发信号量上限（默认 `2`） |
| `KMM_ASYNC_SYNC` | 设为 `1` 时 `ingest_link` 写盘后异步后台执行云同步，不阻塞请求返回 |
| `KMM_BROKER_URL` / `KMM_BROKER_API_KEY_ENV` / `KMM_MODEL_SELECTION_FILE` | 多模型 Broker 基址、密钥变量名与活跃模型选择 JSON 文件 |
| `KMM_VISION_URL` / `KMM_VISION_MODEL` / `KMM_VISION_FALLBACK_URL` / `KMM_VISION_FALLBACK_MODEL` | 批量 VLM 读图主备接口与模型名（单次请求最多 6 张图） |
| `KMM_RCLONE_TRANSFERS` / `KMM_RCLONE_CHECKERS` | `rclone copy` 并发传输与校验线程数（默认 `6` / `8`） |
| `KMM_WEB_BUDGET_SECONDS` | 网页采集单 URL 总预算秒数（默认 `60`，配合 `XAdapter` 代理重试与直连回退） |
| `KMM_PROXY_TIMEOUT` | MCP stdio 代理等待后端 HTTP 请求超时秒数（默认 `360`） |
| `KMM_SEARCH_TIMEOUT` | 三层检索并发聚合外层总超时预算秒数（默认 `8`） |
| `KMM_LLM_FALLBACK_PROVIDER` / `KMM_LLM_FALLBACK_BASE_URL` / `KMM_LLM_FALLBACK_MODEL` / `KMM_LLM_FALLBACK_API_KEY` | 备用 LLM 故障转移通道（含按端点 60s 熔断器） |
| `KMM_LLM_FALLBACKS` | 多模型有序故障转移 JSON 列表（支持 `openai-responses` SSE、`disable_thinking`、`json_mode`、`timeout`） |
| `KMM_LLM_DISABLE_THINKING` / `KMM_LLM_JSON_MODE` | 显式开启非推理模式（SenseNova 自动启用）与结构化 JSON 输出模式（DeepSeek 自动启用） |
| `KMM_SERVICE_TOKEN` / `KMM_SERVICE_TOKEN_FILE` | `http_service.py` Bearer 鉴权密钥（fail-closed） |
| `KMM_VIDEO_PROXY` / `KMM_CN_VIDEO_PROXY` | 海外视频（YouTube/TikTok）与国内视频（B站/抖音/快手，默认直连）分流代理 |
| `KMM_REDDIT_PROXY` | Reddit 专用代理（未设置时部分路径可复用 `KMM_VIDEO_PROXY`） |
| `ANYSEARCH_API_KEY` | 启用 AnySearch 垂直检索与无 Cookie 网页/Reddit 实时提取 |
| `KMM_ZHIHU_COOKIE_FILE` / `KMM_KUAISHOU_COOKIES_FILE` / `KMM_DOUYIN_COOKIES_FILE` / `KMM_TIKTOK_COOKIES_FILE` / `KMM_BILIBILI_COOKIES_FILE` / `KMM_YOUTUBE_COOKIES_FILE` / `KMM_REDDIT_COOKIE_FILE` | 按平台可选的外部 Cookie 文件路径（仓库外存放） |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` | 可选 Reddit OAuth2 凭据（留空即可走无 Cookie 模式） |
| `KMM_DISABLE_JINA_READER` | 设为 `1` 时禁用 `r.jina.ai` 远程回落 |

---

## 更新日志

### 2026-12-22 (v0.5.2 可靠性热修复：kmm_read_note 与 X 代理容错)

- **`kmm_read_note` 修复与查重免熔断 (`pipeline.py` + `mcp_server.py`)**：补齐 `resolve_obsidian_note_path` 导入修复按 `category`/`topic` 回读时的 `NameError`，正常响应新增 `"exists": True`；MCP 包装层 `_handle_read_note` 仅捕获 `FileNotFoundError` 返回 `{"ok": False, "exists": False, "error": ...}`（`isError=False`），避免查重不存在的笔记误触客户端熔断（越权或非法参数仍保持 `isError=True`）。
- **`XAdapter` 代理重试/直连回退与网页预算收敛 (`channels/x.py` + `web.py`)**：新增 `_fetch_x_json`（`12s` 首试 → `10s` 新连接重试 → 环境代理开启时 `10s` `proxy=""` 直连回退），将默认 `KMM_WEB_BUDGET_SECONDS` 由 `45s` 提升至 `60s`，并在失败异常同时保留 `http_err` 与 `attempts`；通过 `162` 项测试、安全扫描与 `plugin.yaml` / `install.sh` / 文档版本对齐。

### 2026-12-22 (v0.5.1 / v0.5.0 双文件图文笔记本、批量 VLM 读图与自适应多模型调度)

- **双文件结构与本地配图归档**：将精炼学习笔记（`<Topic>/<Topic>.md`）与带图完整原文存档（`<Topic>/source.md` + `<Topic>/assets/img_XX.ext`）解耦，`notes_rag` 与 `knowledge_discovery` 自动忽略 `source.md` 防污染，`finalize_assets_dir` 自动清理复采孤儿图并统一写盘为 `0644`。
- **全渠道配图保留与智能 VLM 读图**：打通 X Draft.js `MEDIA`/`media_entities`、公众号、知乎、掘金、CSDN、GitHub README 相对图床、小红书与通用 HTML 的行内图片保留及视频关键帧入库；通过帧亮度/对比度过滤暗帧 + 上下文关键词评分筛选最多 6 张核心图表做单次批量 VLM 解析与表格还原（含 RapidOCR 兜底）。
- **自适应多模型路由与性能提升**：支持按任务复杂度、`model_profile`（`auto`/`deep`/`fast`）、外部 `KMM_MODEL_SELECTION_FILE` 与可选 `model` 动态路由并暴露 `model_fallback_from`；修复无 `charset` 的 SSE `text/event-stream` UTF-8 乱码，并将图片下载+VLM 与引用/精简分析并发执行（搭配 `rclone` 并发传输、`timings` 统计及 `360s` 代理超时），新增 `kmm_read_note` 共 14 个 MCP 工具；更新 `plugin.yaml`、`install.sh` 与全套文档。

### 2026-12-22 (v0.4.1 多模型高可用、中文 FTS5 双字索引与缓存/连接收敛)

- **多模型 LLM 故障转移与防卡死 (`llm_analyzer.py`)**：支持按序配置主模型 + `KMM_LLM_FALLBACK_*` + `KMM_LLM_FALLBACKS` JSON 链（已适配标准 `chat/completions` 与 `openai-responses` SSE 流式协议），自带按端点 60 秒熔断器（`KMM_LLM_CIRCUIT_SECONDS`）、DeepSeek 自动启用 `json_mode`、SenseNova 自动注入 `thinking: {"type": "disabled"}`、响应 JSON 边界切片提取，以及 Map 分片全败立即中止跳过冗余 Reduce 请求。
- **中文 2-gram FTS5 增量索引 (`notes_rag/index.py` + `notes_rag/__init__.py`)**：在保留 `unicode61` 分词前提下为 `docs_fts` 标题/分类/正文与查询增加中文双字切分（`v2_cjk_bigram` 表结构版本自动迁移重建，兼容既有 `book_fts`/`state.db` 精确匹配），消除纯中文查询退化全表 `LIKE` 的瓶颈；`NotesRAGManager.search` 新增 `KMM_SEARCH_TIMEOUT` 外层并发超时收敛。
- **无负缓存与单飞防重 (`pipeline.py` + 连接池收敛)**：禁止将失败视频/空内容写入 `_EXTRACT_CACHE`，命中与入库统一使用 `copy.deepcopy` 隔离可变嵌套结构，加入同键单飞合并与 `KMM_MAX_HEAVY_JOBS`（默认 `2`）重任务并发护栏；`_search_tavily` 与 YouTube oEmbed 并入 `_http.py` 共享连接池，对齐 `README` 与二级运维文档旧脚本引用。

### 2026-12-22 (v0.4.0 性能架构、安全加固与代码精简重构)

- **性能与增量检索重构**：新增 `src/notes_rag/index.py`（SQLite WAL + FTS5 外置 `.kmm_fts.sqlite3`，置于 `notes_root` 上级目录以免触发云同步），搭配写后即时失效与 `contextlib.closing` 连接释放；在 200 条合成笔记基准下，FTS5 热检索均值 `1.219 ms`（对比朴素扫描 `2.381 ms`），命中 `KMM_EXTRACT_CACHE_TTL` 有界缓存后入库耗时由 `54.84 ms` 降至 `1.39 ms`（`39.3x` 提速）。并完成 `ThreadPoolExecutor` 并发合成、`requests.Session` 连接池、`mtime` 分类/Cookie 缓存、`rclone` 探测缓存与 30s 侧车熔断器。
- **全链路安全与边界修复**：统一 `validate_public_url` SSRF 校验（覆盖手工 7 跳重定向并兼容代理环境变量）、HTTP 本地路径白名单隔离（`KMM_ALLOWED_LOCAL_ROOTS`）、`http_service.py` fail-closed Bearer 鉴权、`domains` 路径穿越检查、`os.replace` 原子写盘 + Obsidian 重名防冲突、Windows 保留文件名后缀与 NFC 规范化、Whisper/OAuth 线程锁、HTTP 流式字节上限、DuckDuckGo 跳转解包与 LLM 回落原因落盘（`llm_fallback_reason`）。
- **代码收敛至 `-48.7%` LOC**：删除 13 个冗余/僵死脚本与模块，`src/` + `scripts/` 收敛至 `6,678` 行 Python 代码（52 个 `.py` 文件，原 `13,008` 行 / 67 个文件），并将 10 个独立运维工具收敛为统一入口 `scripts/kmm_cli.py`；隔离环境全量测试 `141 passed`、端到端冒烟 `ok: true`、`sensitive_scan.py` 全量通过。

### 2026-12-22 (v0.3.x 多渠道与知识视频增强)

- **10 大网页与社媒渠道适配器**：新增 `x.py`（FxTwitter/VxTwitter + Draft.js X 长文渲染与外链解析）、`github.py`（Raw/HTML 免限流优先）、`zhihu.py`、`juejin.py`、`arxiv.py`，并将 `reddit.py`、`hackernews.py`、`wechat.py`、`csdn.py`、`xiaohongshu.py` 统一迁移至支持 `socks5h` / `NO_PROXY` / `curl_cffi` TLS 指纹模拟的共享传输层。
- **知乎官方 API & 抖音/快手深度适配**：`zhihu.py` 接入专栏/单回答/问题高赞回答 JSON API 及可选 `KMM_ZHIHU_COOKIE_FILE`；`video.py` 新增抖音无 Cookie `iesdouyin.com` Safari iOS H5 `_ROUTER_DATA` 无水印直链音频 ASR、快手 `visionVideoDetail` GraphQL 兜底、`curl_cffi` 流式下载及子进程 `ALL_PROXY`/`all_proxy` 代理覆盖。
- **无 Cookie Reddit 多级采集链路**：`AnySearchClient` 新增 `extract_detail()`（并修复 `extract()` 返回纯 Markdown）；`reddit.py` 优先通过 AnySearch 无 Cookie 提取实时版块与帖子评论（内置 UI/广告清洗与标题规范化），对被删/移除帖子自动穿透回落至 Arctic Shift 直连（`proxy=""` + `/api/comments/tree`）与 PullPush（8s 超时），同时保留可选 OAuth2 与 `KMM_REDDIT_COOKIE_FILE`（`old.reddit.com` HTML）支持。
- **反空壳拦截与 Jina Reader 兜底**：`web.py` 增加 `_is_blocked_or_js_shell` 拦截器与 `r.jina.ai` Markdown 回落（可通过 `KMM_DISABLE_JINA_READER=1` 关闭），拒绝将 JS 未启用提示或反爬验证页错误入库。
- **五平台知识视频采集升级**：`video.py` 支持 YouTube、Bilibili、Douyin、TikTok、Kuaishou 及主流短链跳转，按平台自动分流国内直连与海外代理（`KMM_VIDEO_PROXY` / `KMM_CN_VIDEO_PROXY`），自动探测 `--js-runtimes node` 与可选平台 Cookie 环境变量（`KMM_*_COOKIES_FILE`），并通过 `ffmpeg` PCM 重采样旁路解决部分 `PyAV` 版本下 `faster-whisper` 解码兼容性问题及优先 `local_files_only=True` 离线加载。

### 2026-12-22 (v0.3.0)

- **全模态采集修复与升级**：清理 `video.py` 死代码与 4000 字符截断，新增 `youtube-transcript-api` + `faster-whisper` ASR 降级和代理支持；修复 `scene_detector.py` 临时目录过早清理 Bug 与时间戳对齐，优先使用 RapidOCR。
- **引用链展开与知识延伸**：新增 `citation_expander.py`（提取高价值外链并并行 depth-1 展开）、`knowledge_enricher.py`（本地 `[[wikilinks]]` + Tavily/AnySearch 延伸），`web.py` 改为 `include_links=True` Markdown 输出并接通 Scrapling。
- **封闭式分类与云同步防护**：新增 `taxonomy.py` 与 `configs/taxonomy.example.yaml` 强制规范 `<Category>/<Topic>/<Topic>.md` 输出与 `KMM_ALLOWED_REMOTE_PREFIXES` 远端白名单；修复 `parse_router.py` 集成 Docling 且不缓存失败结果。
- **统一流水线与多端服务**：新增 `pipeline.ingest_link`、`src/http_service.py`、`scripts/kmm_mcp_proxy.py`，将 `mcp_server.py` 扩展至 13 个工具并补齐标准 MCP `initialize` 握手。

### 2026-06-16

- **统一公开基线**：本地、GitHub、服务器仓库收敛到同一公开 KMM 代码树
- **MarkItDown 文档采集**：公开仓库内置统一文档转换能力
- **知识管理模块**：自动发现 + 三层召回 + 双向云同步
- **视频采集扩展**：douyin_batch_transcriber + media_transcriber_wrapper
- **10 cron 精简体系**：34→10，凌晨维护母脚本统管所有维护任务
- **知识精炼自动触发**：`book_cache_manager` 下载后自动走精炼管线

### 2026-06-07

- **知识增广模块**：AnySearch 垂直搜索集成，本地笔记优先+全网回落
- 新增 `src/knowledge_augmentation/` 目录

### 2026-06-06

- **方法论蒸馏管线**：cron 每日自动从 Horizon trending 知识蒸馏
- **4 个外部工具集成**：PaddleOCR / Trivy / Spec-Kit / Copilot-SDK

### 2026-06-05

- **知识精炼管线**：book_cache_manager 缓存后自动分析提取结构化知识

### 2026-06-04

- 初始发布 — 知识采集、笔记 RAG、云盘同步全链路
- 30+ 采集分析工具全景
- rclone 12+ 云盘驱动统一接口

---

## 许可证

MIT License © 2026

---

## 相关项目

- **[hermes-memory-installer](https://github.com/mage0535/hermes-memory-installer)** — 记忆体底座。gbrain + Hindsight + 三层召回。agent-agnostic 外挂记忆系统，负责「记住」。KMM 在其上扩展知识能力。
- [hermes-agent](https://github.com/nousresearch/hermes-agent) — Hermes Agent 框架
- [gbrain](https://github.com/nousresearch/gbrain) — 知识图谱引擎
- [book-to-skill](https://github.com/virgiliojr94/book-to-skill) — 知识结构化理念（借鉴来源）
