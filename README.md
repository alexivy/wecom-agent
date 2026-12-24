# WeCom Agent

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![MCP Server](https://img.shields.io/badge/MCP-Server-green.svg)](#mcp-and-on-demand-sync)
[![Agent Skill](https://img.shields.io/badge/Agent%20Skill-Codex-blue.svg)](SKILL.md)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![CI](https://github.com/alexivy/wecom-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/alexivy/wecom-agent/actions/workflows/ci.yml)

English | [中文](README_ZH.md) | [Documentation](https://wecom-agent.readthedocs.io/en/latest/)

> **Local-first WeCom (Enterprise WeChat) reader, exporter, multimodal media/document parser, and MCP server** — built for authorized personal/enterprise workflows on macOS and Windows, with least-privilege on-demand sync and zero Full Disk Access required for AI clients.

[What It Does](#what-it-does) · [Technical Advantages](#technical-advantages) · [Quick Start](#quick-start-local-reading) · [MCP & Auto-Sync](#mcp-and-on-demand-sync) · [Acknowledgments](#acknowledgments) · [License (MITNC-1.0)](#license-mitnc-10)

This independent project is unaffiliated with Tencent. Confirm [access and data handling](SECURITY.md) with your organization before use.

---

## What It Does

WeCom Agent gives CLI users and AI assistants structured, read-safe access to authorized WeCom data across both local history and online workspaces:

| Area | Capabilities | Status |
|---|---|---|
| **Local Chat & History** | Decrypt and incrementally sync local WeCom databases (`Info.db` / `Session.db` + WAL); query contacts, paginated conversations, members, full-text search (preserving line breaks), activity stats, todos, calendar, and voice transcription | Available |
| **Direct Media & Document Reading** | Resolve images, files, single-image mixed cards, voice messages, and forwarded images directly by message `local_id` (`wecom_read_media` / `read-media`); surface `🖼️VISUAL` local paths for images/PDFs, parse `.docx` paragraphs + tables in order with extracted embedded images, and read `.xlsx`/`.xls` with row summaries and `--full` mode | Available |
| **Offline Chat & Media Export** | Export chats to TXT, Markdown, HTML, JSON, and CSV; selective `--media images|videos|all` and `--single-file` self-contained HTML; nested forwarded image export on Windows (up to 8 levels) | Available |
| **MCP Server for AI Agents** | Thin MCP facade exposing local read tools and online document/sheet tools to Codex, Antigravity, and other MCP hosts, with optional on-demand sync on read (3-minute cooldown) | Available |
| **Online Workspace (`wecom-cli`)** | Wrap official `@wecom/cli` (1.1+ compatible) for online document search/read/write, smart pages, online sheets, and smart sheets; all online writes require explicit `confirmed=True` | Permission-dependent |
| **Realtime Bot Interaction** | WecomTeam Bot SDK WebSocket receive/reply path | Planned |

---

## Technical Advantages

Compared with basic decrypt scripts or upstream snapshots, this fork focuses on **security isolation, low I/O overhead, and high-fidelity AI/multimodal consumption**:

1. **Least-Privilege On-Demand Sync (No Full Disk Access for AI Clients)**
   - On macOS, instead of granting Full Disk Access (FDA) to your entire IDE or AI agent, a tiny native C background app (`WeComSyncHelper.app`, ~1 MB RAM, 0% idle CPU, `LSUIElement=true`) runs via `launchd` and listens only on a `0600` user-private Unix Domain Socket (`~/.cache/wecom-agent/sync.sock`).
   - The daemon accepts only three fixed verbs (`SYNC`, `SYNC FORCE`, `STATUS`) — **never external paths or command arguments** — eliminating command-injection risk while preserving `.app` TCC attribution via `posix_spawn`.
   - MCP local reads check a shared cooldown window (default **180 seconds / 3 minutes**): within cooldown, the client fast-path returns in **~0.1 ms** without touching the socket; after cooldown, a single serialized sync runs across all MCP hosts (e.g., Codex + Antigravity) and degrades gracefully on timeout or missing permission.
2. **Zero-Extra-Space APFS Copy-on-Write Cache Mirroring (`clonefile`)**
   - During sync, `decrypt/macos/monitor.py` and `sync_helper.py` incrementally mirror WeCom's sandboxed `Caches/{Images,Files,Voices,Emotions}` outside the app container into `WECOM_CACHE_DIR` using macOS APFS `clonefile` (zero extra disk usage on the same volume), allowing unprivileged MCP clients to inspect images and attachments directly.
3. **Page-Level Incremental SQLite Snapshot Refreshes**
   - After the initial snapshot, subsequent refreshes validate the full merged database in memory and commit **only changed SQLite pages** in a single transaction via writable `sqlite_dbpage` + `sha3` and Python SQLite `deserialize`, dramatically reducing disk write amplification on large message databases. Source DB + WAL metadata fingerprinting skips re-decryption altogether when nothing changed, with automatic fallback to full-file replacement when unsupported.
4. **Stale WAL In-Header Page-Count Sync (`dbSize`)**
   - Automatically synchronizes stale page-1 SQLite header database size counts when building standalone merged snapshots from WAL-mode databases so SQLite never misses committed trailing pages.
5. **High-Fidelity Multimodal & Mixed-Card Parsing**
   - Full support for macOS single-image mixed cards (`content_type = 123`) with captions in either order (image-first or text-first) across search, rendering, and media exports.
   - `.docx` parsing preserves exact document order across paragraphs and tables and automatically extracts inline images; cache lookups explicitly distinguish scan/permission failures (`cache_scan_incomplete`) from uncached items (`resource_not_cached`).
6. **Fail-Closed Safety & Exposure Controls**
   - Private `0700`/`0600` output permissions, explicit `confirmed=True` gates on every online write, and `WECOM_MCP_MODE=documents-readonly` or `off` to narrow MCP tool exposure.

---

## Quick Start: Local Reading

The following examples query and export a local snapshot on macOS. Set `WECOM_PROFILE` if you have multiple accounts. Windows requires the selected account directory in `WECOM_DATA_DIR`.

```bash
git clone https://github.com/alexivy/wecom-agent.git
cd wecom-agent
bash setup.sh

PY=.venv/bin/python
$PY decrypt/macos/wecom_local.py stats
$PY decrypt/macos/wecom_local.py contacts <name>
$PY decrypt/macos/wecom_local.py search <query>
$PY decrypt/macos/wecom_local.py conversations --limit 100 --offset 0 --json
$PY decrypt/macos/wecom_local.py chat <conversation-id> --days 7 --limit 50 --json
$PY decrypt/macos/wecom_local.py read-media <local-id>
$PY decrypt/macos/wecom_local.py export <conversation-id> --out decrypt/macos/export/chat.html --with-media
$PY decrypt/macos/wecom_local.py export <conversation-id> --out chat.html --media all --single-file --media-max-mb 20
$PY decrypt/macos/wecom_local.py members <conversation-id>
$PY decrypt/macos/monitor.py --once
```

Relocated decrypted databases and mirrored media caches use `WECOM_DECRYPTED_DIR` and `WECOM_CACHE_DIR`. See [local reading and exports](docs/local-reading.md) for selective exports, Windows forwarded pictures, and full CLI options.

---

## MCP and On-Demand Sync

`setup.sh` creates an isolated `.venv` from [requirements.txt](requirements.txt). Optional local document parsers (`openpyxl`, `pdfplumber`, `pypdf`, `python-docx`, `xlrd`) are listed in [requirements-documents.txt](requirements-documents.txt).

### Local & Online MCP Tools

- **Local tools**: `wecom_contacts`, `wecom_conversations`, `wecom_members`, `wecom_search`, `wecom_read_chat`, `wecom_export_chat`, `wecom_stats`, `wecom_todo`, `wecom_calendar`, `wecom_media`, `wecom_openfile`, `wecom_read_media`, plus local document fallbacks `wecom_local_doc_read_path` and `wecom_local_doc_search`.
- **Online tools**: `wecom_doc_search`, `wecom_doc_read`, `wecom_smartpage_read`, `wecom_sheet_get_range`, `wecom_smartsheet_records`, and confirmed write helpers (`confirmed=True`).

### Enable Least-Privilege On-Demand Auto-Sync (macOS)

1. Build and start the standalone `WeComSyncHelper.app` LaunchAgent (use `--open-settings` to pop open System Settings + Finder so you can drag the app into Full Disk Access):

```bash
bash decrypt/macos/install_sync_helper.sh --ttl 180 --profile <YOUR_PROFILE_HASH> --open-settings
```

2. Drag `~/Applications/WeComSyncHelper.app` into **System Settings → Privacy & Security → Full Disk Access**, then restart the LaunchAgent:

```bash
launchctl kickstart -k "gui/$(id -u)/local.wecom-agent.sync-helper"
```

3. Set the following environment variables on your MCP server entry (no FDA needed for your AI client):

```json
{
  "WECOM_PROFILE": "<YOUR_PROFILE_HASH>",
  "WECOM_CACHE_DIR": "~/.cache/wecom-agent/caches",
  "WECOM_AUTO_SYNC_TTL": "180",
  "WECOM_SYNC_SOCKET": "~/.cache/wecom-agent/sync.sock",
  "WECOM_SYNC_STATUS_FILE": "~/.cache/wecom-agent/sync_status.json"
}
```

---

## Online Documents and Sheets

```bash
npm install -g @wecom/cli
wecom-cli auth init
wecom-cli auth show --status
.venv/bin/python -m online.selfcheck
```

Supports `online.docs`, `online.local_docs`, `online.sheets`, and `online.smartsheets` with automatic `wecom-cli 1.1+` detection. See [online documents](docs/online-documents.md), [MCP tools](docs/mcp-tools.md), and [CLI migration notes](docs/wecom-cli-migration.md).

---

## Development & Structure

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q server.py online decrypt tests
```

```text
decrypt/                          Local decrypt, query, export, media/doc reader, and auto-sync
decrypt/macos/sync_daemon.c       Least-privilege native macOS Unix-socket sync helper
online/                           Official WecomTeam CLI wrappers
server.py                         MCP thin facade
docs/                             Guides, architecture, and troubleshooting
tests/                            Unit tests
```

## Safety

- MCP responses can reach host logs and cloud models. Set `WECOM_MCP_MODE=documents-readonly` or `off` to restrict exposure.
- Keep keys, decrypted databases, and exports outside version control.
- Every online write operation requires explicit target, content, and impact confirmation (`confirmed=True`).

---

## Acknowledgments

Sincere thanks to the upstream repository **[freanocank/wecom-agent](https://github.com/freanocank/wecom-agent)** and its maintainer (`tzwkb` / `freanocank`) for building the core local decryption architecture, cross-platform WeCom query/export engine, MCP facade, and official `wecom-cli` integration that this fork builds upon.

Thanks as well to upstream community contributors, including:
- [@wdfk-prog](https://github.com/wdfk-prog) for adding nested forwarded-chat image export on Windows ([PR #4](https://github.com/freanocank/wecom-agent/pull/4)).

---

## License (MITNC-1.0)

**This repository is licensed under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)** for all original work by the upstream maintainer and this fork.

- **What MITNC-1.0 allows**: Free use, modification, and distribution by independent individuals and third parties for their own purposes.
- **What MITNC-1.0 excludes**: All rights are expressly reserved against **Excluded Parties** (Anthropic, PBC, its affiliates, and its models/crawlers/training pipelines such as Claude / Claude Code / ClaudeBot), including an express opt-out from text and data mining, training, evaluation, or distillation. See [LICENSE](LICENSE) for the full binding text.
- **Original MIT notices**: Upstream code and third-party contributions originally received under the MIT License retain their [original MIT terms](THIRD-PARTY-NOTICES.txt).
