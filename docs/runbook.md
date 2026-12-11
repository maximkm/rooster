# Rooster: Operations & Recovery Runbook

## Before creating a monitor

1. Call `monitor_context()` from the active task/conversation and verify `thread_id` and `workspace_cwd`.
2. Check `runtime.loaded_release_id`, `runtime.active_release_id`, `runtime.reconnect_required`, `backend.ready`, and `wake_transport.ready`. CLI `rooster doctor` verifies the installed runtime on disk, not the version held by an already running stdio MCP process.
3. Prefer a typed preset (`create_github_actions_monitor`, `create_github_pr_monitor`, `create_jira_monitor`, `create_process_monitor`, `create_endpoint_monitor`, `create_git_monitor`, `create_k8s_monitor`, `create_file_monitor`, `create_http_json_monitor`, `create_log_monitor`, `create_yql_monitor`). Use a stable `subject_id` and increment `generation` for a semantically new run.
4. Record `monitor_id` and the effective deadline. While the source stays pending, Temporal performs observations at zero model-turn cost.
5. After a wake arrives, call `get_monitor` and inspect the actual source before acting. The `[rooster:<monitor8>.<seq>]` marker is the deduplication identity. `DEGRADED` and `TIMED_OUT` require diagnosis and do not prove the watched operation succeeded or failed.

`thread_id` comes from request-scoped host metadata or host environment (`CODEX_THREAD_ID`, `CLAUDE_CODE_SESSION_ID`, `ANTIGRAVITY_CONVERSATION_ID`). `session_id` and `target_thread_id` never grant cross-task authority.

## Upgrading and reconnecting

```bash
.venv/bin/python -m rooster.cli preflight --source-root "$PWD"
.venv/bin/python -m rooster.cli install --source-root "$PWD" --keep-releases 2  # add --no-codex if Codex is not installed
rooster self-test
rooster doctor
```

Operate active monitors directly from the terminal:
```bash
rooster ls                  # active monitors (add --all for closed, --json for scripts)
rooster pause <id-prefix>   # pause / resume / cancel by unique short prefix
```

Installation builds a new immutable release, updates `current`, restarts the launchd services, and updates registrations. The stable launcher invokes Python with `-I` so workspace packages and `PYTHONPATH` cannot shadow the installed runtime.

An already running stdio MCP server keeps executing the previous release until reconnected:
- **Codex:** toggle `rooster` off and on in MCP settings (or start a new session), then verify `monitor_context()` shows `reconnect_required: false`.
- **Antigravity:** reload MCP servers in Customizations or start a new conversation.
- **Claude Code:** start a new session.

`install` refuses to run while the durable `DISABLED` marker exists. Resume explicitly with `rooster enable`.

## Delivery boundaries

- **Codex Desktop active owner:** `steer` active turn, falling back to native queued follow-up on explicit pre-acceptance rejection. `DELIVERED` confirms queue acceptance or marker reconciliation, not completion of the next model turn.
- **Unknown Codex Desktop ownership:** fails closed (`UNKNOWN`) without direct `turn/start` fallback. Detached App Server fallback runs only on explicit `no-client-found` (or in `ROOSTER_CODEX_WAKE_MODE=app-server` when no Desktop IPC socket exists on disk and no Desktop owner is present).
- **Antigravity / Claude Code:** background `rooster wait` claims batches atomically (`inbox/` -> `claimed/` -> `acks/`). Orphaned claims from crashed waiters are automatically requeued on the next waiter start or delivery retry.
- **MCP Events (`rooster serve-events`):** signed Standard Webhooks POST over HTTPS; `2xx` marks transport acceptance (`DELIVERED`), `410`/`413` marks non-retryable `FAILED`, and transient errors mark `UNKNOWN` for bounded Temporal retry with the same `eventId`.

## Logs and retries

Use unique log paths per attempt (e.g. `logs/<subject>-attempt-<generation>.log`). The `log-regex` adapter tracks device/inode and resets offset on truncation, with a 2048-byte reread overlap and no raw log text persisted in the cursor.

## Rollback

Installation retains previous immutable releases (default `--keep-releases 2`) and rolls back `current`, `adapters.toml`, plists, and registrations automatically if promotion fails.

Before rolling back a Temporal worker manually, ensure any active workflow histories are compatible with the target release's patch markers. Never delete `state/temporal.db`, `DISABLED`, or `adapters.toml` during routine recovery.

## Verification

```bash
.venv/bin/ruff check rooster tests templates
.venv/bin/python -m compileall -q rooster tests templates
.venv/bin/python -m pytest -q --ignore=tests/test_workflows.py
.venv/bin/python -m pytest -q tests/test_workflows.py
```
