# 工具版本参考

KMM v0.3.0 知识采集与精炼管线推荐/验证的工具链版本（核查日期：2026-12-22）。

## 已验证最新版本（2026-12）

| 包 / 工具 | 版本 | 定位 | 说明 |
|---|---|---|---|
| **yt-dlp** | `2026.12.12` | 视频/音频元数据与字幕提取 | 支持代理参数与多平台解析 |
| **youtube-transcript-api** | `1.2.6` | YouTube 免下载字幕前置引擎 | 极速提取，无需下载音视频 |
| **faster-whisper** | `1.2.1` | 无字幕视频语音转录 (ASR) | CPU `int8` 推理，替代原 `openai-whisper` |
| **trafilatura** | `2.4.0` | 网页正文与引用链 Markdown 提取 | `include_links=True, output_format="markdown"` |
| **scrapling** | `0.5.4` | 反爬与动态页面采集 | 自适应/反检测回落引擎 |
| **curl-cffi** | `0.7+` | TLS 指纹模拟 HTTP 与直链流式下载 | 用于多渠道适配器及抖音/快手流式媒体下载 |
| **docling** | `2.159.1` | 复杂 PDF/Office/OCR 解析 | `parse_router` 最高优先级（含扫描件识别） |
| **rapidocr** | `3.10.1` | 视频关键帧与图片轻量 OCR | ONNX Runtime CPU，替代重型 PaddleOCR |
| **markitdown** | `0.1.10` | Office/HTML/文本统一转换 | 轻量通用转换与兜底 |
| **scenedetect** | `0.7.4` | 视频镜头切分 | 用于关键帧抽样与时间轴对齐 |
| **pymupdf** | `2.3` (`fitz`) | 纯文本 PDF 快速兜底提取 | 零重型依赖回落 |
| **mcp** | `2.4.0` | MCP 协议 SDK | 标准 stdio/HTTP 工具服务 |
| **rclone** | `v1.76.1` | 云盘同步引擎 | 配合 `KMM_ALLOWED_REMOTE_PREFIXES` 白名单 |
| **ffmpeg** | `6.1.1+` | 音频抽取与关键帧截图 | 系统 apt 包 |

## 安装与升级

```bash
# 核心 + 扩展依赖
pip install --upgrade yt-dlp youtube-transcript-api trafilatura markitdown[all] mcp curl-cffi

# 全模态与重型解析节点（可选）
pip install --upgrade scrapling docling rapidocr faster-whisper scenedetect pymupdf
```
