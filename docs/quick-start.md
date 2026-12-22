# 快速开始 (v0.3.0)

## 前提

已安装记忆体系统（[Hermes Memory Installer](https://github.com/mage0535/hermes-memory-installer)）时可启用本地 `[[双向链接]]` 与 `gbrain` 图谱检索；未安装时也可独立运行全模态采集、引用展开与 Obsidian 笔记生成。

## 安装

```bash
git clone https://github.com/mage0535/Knowledge-and-Memory-Management.git
cd Knowledge-and-Memory-Management
chmod +x install.sh
export AGENT_HOME="${AGENT_HOME:-$HOME/.hermes}"
# 可选：自定义封闭式分类清单与远端同步目录
export KMM_CATEGORIES="Technology,Society,Art,Music,Finance,Other"
./install.sh
```

## 使用示例

### 1. 一键全模态采集与规范化入库

```bash
python3 -c "
from knowledge_collector import ingest_link
res = ingest_link('https://example.com/article', dry_run=False)
print(res['category'], res['note_path'])
"
```

### 2. 启动共享 HTTP + MCP 服务（供多 Agent 工作台调用）

```bash
export KMM_TAXONOMY_FILE=./configs/taxonomy.example.yaml
export KMM_SERVICE_TOKEN_FILE=/path/to/bearer.key
python3 src/http_service.py
```

### 3. 安全同步到云盘

```bash
export KMM_ALLOWED_REMOTE_PREFIXES="onedrive:Notes"
export KMM_SYNC_REMOTE="onedrive:Notes"
rclone copy "${AGENT_HOME:-$HOME/.hermes}/knowledge/notes/" "$KMM_SYNC_REMOTE" --update --create-empty-src-dirs
```
