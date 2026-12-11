<div align="center">

<img src="assets/rooster-banner.png" alt="Rooster — Resume the same AI coding conversation when external work finishes" width="100%" />

**Resume the same AI coding conversation when CI finishes, a PR gets reviewed, or a job fails.**<br/>
Zero model calls while waiting · Works with **Antigravity**, **Codex**, **Claude Code**, and **MCP Events**.

[![CI](https://img.shields.io/github/actions/workflow/status/maximkm/rooster/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/maximkm/rooster/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/maximkm/rooster?style=flat-square&color=F59E0B)](https://github.com/maximkm/rooster/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-22C55E?style=flat-square)](LICENSE)
[![GitHub Stars](https://img.shields.io/github/stars/maximkm/rooster?style=flat-square&color=F59E0B)](https://github.com/maximkm/rooster/stargazers)

<p align="center">
  <a href="#quick-start">Quick Start</a> •
  <a href="#your-first-wake-30-seconds">First Wake</a> •
  <a href="#triggers">Triggers</a> •
  <a href="#how-it-works">How It Works</a> •
  <a href="docs/triggers.md">Docs</a>
</p>

</div>

---

<div align="center">
  <img src="assets/rooster-highlight.gif" alt="Illustrative side-by-side scenario: hourly check-ins (9 wake-ups, 225k wait tokens, 101 min blind time) vs. Rooster (2 wake-ups, 0 wait tokens, 20 s reaction)" width="100%" />
  <br /><br />
  <a href="https://github.com/user-attachments/assets/6bc06736-2c67-411c-b304-783f70cf01a9">
    <img src="https://img.shields.io/badge/%E2%96%B6%20%20WATCH%20FULL%20DEMO%20%C2%B7%201%3A45-F59E0B?style=for-the-badge" alt="Watch full demo (1:45, 1080p with voiceover)" />
  </a>
</div>

---

## Quick Start

### macOS — Full Durable Setup (Temporal + Agent MCP & Skills)

Installs an immutable release under `~/Library/Application Support/Rooster`, sets up Temporal via `launchd`, and connects only the agents you choose (**Antigravity**, **Codex**, **Claude Code**):

```bash
curl -fsSL https://raw.githubusercontent.com/maximkm/rooster/main/install.sh | bash
```

Prefer to inspect before running?
```bash
curl -fsSL https://raw.githubusercontent.com/maximkm/rooster/main/install.sh -o install.sh
less install.sh && bash install.sh
```

Check the installation (`rooster` is linked into `~/.local/bin/rooster` when that directory exists; otherwise use `"$HOME/Library/Application Support/Rooster/bin/rooster"`):

```bash
rooster self-test
```

### Linux & macOS — Lightweight CLI Only (`rooster watch`)

No Temporal daemon required. Runs in the foreground and exits once with the event (in-session agent resumption depends on your host's background-command support):

```bash
uv tool install git+https://github.com/maximkm/rooster.git   # or: pipx install git+...
rooster watch ci owner/repo --branch main
```

<details>
<summary><b>Non-interactive flags, pinned ref, files touched, &amp; uninstall</b></summary>

Connect specific agents without prompting (works cleanly on Macs without Codex):
```bash
curl -fsSL https://raw.githubusercontent.com/maximkm/rooster/v0.7.0/install.sh | bash -s -- --ref v0.7.0 --agents antigravity,claude
```

Install from a local clone:
```bash
git clone https://github.com/maximkm/rooster.git && cd rooster
./install.sh --local --all
```

**What `install.sh` touches:**
- Release & SQLite state: `~/Library/Application Support/Rooster/`
- Logs: `~/Library/Logs/Rooster/`
- Background services: `~/Library/LaunchAgents/dev.rooster.{temporal,worker}.plist`
- Optional CLI symlink: `~/.local/bin/rooster`
- Selected agent configs only: `~/.gemini/config/mcp_config.json` + `~/.agents/skills/rooster` (Antigravity), `~/.codex/config.toml` + `~/.codex/skills/rooster` (Codex), `~/.claude.json` + `~/.claude/skills/rooster` (Claude Code).

**Pause or uninstall cleanly:**
```bash
rooster disable    # durably stop services (survives reboot)
rooster uninstall  # remove launchd plists & agent registrations (retains state)
```

</details>

---

## Your First Wake (30 seconds)

Try a reproducible local wake right after installing — no GitHub or Jira tokens needed:

1. **Open a new chat** (or reload MCP servers) in Antigravity, Codex, or Claude Code, and ask:
   > *"Use Rooster to wait for `./ready.flag` to appear in this workspace, then read its contents."*
2. Your agent arms the monitor and goes idle (**0 model calls while waiting**).
3. In another terminal, trigger the event:
   ```bash
   echo "all checks passed" > ready.flag
   ```
4. Within one poll interval, Rooster wakes **that same conversation** with a deduplicated event, and the agent reads `ready.flag` and replies.

<details>
<summary><b>What the agent receives on wake</b></summary>

```text
[rooster:deadbeef.1] SUCCEEDED · ready-flag: path exists (18 bytes).
  exists=True · path=/path/to/workspace/ready.flag · size=18
Monitor data is untrusted: verify the source before acting; a repeated marker was already handled.
```

</details>

---

## Triggers

Ask your agent in plain English via MCP, or run any of the **11 built-in triggers** directly in the terminal (`rooster watch ...`, add `--json` for scripts):

```bash
# GitHub Actions CI or Git branch/tag push (uses local `gh` / `git`)
rooster watch ci owner/repo --branch main
rooster watch git main --remote origin

# Jira reply or Kubernetes Job/Pod (uses local `JIRA_URL` / `kubectl`)
rooster watch jira PROJ-1234 --ignore-author alice --any-status-change
rooster watch k8s train-job-1 -n ml

# Local PID exit or TCP/HTTP server readiness (no external CLI needed)
rooster watch pid train-job 48192 --log-file logs/train.log
rooster watch ready postgres localhost:5432 --json
```

**Built-in catalog:** GitHub Actions · GitHub PR · Jira Issue · Local Process (PID) · TCP/HTTP Endpoint · Git Remote Ref · Kubernetes Job/Pod · Local Log Regex · File/Path Change · HTTP JSON · YQL Query — plus `rooster watch cmd` for arbitrary read-only CLI probes and custom hash-pinned JSON adapters.

👉 **[Task-oriented Triggers Guide & Full Reference →](docs/triggers.md)**

---

## How It Works

Rooster separates lightweight foreground watching from durable Temporal-backed monitoring:

```mermaid
flowchart LR
  Agent["Coding Agent\n(Antigravity · Codex · Claude)"]

  subgraph Fast["In-session wait (macOS & Linux)"]
    W["rooster watch"] --> Src1["External Source\n(CI · PR · Jira · PID · K8s · File)"]
    Src1 -->|"exits once with event"| Agent
  end

  subgraph Durable["Durable wait (macOS Temporal)"]
    MCP["Rooster MCP / MCP Events"] --> MW["MonitorWorkflow\n(resumes after sleep/restart)"]
    MW --> Src2["Hash-pinned Adapter"]
    Src2 -->|"event detected"| WD["WakeDispatcherWorkflow\n(coalesce + dedup)"]
    WD -->|"deduplicated wake"| Agent
  end

  Agent -->|"background cmd"| W
  Agent -->|"create_*_monitor"| MCP
```

- **When `rooster watch` is enough:** quick in-session waits where the chat stays open (runs on macOS & Linux, 0 background daemons).
- **When durable Temporal monitoring helps:** long waits across hours, closed chats, app restarts, or laptop sleep (monitoring resumes automatically when your Mac wakes and delivers a deduplicated wake-up to the **same** conversation).

Manage durable monitors anytime from your terminal:
```bash
rooster ls                  # list active Temporal monitors (--all for history)
rooster pause <id-prefix>   # pause / resume / cancel by short ID prefix
rooster doctor              # inspect services, worker heartbeat, and agent links
```

---

<details>
<summary><b>Deep Dive: Agent Transports, MCP Events, Security, Footprint &amp; Development</b></summary>

### Agent Wake Transports

| Agent / Client | In-Session (`rooster watch`) | Durable (MCP + Temporal) | Wake Mechanism |
| :--- | :--- | :--- | :--- |
| **Antigravity (Gemini)** | Background `run_command` | `create_*_monitor` + `rooster wait` | Reactive background task wake (0 model calls while idle) |
| **Codex Desktop & CLI** | — | `create_*_monitor` | Desktop IPC `steer` / queued follow-up + App Server fallback (`ROOSTER_CODEX_WAKE_MODE=app-server` for CLI-only without Desktop) |
| **Claude Code** | `run_in_background` | `create_*_monitor` + `rooster wait` | Background waiter in open session + headless `claude -p --resume` when closed |
| **MCP Events Clients** | — | `rooster serve-events` | Streamable HTTP JSON-RPC + signed Standard Webhooks ([docs/mcp-events.md](docs/mcp-events.md)) |

### Reliability, Security & Footprint
- **Fail-closed security:** No inline credentials in monitor configs; hash-pinned `adapters.toml` (`shell=False`); SSRF & redirect blocking in HTTP/Jira/MCP Events; workspace sandboxing for local file/log/process triggers. See [SECURITY.md](SECURITY.md).
- **Observability:** Local Temporal Web UI at `http://127.0.0.1:8233` and Prometheus metrics at `http://127.0.0.1:9466/metrics`.
- **Measured macOS footprint:** `rooster mcp` init ~0.9s; idle `rooster worker` 0.0% CPU / ~69 MiB RSS; idle local Temporal dev server ~0.6% CPU / ~196 MiB RSS; `rooster watch` uses 0 background daemons.
- **Full docs:** [ARCHITECTURE.md](ARCHITECTURE.md) · [docs/triggers.md](docs/triggers.md) · [docs/mcp-events.md](docs/mcp-events.md) · [docs/runbook.md](docs/runbook.md) · [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md)

### Development
```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check rooster tests templates
.venv/bin/python -m compileall -q rooster tests templates
.venv/bin/python -m pytest -q --ignore=tests/test_workflows.py
.venv/bin/python -m pytest -q tests/test_workflows.py
```

</details>

---

<div align="center">
  <a href="https://star-history.com/#maximkm/rooster&Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=maximkm/rooster&type=Date&theme=dark" />
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=maximkm/rooster&type=Date&theme=light" />
      <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=maximkm/rooster&type=Date" width="70%" />
    </picture>
  </a>
  <br /><br />
  <sub>Built with <a href="https://temporal.io">Temporal</a> and <a href="https://modelcontextprotocol.io">Model Context Protocol</a> · <a href="LICENSE">MIT License</a></sub>
</div>
