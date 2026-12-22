# 知识采集管线 — 全工具清单 (v0.5.2)

## 总览

本插件集成了 KMM 公开运行时中的全模态采集、图文归档与 VLM 图表解析、自适应多模型深度笔记编译、引用展开与安全云同步工具链。

**最新更新 (2026-12-22, v0.5.2 可靠性热修复 & v0.5.1/v0.5.0 双文件图文与多模型调度)：**
- **`v0.5.2` 代理容错与查重免熔断 (`channels/x.py` / `web.py` / `pipeline.py` / `mcp_server.py`)**：`XAdapter` 新增 `_fetch_x_json`（`12s` 首试 → `10s` 新连接重试 → 环境代理开启时 `10s` `proxy=""` 直连回退），默认 `KMM_WEB_BUDGET_SECONDS` 提升至 `60s` 并保留 `http_err + attempts` 完整诊断；修复 `read_note(category, topic)` 缺 `resolve_obsidian_note_path` 导入问题，且 `kmm_read_note` 在笔记不存在时返回非错误 JSON（`ok: false, exists: false`）防止误触 MCP 熔断。
- **双文件分离归档与配图本地化 (`note_generator.py` / `media_assets.py` / `pipeline.py`)**：主笔记 `<分类>/<主题名>/<主题名>.md` 专注精炼知识结构与扩展，完整带图原文入库 `source.md` 并通过 `[[source|...]]` 互链；`assets/img_XX.ext` 自动下载去重并清理重采孤儿文件（`0644` 权限），`notes_rag` 与 `knowledge_discovery` 自动排除 `source.md`。
- **智能 VLM 选图 + 全渠道配图保留**：过滤纯黑/低对比度视频暗帧并按邻近关键词加权挑选最多 6 张图表做单次批量 VLM 提取（含 RapidOCR 兜底）；覆盖 X Draft.js `MEDIA`/`media_entities`、公众号、知乎、掘金、CSDN、GitHub README 相对路径、小红书、通用 HTML 与视频关键帧。
- **自适应多模型路由与并发性能**：基于任务阶段、`model_profile`（`auto`/`deep`/`fast`）、`KMM_MODEL_SELECTION_FILE` 与可选 `model` 在多提供商之间动态切换与 60s 熔断容灾；修复 `text/event-stream` UTF-8 字节解码，支持媒体下载+VLM 与预分析并发、`rclone --transfers/--checkers` 与 `timings` 遥测，并扩充 `kmm_read_note`（共 14 个 MCP 工具，`360s` 代理超时）。

**v0.4.1 多模型高可用与中文 2-gram FTS5 延续保留：**
- **多模型故障转移与防卡死 (`llm_analyzer.py`)**：支持有序主备链（`KMM_LLM_*` → `KMM_LLM_FALLBACK_*` → `KMM_LLM_FALLBACKS`，同时兼容标准 Chat Completions 与 `openai-responses` SSE），内置按端点 60s 熔断器、DeepSeek 自动 `json_mode`、SenseNova 自动 `thinking: {"type": "disabled"}`、Map 全败跳过 Reduce 与 JSON 边界切片提取。
- **中文 2-gram FTS5 + 召回超时收敛 (`notes_rag`)**：`docs_fts` 支持中文双字切分索引与自动 `v2_cjk_bigram` 表迁移（2 字及多字中文直走 FTS5，不回落全表 `LIKE`），`NotesRAGManager.search` 新增 `KMM_SEARCH_TIMEOUT` 外层并发预算。
- **无负缓存与并发护栏 (`pipeline.py`)**：失败视频与空正文不再写入 `_EXTRACT_CACHE`，命中/入库统一深拷贝隔离并支持同键单飞合并，重任务（视频 ASR/文档解析）经 `KMM_MAX_HEAVY_JOBS` 信号量限流，`_search_tavily` 与 YouTube oEmbed 并入共享连接池。

**v0.4.0 性能架构、安全加固与代码收敛延续保留：**
- **外置 WAL+FTS5 增量索引与并发管线**：新增 `src/notes_rag/index.py`（`.kmm_fts.sqlite3` 置于 `notes_root` 上级目录，不与云同步冲突），200 条合成笔记基准测试中热检索均值降至 `1.219 ms`（对比朴素扫描 `2.381 ms`），命中 `KMM_EXTRACT_CACHE_TTL` URL 抽取缓存后入库耗自由 `54.84 ms` 降至 `1.39 ms`（`39.3x`）；配合 `ThreadPoolExecutor` 并发合成（引用展开 + 分析 + 延伸）、`requests.Session` 连接池、`mtime` 缓存与 30s 侧车熔断器。
- **SSRF / 路径隔离 / 原子写入加固**：`validate_public_url` + 7 跳手工重定向 SSRF 校验、HTTP 上下文 `KMM_ALLOWED_LOCAL_ROOTS` 本地读盘白名单、`http_service.py` fail-closed Bearer 鉴权、`domains` 目录穿越拦截、`os.replace` 原子写盘与 Obsidian 重名防冲突、Windows 保留名后缀、`contextlib.closing` SQLite 连接释放与 `llm_fallback_reason` 记录。
- **代码收敛至 `-48.7%` LOC**：`src/` + `scripts/` 从 `13,008` 行（67 个 `.py` 文件）收敛至 `6,678` 行（52 个 `.py` 文件），10 个独立运维/检索/解析脚本统一收口至 `scripts/kmm_cli.py`。

**v0.3.x 多渠道增强延续保留：**
- 扩展至 **10 个专用渠道适配器**（`x` 含 X 长文、`github` Raw/HTML、`zhihu` 专栏/回答/问题高赞回答官方 JSON API + 可选 `KMM_ZHIHU_COOKIE_FILE`、`juejin`、`arxiv`、`reddit` 无 Cookie `AnySearchClient.extract_detail()` 实时提取并清洗 UI/广告 + 已删帖穿透回落 Arctic Shift 直连 `/api/comments/tree` 与 PullPush 8s 兜底 + 可选 OAuth2/`KMM_REDDIT_COOKIE_FILE` + `old.reddit.com` HTML、`hackernews`、`wechat`、`csdn`、`xiaohongshu`），统一底层 HTTP 传输（支持 `socks5h`、`NO_PROXY`、`KMM_REDDIT_PROXY` 与 `curl_cffi` TLS 指纹模拟）
- `web.py` 增加反空壳/人机验证页拦截器（`_is_blocked_or_js_shell`）与 `r.jina.ai` Markdown 兜底（支持 `KMM_DISABLE_JINA_READER=1` 关闭）
- `video.py` 支持 **YouTube / B站 / 抖音 / TikTok / 快手** 五平台与短链自动解析、国内直连 vs 海外视频代理分流（`KMM_VIDEO_PROXY` / `KMM_CN_VIDEO_PROXY`，子进程同步覆盖 `ALL_PROXY`/`all_proxy`）、自动附加 `--js-runtimes node`、按平台加载可选 Cookie 文件环境变量（`KMM_*_COOKIES_FILE`）、抖音无 Cookie H5 移动端分享页（`iesdouyin.com` + Safari iOS TLS 模拟 + `_ROUTER_DATA` 无水印 `playwm -> play` 直链）、快手 `visionVideoDetail` GraphQL 兜底、`curl_cffi` 流式媒体下载，以及直链音频 `ffmpeg` 16kHz PCM 重采样转 `faster-whisper` 离线优先 ASR
- 新增 `pipeline.ingest_link` 一键全模态采集 → depth-1 引用链展开 → 本地/联网知识延伸 → 封闭式分类归档流水线（`KMM_SYNC_REMOTE` 支持写完即同步）
- 新增 `taxonomy.py` + `configs/taxonomy.example.yaml` 路径与分类白名单护栏
- 视频模块移除 4000 字符截断与死代码，新增 `youtube-transcript-api` + `faster-whisper` ASR 与代理支持，修复 `scene_detector` 临时目录生命周期并优先集成 RapidOCR
- 网页采集开启 `trafilatura` `include_links=True` Markdown 保留外链并接通 Scrapling；文档路由优先 `docling`
- 新增 `http_service.py`（Bearer 鉴权）+ `kmm_mcp_proxy.py` + 13 个 MCP 工具（完整握手）

## 1. 网页采集（9 种引擎）

| # | 工具 | 类型 | 能力等级 | 适用场景 |
|---|------|------|----------|----------|
| 1 | **Scrapling** | MCP | ⭐⭐⭐⭐⭐ | 反检测采集，Cloudflare绕过，3种模式(stealthy/dynamic/http) |
| 2 | **Chrome DevTools** | MCP | ⭐⭐⭐⭐⭐ | 完整浏览器自动化，JS执行，网络分析，性能追踪 |
| 3 | **GStack Browser** | 内置 | ⭐⭐⭐⭐⭐ | Hermes内置浏览器，截图+视觉分析+AI驱动交互 |
| 4 | **knowledge_fetch_router** | 脚本 | ⭐⭐⭐⭐ | 智能路由：trafilatura→readability→Crawl4AI→YouTube字幕 |
| 5 | **knowledge_site_crawler** | 脚本 | ⭐⭐⭐⭐ | Crawlee 同域名批量爬虫 |
| 6 | **obscura_fetch_bridge** | 桥接 | ⭐⭐⭐ | 动态网页Markdown提取 |
| 7 | **opensquilla_bridge** | 桥接 | ⭐⭐⭐ | 低Token轻量侧车采集 |
| 8 | **web_extract** | 内置 | ⭐⭐ | 纯HTTP内容提取（最简单的页面首选） |
| 9 | **ripgrep_kb_scan** | 脚本 | ⭐⭐ | 知识库预筛去重 |

**采集策略（自动降级）：**

```
简单页面 → web_extract → knowledge_fetch_router → scrapling_http
动态页面 → scrapling_dynamic → chrome_devtools → gstack_browser
反爬页面 → scrapling_stealthy → chrome_devtools
批量采集 → knowledge_site_crawler → scrapling_bulk
```

## 2. 视频采集（12 种引擎/工具）

| # | 工具 | 类型 | 能力等级 | 适用场景 |
|---|------|------|----------|----------|
| 1 | **douyin_video_intake** | 脚本 | ⭐⭐⭐⭐⭐ | 抖音视频元数据+字幕+ASR |
| 2 | **douyin_batch_transcriber** | 脚本 | ⭐⭐⭐⭐⭐ | 抖音批量转录，多视频并发ASR |
| 3 | **social_video_intake** | 脚本 | ⭐⭐⭐⭐⭐ | 通用社交视频统一入口 |
| 4 | **universal-video-analyzer** | 技能 | ⭐⭐⭐⭐⭐ | 多语言OCR/人脸/质量/BGM/情感分析 |
| 5 | **media_transcriber_wrapper** | 脚本 | ⭐⭐⭐⭐ | 通用媒体转录包装器（音频+视频） |
| 6 | **yt-dlp** | CLI | ⭐⭐⭐⭐ | 视频/音频下载（YouTube/抖音/B站等数千网站） |
| 7 | **Whisper ASR** | 引擎 | ⭐⭐⭐⭐ | 99+语言语音转文字 |
| 8 | **EasyOCR** | 引擎 | ⭐⭐⭐ | 视频关键帧画面文字提取 |
| 9 | **FFmpeg** | CLI | ⭐⭐⭐ | 视频切分/截图/转码/音频提取 |
| 10 | **Tesseract OCR** | CLI | ⭐⭐⭐ | 开源OCR（中文chi_sim） |
| 11 | **youtube-analytics** | 技能 | ⭐⭐⭐⭐ | YouTube 频道/视频数据分析 |
| 12 | **douyin-hot** | 技能 | ⭐⭐⭐ | 抖音热榜/热搜采集 |

## 3. 文章/内容采集（10+ 来源）

| # | 来源 | 工具 | 能力等级 |
|---|------|------|----------|
| 1 | **微信公众号** | wechat-article-fetcher | ⭐⭐⭐⭐⭐ |
| 2 | **微信搜一搜** | wechat-article-search | ⭐⭐⭐⭐ |
| 3 | **微信图文摄入** | wechat_text_intake.py | ⭐⭐⭐⭐ |
| 4 | **微博** | weibo-skill | ⭐⭐⭐⭐⭐ |
| 5 | **新闻聚合** | newsnow-aggregation | ⭐⭐⭐⭐ |
| 6 | **科技新闻** | tech-news | ⭐⭐⭐⭐ |
| 7 | **AI 中文日报** | ai-news-zh | ⭐⭐⭐⭐ |
| 8 | **RSS/博客** | blogwatcher | ⭐⭐⭐ |
| 9 | **GitHub 热门** | github_trending_collector.py | ⭐⭐⭐ |
| 10 | **通用网络文档** | network_doc_intake.py | ⭐⭐⭐⭐ |

## 4. 文档/OCR（10 种）

| # | 工具 | 能力等级 | 说明 |
|---|------|----------|------|
| 1 | **MarkItDown** | ⭐⭐⭐⭐⭐ | 公开仓库内置统一文档转换：PDF / Office / HTML / CSV / JSON / XML / 图片 / 邮件 |
| 2 | **SenseNova PDF分析** | ⭐⭐⭐⭐⭐ | 文字型/扫描型 PDF 全量提取，表格+图表+多页 |
| 3 | **SenseNova PPT分析** | ⭐⭐⭐⭐⭐ | 全Slide文本/表格/图表/嵌入图片提取 |
| 4 | **SenseNova Word分析** | ⭐⭐⭐⭐⭐ | 正文/表格/高亮/格式/多文档对比 |
| 5 | **umi_ocr_bridge** | ⭐⭐⭐⭐ | 中文OCR增强桥接 |
| 6 | **doc_parse_router** | ⭐⭐⭐⭐ | 多格式文档解析路由（PDF/HTML/MD/Office） |
| 7 | **Magic-PDF** | ⭐⭐⭐⭐ | PDF 转 Markdown |
| 8 | **MinerU** | ⭐⭐⭐⭐ | 文档内容提取 |
| 9 | **PaddleOCR** | ⭐⭐⭐⭐ | 百度开源OCR引擎（中英文+表格识别） |
| 10 | **book_cache_manager** | ⭐⭐⭐⭐ | 710+本书索引+按需缓存分析+自动精炼触发 |

**公开仓库内置文档采集：**

```bash
python3 -m knowledge_collector.document report.pdf
python3 -m knowledge_collector.document --batch ./docs/ --progress
```

**SenseNova 文档引擎使用：**

```bash
# PDF 分析
python3 $AGENT_HOME/scripts/sensenova_dispatcher.py pdf <file.pdf>

# PPT 分析  
python3 $AGENT_HOME/scripts/sensenova_dispatcher.py ppt <file.pptx>

# Word 分析
python3 $AGENT_HOME/scripts/sensenova_dispatcher.py word <file.docx>
```

## 5. 知识分析（7 种）

| # | 工具 | 能力等级 | 说明 |
|---|------|----------|------|
| 1 | **web_search** | ⭐⭐⭐⭐⭐ | 多后端搜索引擎（知识扩展+交叉验证） |
| 2 | **web_extract** | ⭐⭐⭐⭐ | URL内容验证提取 |
| 3 | **nli_fact_check** | ⭐⭐⭐ | NLI 事实一致性核查 |
| 4 | **comment_summary** | ⭐⭐⭐ | 评论观点摘要 |
| 5 | **enrich_news** | ⭐⭐⭐ | 新闻背景知识补充 |
| 6 | **keyword_analysis** | ⭐⭐⭐⭐ | 关键词自动提取分析 |
| 7 | **cross_validate** | ⭐⭐⭐⭐⭐ | 多源交叉验证工作流 |

## 6. 笔记生成与入库

| 步骤 | 工具 | 说明 |
|------|------|------|
| 结构化提炼 | LlmKnowledgeAnalyzer / deterministic | 长文 Map-Reduce 分块提炼，无可用密钥时自动回落规则分析 |
| 分类与本地写入 | `taxonomy` + `NoteGenerator` | 封闭式白名单 `<Category>/<Topic>/<Topic>.md` |
| 知识图谱 | gbrain MCP / CLI | `gbrain_put_page` + `add_link` + `add_tag` |
| 云盘同步 | `rclone` + 白名单守卫 | `KMM_ALLOWED_REMOTE_PREFIXES` 校验 + `--update` 增量同步 |

## 7. 知识精炼（book→skill）

从原始文档中提取结构化知识，输出为可加载的 Hermes Skill + KMM 精炼笔记。

| # | 工具 | 能力等级 | 说明 |
|---|------|----------|------|
| 1 | **book_to_skill 管线** | ⭐⭐⭐⭐⭐ | PDF/EPUB → 结构化输出（glossary + patterns + cheatsheet + 章节索引） |
| 2 | **pdfplumber 引擎** | ⭐⭐⭐⭐ | 表格保留提取（技术书首选） |
| 3 | **pdftotext 引擎** | ⭐⭐⭐⭐ | 快速文本提取（极速，适合纯文字书） |
| 4 | **双引擎降级链** | ⭐⭐⭐⭐ | pdfplumber → pdftotext → pdfminer 自动降级 |
| 5 | **章节自动分割** | ⭐⭐⭐⭐ | 章节标题识别 + 页分割 + 字符分割三层策略 |
| 6 | **自动触发管线** | ⭐⭐⭐⭐⭐ | `book_cache_manager.py cache` 完成后自动触发精炼 |

**输出架构：**

```
采集（原始 PDF）  →  提取（双引擎）  →  分析（章节分割）
                                          ↓
                              ┌─────────────────────┐
                              │ Hermes Skill         │  →  按需加载章节
                              │ KMM 精炼笔记          │  →  glossary + patterns + cheatsheet
                              └─────────────────────┘
```

**使用方式：**

```bash
# 完整管线（推荐）
python3 $AGENT_HOME/scripts/book_to_skill.py all <file.pdf> --name <slug>

# 自动触发：通过 book_cache_manager 下载后自动精炼
python3 $AGENT_HOME/scripts/book_cache_manager.py cache <book.pdf>
# → 自动触发 book_to_skill.py all → Skill + KMM笔记
```

**借鉴来源：** [virgiliojr94/book-to-skill](https://github.com/virgiliojr94/book-to-skill) — 编译时知识结构化理念。

## 8. 知识图谱（gbrain 集成）

| 操作 | MCP 工具 | 说明 |
|------|----------|------|
| 创建页面 | gbrain_put_page | 写入Markdown+YAML frontmatter |
| 搜索 | gbrain_query | 向量+关键词混合检索 |
| 链接 | gbrain_add_link | 页面间建立关联 |
| 标签 | gbrain_add_tag / remove_tag | 页面分类标签 |
| 时间线 | gbrain_add_timeline_entry | 记录事件时间线 |
| 图遍历 | gbrain_traverse_graph | 关联关系探索 |
| 文件上传 | gbrain_file_upload | 附件存储 |
| CLI搜索 | `gbrain search` | 全文关键词搜索（秒级） |
| 批量链接 | `kmm_cli.py gbrain-orphans` | 基于共享标签批量链接孤页 |

## 9. 知识管理（统一 CLI 收口）

| 工具 | 能力等级 | 说明 |
|------|----------|------|
| **kmm_cli.py** | ⭐⭐⭐⭐⭐ | 统一收口 `recall`/`parse`/`analyze`/`fetch`/`book-index`/`gbrain-orphans`/`gbrain-compact`/`distill`/`shadow-compare`/`gray-validate` |
| **knowledge_discovery.py** | ⭐⭐⭐⭐⭐ | 扫描本地近 N 天笔记并可录入 gbrain |
| **onedrive_bidirectional_sync.sh** | ⭐⭐⭐⭐⭐ | OneDrive双向增量同步（每4小时） |
| **nightly_maintenance.py** | ⭐⭐⭐⭐⭐ | 凌晨维护母脚本（含知识发现、双向同步与 `kmm_cli recall`） |

**召回链路：**

```
用户查询
  → L1a: 外置 WAL+FTS5 本地笔记索引（`.kmm_fts.sqlite3`，毫秒级）
  → L1b: state.db 会话 FTS5
  → L2: Hindsight 语义向量（带 30s 熔断器）
  → L3: gbrain 关键词搜索（带 30s 熔断器）
  → 合并 + 重排
```

**知识发现链路：**

```
每周日 04:00（nightly_maintenance.py）
  → 扫描本地 $AGENT_HOME/knowledge/notes/
  → 发现7天内新笔记
  → 自动提取摘要 → gbrain_put_page → 标注 auto-discovered
```

## 10. 采集编排

采集不是孤立的——它与记忆体、知识图谱、笔记、云盘形成闭环：

```
采集 → 处理 → 笔记 → gbrain → 云盘双向同步
  │                                    │
  └──────── 下次采集先去重 ──────────┘
```

### 定时调度

| 调度 | 模块 | 频率 |
|------|------|------|
| GitHub 热门采集 | github_trending_collector.py | 每日 18:00, 21:00 |
| OneDrive 双向同步 | onedrive_bidirectional_sync.sh | 每 4 小时 |
| 凌晨维护(含知识发现) | nightly_maintenance.py | 每日 03:30 |
| 书籍缓存清理 | book_cache_cleanup.sh | 每周日 03:30 |
| 知识图谱孤页修复 | kmm_cli.py gbrain-orphans | 按需 / 定时 |
| 知识图谱压缩 | kmm_cli.py gbrain-compact | 按需 / 每周日 |

### 技能链路

```
knowledge-intake-collector
  → knowledge-carrier-extraction
    → knowledge-refinery-graph-ingest
      → 笔记成品 + gbrain 节点 + 云盘同步

knowledge-discovery（自动化）
  → OneDrive扫描 → 本地匹配 → gbrain录入
```
