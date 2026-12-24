# WeCom Agent

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![MCP Server](https://img.shields.io/badge/MCP-Server-green.svg)](#mcp-与按需自动同步)
[![Agent Skill](https://img.shields.io/badge/Agent%20Skill-Codex-blue.svg)](SKILL.md)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![CI](https://github.com/alexivy/wecom-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/alexivy/wecom-agent/actions/workflows/ci.yml)

[English](README.md) | 中文 | [在线文档](https://wecom-agent.readthedocs.io/en/latest/)

> **本地优先的企业微信（WeCom）聊天记录检索导出、多模态媒体/文档解析与 MCP 工具集** —— 面向企业/个人授权范围内的 macOS 与 Windows 工作流，支持独立最小权限按需自动同步，无需向 AI 客户端授予完全磁盘访问权限。

[能实现什么](#本项目能实现什么) · [核心技术优势](#核心技术优势) · [快速开始](#快速开始本地读取) · [MCP 与按需同步](#mcp-与按需自动同步) · [致谢原仓](#致谢原仓与贡献者) · [开源协议（MITNC-1.0）](#开源协议mitnc-10)

本项目由第三方独立维护，与腾讯无隶属关系。处理企业数据前请确认[授权范围和数据用途](SECURITY.md)。

---

## 本项目能实现什么

WeCom Agent 同时打通企业微信**本地历史数据**与**在线文档协作**两条链路，既可命令行直接使用，也可作为 MCP Server 接入 Codex、Antigravity 等 AI 助手：

| 模块 | 能实现的能力 | 状态 |
|---|---|---|
| **本地聊天检索与分析** | 解密并增量同步企业微信本地数据库（`Info.db` / `Session.db` + WAL）；支持通讯录查询、分页会话/聊天读取、保留完整换行的全文检索、活跃度统计画像、待办、日程与语音转写 | 已可用 |
| **按消息直查媒体与多模态文档解析** | 通过 `wecom_read_media` / `read-media` 按消息 `local_id` 直接定位聊天中的图片、文件、单图图文卡片、语音与转发内嵌图；图片和 PDF 返回本地路径与 `🖼️VISUAL` 标记直供多模态模型查看；Word（`.docx`）按原文档顺序提取正文与表格并自动拆出内嵌图片；Excel（`.xlsx`/`.xls`）输出行数概览、支持 `--full` 并返回本地路径 | 已可用 |
| **离线聊天与媒体导出** | 导出 TXT / Markdown / HTML / JSON / CSV；支持 `--media images\|videos\|all` 选择性媒体导出与 `--single-file` 单文件可播放 HTML；Windows 支持最多 8 层合并转发内嵌图片导出 | 已可用 |
| **AI 助手 MCP 接入** | 将全部本地读取与在线文档/表格能力以标准 MCP 工具暴露，并支持**读取时按需自动同步（3 分钟节流）**，查企微前无需再手工跑同步命令 | 已可用 |
| **在线文档与表格协作（`wecom-cli`）** | 封装企业微信官方 `@wecom/cli`（兼容 `1.1+`），支持在线文档搜索/读写/Markdown 覆写、智能主页目录与单页读取/导入、在线表格与智能表格记录/附件操作，线上写操作强制 `confirmed=True` 确认 | 分模块可用，受企业权限限制 |
| **实时互动** | WecomTeam Bot SDK WebSocket 收消息、回复、推送 | 后续接入 |

---

## 核心技术优势

相比传统一次性解密脚本或上游基础版本，本仓库在**权限最小化隔离、低写放大同步与多模态高保真读取**上做了深度工程优化：

1. **最小权限按需自动同步（AI 客户端零全盘权限 + 3 分钟节流）**
   - 在 macOS 上无需给整个 IDE 或 AI 客户端开启「完全磁盘访问权限（FDA）」：由独立编译签名的极简原生 C 后台应用 `WeComSyncHelper.app`（常驻内存 `< 1 MB`、空闲 `0%` CPU、`LSUIElement=true` 不占 Dock 图标）通过 `launchd` 运行，仅监听当前用户 `0600` 私有 Unix Domain Socket（`~/.cache/wecom-agent/sync.sock`）。
   - 守护进程只识别 `SYNC`、`SYNC FORCE`、`STATUS` 三个固定动词，**绝不接受客户端传入的任何路径或命令参数**，零命令注入面；父进程通过 `posix_spawn` 启动同步脚本，稳定保持 `.app` 级别的 macOS TCC 权限归属。
   - MCP 本地读取前自动检查共享状态文件：3 分钟（默认 `180s`）冷却内客户端快路径 **~0.1 ms** 直接放行；到期后跨多客户端（如 Antigravity + Codex）串行触发一次同步，避免并发撞车；未授权或超时时自动降级读现有快照，不中断查询。
2. **APFS 写时复制（`clonefile`）零额外空间缓存镜像**
   - 同步时自动将企微沙盒内的 `Caches/{Images,Files,Voices,Emotions}` 增量镜像到容器外 `WECOM_CACHE_DIR`，同卷优先使用 macOS APFS `clonefile`（零额外磁盘空间占用），让无全盘权限的 MCP 客户端直接安全读取原图与附件。
3. **SQLite 按页增量刷新快照（大幅降低磁盘写放大）**
   - 首次同步写出完整快照，后续刷新在内存中完成全量解密校验后，通过可写 `sqlite_dbpage` + `sha3` 与 Python SQLite `deserialize` 比对页级差异，在单事务内**仅写入发生变化的 SQLite 页**；同时持久化源库及 WAL 元数据指纹，源库未变化时直接跳过重解密；环境不支持时自动安全回退全量写入，并避免在存在未完成 journal 时执行不安全的整文件替换。
4. **合并 WAL 快照的数据库头页数修正（`dbSize`）**
   - 针对 WAL 提交后主库第 1 页 header 中 `dbSize` 可能落后于实际合并页数的问题，生成独立合并快照时自动同步页数，避免 SQLite 漏读已提交页面。
5. **高保真多模态媒体与图文卡片解析**
   - 支持 macOS 单图图文混排卡片（`content_type = 123`，无论图在前或文在前）的全文检索、正文还原与原图提取。
   - `.docx` 按原文档顺序交错还原正文与表格并自动提取内嵌图片；缓存查找显式区分扫描/权限异常（`cache_scan_incomplete`）与本地未缓存（`resource_not_cached`）。
6. **默认收敛的安全护栏**
   - 私有 `0700`/`0600` 目录与文件权限、线上写操作强制 `confirmed=True` 确认，以及 `WECOM_MCP_MODE=documents-readonly` / `off` 工具暴露面收敛开关。

---

## 快速开始：本地读取

以下示例在 macOS 上查询和导出本地快照。多账号时用 `WECOM_PROFILE` 指定账号；Windows 需用 `WECOM_DATA_DIR` 指定账号目录。

```bash
git clone https://github.com/alexivy/wecom-agent.git
cd wecom-agent
bash setup.sh

PY=.venv/bin/python
$PY decrypt/macos/wecom_local.py stats
$PY decrypt/macos/wecom_local.py contacts 张
$PY decrypt/macos/wecom_local.py search 报价
$PY decrypt/macos/wecom_local.py conversations --limit 100 --offset 0 --json
$PY decrypt/macos/wecom_local.py chat <会话ID> --days 7 --limit 50 --json
$PY decrypt/macos/wecom_local.py read-media <消息local_id>
$PY decrypt/macos/wecom_local.py export <会话ID> --out decrypt/macos/export/chat.html --with-media
$PY decrypt/macos/wecom_local.py export <会话ID> --out chat.html --media all --single-file --media-max-mb 20
$PY decrypt/macos/wecom_local.py members <会话ID>
$PY decrypt/macos/monitor.py --once
```

移动后的解密库与缓存镜像可分别通过 `WECOM_DECRYPTED_DIR`、`WECOM_CACHE_DIR` 指定。更多选择性导出与 Windows 合并转发图片用法详见[本地读取与导出文档](docs/local-reading.md)。

---

## MCP 与按需自动同步

`setup.sh` 会根据锁定的 [requirements.txt](requirements.txt) 创建隔离 `.venv`；本地文档解析可选依赖（`openpyxl`、`pdfplumber`、`pypdf`、`python-docx`、`xlrd`）见 [requirements-documents.txt](requirements-documents.txt)。

### 可用 MCP 工具
- **本地工具**：`wecom_contacts`、`wecom_conversations`、`wecom_members`、`wecom_search`、`wecom_read_chat`、`wecom_export_chat`、`wecom_stats`、`wecom_todo`、`wecom_calendar`、`wecom_media`、`wecom_openfile`、`wecom_read_media`，以及本地缓存文档 fallback 工具 `wecom_local_doc_read_path`、`wecom_local_doc_search`。
- **在线工具**：`wecom_doc_search`、`wecom_doc_read`、`wecom_smartpage_read`、`wecom_sheet_get_range`、`wecom_smartsheet_records` 及需显式 `confirmed=True` 的写入工具。

### 开启 macOS 最小权限按需自动同步（3 分钟节流）

1. 编译安装独立的 `WeComSyncHelper.app` 与 LaunchAgent（加 `--open-settings` 会自动弹出「完全磁盘访问权限」与 Finder 窗口方便直接拖拽）：

```bash
bash decrypt/macos/install_sync_helper.sh --ttl 180 --profile <你的PROFILE_HASH> --open-settings
```

2. 将 Finder 中选中的 `~/Applications/WeComSyncHelper.app` 拖入 **系统设置 → 隐私与安全性 → 完全磁盘访问权限** 并打开开关，然后重启 LaunchAgent：

```bash
launchctl kickstart -k "gui/$(id -u)/local.wecom-agent.sync-helper"
```

3. 在你的 MCP 客户端配置中为 `wecom` 服务补充环境变量（AI 客户端本身无需开启全盘权限）：

```json
{
  "WECOM_PROFILE": "<你的PROFILE_HASH>",
  "WECOM_CACHE_DIR": "~/.cache/wecom-agent/caches",
  "WECOM_AUTO_SYNC_TTL": "180",
  "WECOM_SYNC_SOCKET": "~/.cache/wecom-agent/sync.sock",
  "WECOM_SYNC_STATUS_FILE": "~/.cache/wecom-agent/sync_status.json"
}
```

---

## 在线文档和表格

```bash
npm install -g @wecom/cli
wecom-cli auth init
wecom-cli auth show --status
.venv/bin/python -m online.selfcheck
```

已封装 `online.docs`、`online.local_docs`、`online.sheets`、`online.smartsheets`，自动兼容 `wecom-cli 1.1+`。详见[在线文档表格能力](docs/在线文档表格能力.md)、[MCP 工具](docs/mcp-tools.md)与[CLI 迁移说明](docs/wecom-cli-migration.md)。

---

## 开发验证与目录结构

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q server.py online decrypt tests
```

```text
decrypt/                          本地解密、查询、导出、媒体/文档解析与按需自动同步核心
decrypt/macos/sync_daemon.c       macOS 最小权限原生 Unix Socket 同步守护进程
online/                           官方 WecomTeam CLI 薄封装
server.py                         MCP 薄门面
docs/                             设计说明、状态与排障文档
tests/                            单元测试
```

## 隐私与安全

- MCP 返回值可能进入宿主日志和云端模型，可通过设置 `WECOM_MCP_MODE=documents-readonly` 或 `off` 缩小暴露范围。
- 密钥、解密数据库与聊天导出必须留在版本库外。
- 任何线上写操作执行前均须显式确认对象、内容和影响范围（`confirmed=True`）。

---

## 致谢原仓与贡献者

由衷感谢上游原始仓库 **[freanocank/wecom-agent](https://github.com/freanocank/wecom-agent)** 及其维护者（`tzwkb` / `freanocank`）奠定的本地解密、跨平台聊天查询导出、MCP 门面与官方 `wecom-cli` 在线封装基础；本仓库的全部增强能力均构建在该优秀项目之上。

同时感谢上游社区贡献者：
- [@wdfk-prog](https://github.com/wdfk-prog)：实现 Windows 多层合并转发记录中的图片导出（[PR #4](https://github.com/freanocank/wecom-agent/pull/4)）。

---

## 开源协议（MITNC-1.0）

**本仓库原创部分（包含上游维护者及本 Fork 的全部原创增强）严格采用 [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE) 开源协议。**

- **允许范围**：独立的个人与第三方机构可免费使用、修改、分发本项目的代码与文档。
- **排除条款（NO CLAUDE）**：明确保留针对 **Excluded Parties**（Anthropic, PBC 及其关联方、旗下模型/爬虫/训练与评测管线，包括但不限于 Claude、Claude Code、ClaudeBot 等）的全部权利，并明确声明拒绝其用于文本与数据挖掘、模型训练、评测或蒸馏。完整具有约束力的条款请参阅 [LICENSE](LICENSE)。
- **原 MIT 许可保留**：上游既有代码以及原以 MIT 许可提交的第三方贡献继续保留其[原 MIT 许可条款](THIRD-PARTY-NOTICES.txt)。
