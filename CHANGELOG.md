# Changelog

## 0.7.0 — 2026-12-08

- Add **MCP Events** transport (`rooster/mcp_events.py`, `rooster serve-events`): Streamable HTTP JSON-RPC endpoint advertising `capabilities.events` (`initialize` and MCP 2.0 `server/discover`), `events/list`, `events/subscribe`, `events/unsubscribe`, Standard Webhooks HMAC-SHA256 signing with rotation window, callback challenge verification (`-32015`), SSRF protection (HTTPS + global IP pinning, IPv4-mapped IPv6 blocking, no redirects), and Temporal-backed delivery (`mcpevt-<sub_id>`). Local stdio Codex continues using Desktop IPC + App Server fallback.
- Add **Antigravity** as a third host (`rooster/antigravity_transport.py`): resolves `ANTIGRAVITY_CONVERSATION_ID` (`agy-<conversation_id>`), supports reactive background `rooster watch` and durable `rooster wait` with orphaned-claim crash recovery, and adds `rooster install-antigravity` / `uninstall-antigravity` (`~/.gemini/config/mcp_config.json` + `~/.agents/skills/rooster`).
- Add built-in trigger adapters, MCP presets, and `rooster watch` subcommands:
  - `jira-issue` (`create_jira_monitor`, `rooster watch jira`) — new comments, status transitions, assignee changes via allowlisted `JIRA_URL` / Keychain PAT / CA bundle env vars.
  - `file-change` (`create_file_monitor`, `rooster watch file`) — `exists`, `missing`, `modified` (bounded sha256), `size_at_least`.
  - `github-pr` (`create_github_pr_monitor`, `rooster watch pr`) — reviews, comments, CI checks, merge/close via local `gh` CLI.
- Upgrade `skills/rooster/SKILL.md` with host/mode matrix and trigger recipes; update `ARCHITECTURE.md` and `dev.rooster.worker.plist` env passthrough for Jira and `PATH`.

## 0.6.0 — 2026-10-28

- Codex Desktop wakes are steered into the running turn (the Desktop "steer" action via `thread-follower-steer-turn/v1`); an idle task falls back to the native queue. `ROOSTER_CODEX_WAKE_MODE=queue` keeps queue-only delivery.
- Short markers `[rooster:<monitor8>.<seq>]` replace 60-character event ids; earlier spellings remain recognised for deduplication.
- Resolve Codex from the relocated Desktop bundle (`Resources/codex-cli/CodexCLI.app`) before PATH; an older PATH `codex` could not resume threads on current models.
- Evidence renders as one `key=value · …` line without digests or JSON dumps; oversized adapter evidence is stored as a scalar-leaf projection instead of an unparseable byte prefix.

## 0.5.0 — 2026-10-22

- Rename the project to **Rooster**: package `rooster`, CLI `rooster`, MCP server and skill `rooster`, marker `[rooster-event:…]`, `~/Library/{Application Support,Logs}/Rooster`, launchd labels `dev.rooster.*`, `ROOSTER_*` variables (legacy `CODEX_MONITOR_*` still read) and `rooster_*` metrics.
- `install` migrates a legacy Codex Monitor installation in place and removes only legacy registrations that target the legacy launcher.
- Delivery dedup recognises both `[rooster-event:…]` and pre-rename `[codex-monitor-event:…]` markers.
- Temporal names, adapter protocol `codex-monitor/v1` and the Desktop queue id namespace stay frozen; ARCHITECTURE.md documents a V2 migration plan.
- New README for the open-source release.

## 0.4.0 — 2026-10-22

- Add Claude Code as a second host. Identity comes from `CLAUDE_CODE_SESSION_ID` (Codex identity wins when both exist); the dispatcher key is `claude-<session uuid>`.
- New `codex-monitor wait`: a background waiter that costs no model turns, prints pending wake batches (merged into one wake) and exits so Claude Code re-invokes the agent. Delivery is acknowledged by the waiter.
- Closed Claude Code sessions are resumed with `claude -p --resume` from the original workspace. Only a real (non-synthetic) model reply counts as delivery; an open session without an armed waiter never gets a concurrent headless writer.
- New `codex-monitor watch {log,http,yql,json,cmd}`: the same adapters, retries and degradation without Temporal, as one background command that exits with one wake-formatted event. `watch cmd` replaces ad-hoc `while ssh ...; sleep` loops with a probe command plus regexes.
- `install-claude` / `uninstall-claude` register the active release as a user-scope Claude Code MCP server and skill.

## 0.3.3 — 2026-09-09

- Isolate installed Python imports from workspace/PYTHONPATH shadow packages.
- Accept observed native request `thread_id`, retain strict legacy alias/environment equality, and expose loaded versus active MCP release.
- Fix cancellation/deadline/early-signal races and nonthrowing dispatcher retry; protect historical workflow behavior with Temporal patches.
- Fail closed on uncertain Desktop ownership and serialize detached writers with an inherited per-task lock.
- Repair rollback service restoration, invalidate stale worker health and preserve operator disable.
- Bound subprocess input/output/exit and process-group lifetime; detect log rotation and short markers split across reads.
- Add regression and real local Temporal checks, historical replay evidence, type checks and operational runbook. Native Desktop canaries remain a separate acceptance gate. Python minimum is 3.11, matching the existing stdlib `tomllib` dependency.


All notable changes to Rooster (formerly Codex Monitor) are recorded here.

## 0.3.2 — 2026-09-08

- Resolve task identity from request-scoped Codex MCP turn metadata, retaining the legacy environment fallback without global per-call mutation.
- Reject missing, malformed, conflicting and cross-task identities; diagnostics use the same resolver as ownership checks.
- Cover concurrent task calls through real MCP sessions and document the reconnect requirement for existing MCP processes.

## 0.3.1 — 2026-08-30

- Excluded workspace `.venv`, `.git`, `.ruff_cache` and other generated
  directories from release hashing and immutable source copies.
- Added manifest-validated release retention with active-release protection,
  dry-run support and a default of active plus one rollback release.
- Added `codex-monitor prune-releases` and install-time cleanup reporting.

## 0.3.0 — 2026-08-30

- Added an implicitly discoverable `codex-monitor` skill that teaches agents when
  to use durable monitoring, how to choose typed presets, and how to reconcile wake
  events safely.
- Declared the global `codex-monitor` stdio MCP as the skill dependency.
- Made skill registration part of the immutable installer, runtime preflight,
  rollback, status, and uninstall contracts.

## 0.2.0 — 2026-08-30

- Added discoverable YQL, HTTP JSON and local log-regex MCP presets.
- Added typed `create_http_json_monitor` and `create_log_monitor` tools while retaining the advanced generic adapter API.
- Added labels and case-insensitive common HTTP lifecycle defaults.
- Replaced the verbose wake boilerplate with a bounded compact marker, summary, optional evidence/source and one safety line.

## 0.1.0 — 2026-08-30

- Added durable Temporal-backed YQL and allowlisted JSON monitors.
- Added pause, resume, cancel, timeout, degradation and Continue-As-New behavior.
- Added per-task wake batching, event deduplication and explicit delivery states.
- Added native Codex Desktop follow-up queue delivery with deterministic message IDs.
- Added App Server fallback for tasks without an active Desktop writer.
- Added reversible immutable macOS installation with launchd supervision and SQLite persistence.
- Added HTTP JSON and incremental local log-regex adapter templates.
- Added local health, metrics, redacted logs and recovery commands.
