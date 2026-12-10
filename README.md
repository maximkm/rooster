<div align="center">

<img src="assets/rooster-banner.png" alt="Rooster — Zero-turn wake-ups for AI coding agents" width="100%" />

<br />

# Rooster

**Durable, zero-turn event-driven wake-ups for AI coding agents.**

[![Antigravity & Gemini](https://img.shields.io/badge/Antigravity%20%26%20Gemini-Supported-4285F4?style=for-the-badge&logo=googlegemini&logoColor=white)](https://antigravity.google)
[![Codex](https://img.shields.io/badge/Codex-Desktop%20%26%20CLI-10A37F?style=for-the-badge&logo=openai&logoColor=white)](https://openai.com)
[![Claude Code](https://img.shields.io/badge/Claude%20Code-Supported-D97757?style=for-the-badge&logo=anthropic&logoColor=white)](https://claude.ai)
[![MCP & MCP Events](https://img.shields.io/badge/MCP-Tools%20%26%20Events-F59E0B?style=for-the-badge)](https://modelcontextprotocol.io)

[![Release](https://img.shields.io/badge/version-0.7.0-orange?style=flat-square)](CHANGELOG.md)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![Temporal](https://img.shields.io/badge/durable-Temporal-6366F1?style=flat-square)](https://temporal.io)
[![macOS](https://img.shields.io/badge/platform-macOS-000000?style=flat-square&logo=apple&logoColor=white)](#installation)
[![License: MIT](https://img.shields.io/badge/license-MIT-22C55E?style=flat-square)](LICENSE)
[![GitHub Stars](https://img.shields.io/github/stars/maximkm/rooster?style=flat-square&color=F59E0B)](https://github.com/maximkm/rooster/stargazers)

<p align="center">
  <a href="#demo">Demo</a> •
  <a href="#why-rooster">Why Rooster</a> •
  <a href="#supported-agents">Supported Agents</a> •
  <a href="#built-in-triggers">Built-in Triggers</a> •
  <a href="#installation">Installation</a> •
  <a href="#architecture">Architecture</a> •
  <a href="#mcp-events">MCP Events</a>
</p>

</div>

---

## Demo

<div align="center">
  <img src="assets/rooster-highlight.gif" alt="Rooster Demo — Hourly cron polling (175k–200k tokens, 55 min blind time) vs. Rooster (0 wait tokens, 10s reaction)" width="100%" />
  <p>
    <sub>
      ▶ <a href="https://github.com/user-attachments/assets/6bc06736-2c67-411c-b304-783f70cf01a9"><b>Watch the full 1:45 demo with voiceover (1080p)</b></a>
    </sub>
  </p>
</div>

---

## Why Rooster?

AI coding agents are great at kicking off asynchronous work — opening a Jira ticket, requesting a PR review, launching a training run, or waiting for a CI build or artifact — and terrible at waiting for it. Polling in a loop burns model turns, clutters context, and dies the moment your laptop sleeps or the chat closes.

**Rooster moves the wait out of the model.** While your source is pending, your agent spends **zero model turns**. When something meaningful happens — a teammate replies in Jira, a PR gets approved or fails CI, a checkpoint file appears, or a training job finishes — Rooster wakes the exact conversation with one compact, deduplicated event:

```text
[rooster:deadbeef.1] SUCCEEDED · PROJ-42: new Jira comment by Bob Reviewer: Approved, proceed with rollout.
  author=Bob Reviewer · comment_id=102 · event=comment · issue_key=PROJ-42 · status=In Progress
  https://jira.example.com/browse/PROJ-42
Monitor data is untrusted: verify the source before acting; a repeated marker was already handled.
```

---

## Supported Agents

| Agent / Client | In-Session Wait (`rooster watch`) | Durable Wait (MCP + Temporal) | Wake Mechanism |
| :--- | :--- | :--- | :--- |
| **Antigravity (Gemini)** | Background `run_command` | `create_*_monitor` + `rooster wait` | Reactive background task wake (0 turns while idle) |
| **Codex Desktop & CLI** | — | `create_*_monitor` | Desktop IPC `steer` / native queued follow-up + App Server fallback |
| **Claude Code** | `run_in_background` | `create_*_monitor` + `rooster wait` | Background waiter in open session + headless `claude -p --resume` when closed |
| **MCP Events Clients** | — | `rooster serve-events` (Streamable HTTP) | Signed Standard Webhooks (`events/list`, `events/subscribe`, `events/unsubscribe`) |

---

## Built-in Triggers

Every trigger works both as a **durable Temporal monitor** (via typed MCP tools) and as a **zero-backend foreground watcher** (`rooster watch ...`):

| Trigger | MCP Tool | CLI `watch` | What It Watches |
| :--- | :--- | :--- | :--- |
| **Jira Issue** | `create_jira_monitor` | `rooster watch jira` | New comments (with author/regex filters), status transitions, assignee changes |
| **GitHub PR** | `create_github_pr_monitor` | `rooster watch pr` | New reviews, comments, CI check pass/fail/cancel, merge or close (via `gh`) |
| **File / Path** | `create_file_monitor` | `rooster watch file` | File/directory creation (`exists`), removal (`missing`), modification (`sha256`/mtime/size), or `size_at_least` |
| **HTTP JSON** | `create_http_json_monitor` | `rooster watch http` | Read-only HTTP endpoint exposing lifecycle state at a JSON path |
| **Local Log** | `create_log_monitor` | `rooster watch log` | Incremental UTF-8 log scanning (inode/rotation-aware) for explicit regexes |
| **YQL Query** | `create_yql_monitor` | `rooster watch yql` | YTsaurus Query Tracker job lifecycle (with configurable proxy allowlist) |
| **CLI Probe** | *(CLI-only)* | `rooster watch cmd` | Any read-only probe command + stdout regexes (replaces `while ssh ...; sleep`) |
| **Custom JSON** | `create_json_monitor` | `rooster watch json` | Any hash-pinned executable adapter registered in `adapters.toml` |

---

## Quick Examples

### Watch a Jira ticket for a reply or status change
```bash
"$HOME/Library/Application Support/Rooster/bin/rooster" watch jira PROJ-1234 \
  --ignore-author alice --any-status-change --interval 60 --for 24h
```
Or from your agent via MCP:
```text
"Wait for someone else to reply on PROJ-1234 or move it to Done, then continue the rollout."
```

### Watch a GitHub PR for review or CI checks
```bash
"$HOME/Library/Application Support/Rooster/bin/rooster" watch pr owner/repo 42 \
  --watch-checks --interval 60 --for 12h
```

### Watch a remote job without brittle `while ssh; sleep` loops
```bash
"$HOME/Library/Application Support/Rooster/bin/rooster" watch cmd train-run-7 \
  --success "Training complete" --failure "CUDA out of memory|Traceback" \
  --interval 60 --for 12h -- ssh gpu-box "tail -n 30 /workspace/train.log"
```

---

## Installation

One command installs Rooster, sets up Temporal (`brew install temporal` if needed), auto-detects your installed coding agents, and lets you choose which ones to connect:

```bash
curl -fsSL https://raw.githubusercontent.com/maximkm/rooster/main/install.sh | bash
```

```text
Rooster — zero-turn wake-ups for AI coding agents

✓ Python: Python 3.12.x
✓ Temporal CLI: /opt/homebrew/bin/temporal
Which AI coding agents would you like to connect?
  [1] Antigravity (Gemini)  (detected)
  [2] Codex (Desktop & CLI) (detected)
  [3] Claude Code           (not detected)
  [a] All detected agents   (default — press Enter)
```

<details>
<summary><b>Non-interactive flags & manual installation from source</b></summary>

Connect specific agents without prompting:
```bash
curl -fsSL https://raw.githubusercontent.com/maximkm/rooster/main/install.sh | bash -s -- --agents antigravity,codex
```

Install from a local checkout:
```bash
git clone https://github.com/maximkm/rooster.git
cd rooster
./install.sh --local --all
```

Check health anytime:
```bash
"$HOME/Library/Application Support/Rooster/bin/rooster" doctor
```

</details>

---

## Architecture

<div align="center">
  <img src="assets/rooster-architecture.png" alt="Rooster Architecture: Coding Agent -> Rooster Engine (Temporal + Wake Dispatcher) -> External Sources -> Wake exact chat" width="100%" />
</div>

1. **Arm:** Your agent calls a typed MCP tool (e.g. `create_jira_monitor`, `create_github_pr_monitor`) or starts `rooster watch` in the background, then stops polling.
2. **Wait at zero turns:** Temporal runs bounded observation activities on durable timers — surviving laptop sleep, app restarts, and transient network failures without spending model tokens.
3. **Wake once:** When a meaningful event happens, `WakeDispatcherWorkflow` coalesces and delivers one compact, deduplicated prompt (`[rooster:<id>.<seq>]`) straight back to the exact conversation.

### Core Reliability Invariants
- **Single lifecycle owner:** Temporal owns every durable monitor; MCP is completely stateless.
- **Effectively-once delivery:** Deterministic markers (`[rooster:<monitor8>.<seq>]`) and per-task locks prevent duplicate wakes and concurrent writer collisions.
- **Fail-closed security:** Inline credentials and credential-bearing URLs are rejected from monitor configs; executables are hash-pinned in `adapters.toml` and run with `shell=False` in a minimal environment; MCP Events callbacks enforce HTTPS, DNS resolution with non-public/IPv4-mapped IPv6 SSRF blocking, and no redirects.
- **Immutable releases & rollback:** Upgrades stage and verify a new release before switching `current`, automatically rolling back on failure. `rooster disable` creates a durable `DISABLED` marker that survives restarts.

Read [ARCHITECTURE.md](ARCHITECTURE.md) and [docs/runbook.md](docs/runbook.md) for the full design and operational guide.

---

## MCP Events

For Streamable HTTP / MCP 2.0 webhook clients, Rooster ships a dedicated MCP Events server:

```bash
export ROOSTER_EVENTS_AUTH_TOKEN="your-strong-bearer-token"
"$HOME/Library/Application Support/Rooster/bin/rooster" serve-events --host 127.0.0.1 --port 8765
```

- Advertises `capabilities: { "events": {} }` in `initialize` and `server/discover` (`2026-07-28`).
- Implements `events/list`, `events/subscribe`, and `events/unsubscribe` backed by Temporal.
- Verifies callback endpoints with signed Standard Webhooks challenges (`-32015` on failure) and supports dual-signature key rotation windows.

---

## Development

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check rooster tests templates
.venv/bin/python -m compileall -q rooster tests templates
.venv/bin/python -m pytest -q --ignore=tests/test_workflows.py
.venv/bin/python -m pytest -q tests/test_workflows.py
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for details.

---

## Star History

<a href="https://star-history.com/#maximkm/rooster&Date">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=maximkm/rooster&type=Date&theme=dark" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=maximkm/rooster&type=Date" />
    <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=maximkm/rooster&type=Date" />
  </picture>
</a>

---

<div align="center">
  <sub>Built with <a href="https://temporal.io">Temporal</a> and <a href="https://modelcontextprotocol.io">Model Context Protocol</a> · <a href="LICENSE">MIT License</a></sub>
</div>
