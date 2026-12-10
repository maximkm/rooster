# Rooster: architecture and operations

## Intent and invariants

Rooster replaces repeated model-driven polling with durable Temporal timers and bounded I/O activities. While a source remains pending, the coding agent spends zero model turns.

Invariants:

1. Temporal is the sole owner of monitor lifecycle state.
2. An adapter classifies only a single observation and never manages retries or wake delivery.
3. `WakeDispatcherWorkflow` is the sole owner of ordering, batching, and delivery state for one task/conversation.
4. MCP is a stateless control plane; restarting the MCP server does not alter monitor state.
5. Missing backends, unknown statuses, and uncertain deliveries never collapse into success.
6. An operator `DISABLED` stop cannot be automatically cleared by MCP startup.

## Structural map

```text
Codex task
  └─ stdio FastMCP control plane
       ├─ typed preset builders → canonical MonitorSpec
       ├─ MonitorWorkflow (one per monitor_id)
       │    └─ observe_monitor activity
       │         ├─ YQL adapter
       │         └─ allowlisted JSON executable
       └─ WakeDispatcherWorkflow (one per thread_id)
            ├─ deliver_wake activity
            ├─ Desktop IPC owner/follower route
            │    └─ thread-follower-set-queued-follow-ups-state/v1
            └─ detached App Server fallback
                 └─ thread/resume + turn/start (unloaded tasks)

launchd
  ├─ Temporal dev server → persistent SQLite
  └─ Temporal worker → workflows + activities + heartbeat + metrics
```

### State ownership

- Lifecycle: `RUNNING | PAUSED | TERMINAL`.
- Observation: `PENDING | SUCCEEDED | FAILED | CANCELLED | ANOMALY | DEGRADED | TIMED_OUT`.
- Delivery: `NOT_REQUIRED | QUEUED | DELIVERED | UNKNOWN | FAILED`.

`get_monitor` merges the monitor result with dispatcher delivery state. The monitor itself deliberately does not own delivery truth.

## Workflow behavior

`MonitorWorkflow` executes a 20-second bounded observation activity with at most three activity attempts. A successful pending observation schedules a durable timer. The timer and observation schedule-to-close budget are capped by the remaining deadline; a late result cannot override timeout. Replay-sensitive changes use `monitor-boundaries-v1` and `monitor-early-pause-v1` patch markers. Five consecutive exhausted observations emit one degraded event and switch to exponential polling capped at five minutes. Recovery clears the degradation latch.

Terminal, timeout and first degradation each create a stable event ID and signal the task dispatcher. Operator cancellation observed before event enqueue terminates without a new wake, including cancellation during an observation and at Continue-As-New. Already enqueued events are not retracted. Every 1000 observations Continue-As-New checkpoints the full typed state.

`WakeDispatcherWorkflow` waits three seconds to coalesce up to 20 events. Event IDs are deduplicated before delivery. Dispatcher state is initialized with `workflow.init` before early signals. Invalid/stale retry signals are nonthrowing no-ops; the control plane rejects invalid retries before signalling. Unknown delivery is retried on a bounded schedule; failure generates a local notification and remains explicitly retryable. The dispatcher retains 5000 delivered events plus all unresolved events.

The dispatcher is a logical singleton per `thread_id`: a concurrent start reuses the running execution, while any closed execution (including explicit termination from Temporal UI) may be reconstructed with the same workflow ID. A terminated dispatcher therefore does not permanently prevent future monitors for that task.

## Adapter protocol

`list_monitor_presets` and the typed `create_*_monitor` tools belong to the control plane. A preset deterministically compiles ergonomic parameters into a canonical `MonitorSpec`; it does not own lifecycle or create parallel state. `create_json_monitor` remains the advanced extension point.

Request:

```json
{
  "protocol": "codex-monitor/v1",
  "phase": "validate",
  "monitor_id": "monitor:v1:...",
  "subject_id": "run-42",
  "attempt": 0,
  "config": {},
  "cursor": {},
  "workspace_cwd": "/absolute/original/workspace"
}
```

Runtime uses `phase: observe`. Validation must perform no paid or mutating action.

Pending response:

```json
{
  "protocol": "codex-monitor/v1",
  "status": "pending",
  "summary": "still running",
  "evidence": {},
  "cursor": {}
}
```

Terminal response adds `outcome: succeeded|failed|cancelled|anomaly`.

Limits: 16 KiB config, 20-second runtime, 64 KiB stdout/stderr, 8 KiB evidence/cursor, 2000-character summary. Unknown fields fail closed. Adapter stdout, summary and evidence cross a recursive redaction boundary.

Adapters are launched with `shell=False`, a minimal environment and an absolute hash-pinned executable. The original workspace is resolved inside the registry allowlist, but process `cwd` is a private Application Support runtime directory; `workspace_cwd` remains an explicit data field. Inline credential-like config keys and credential-bearing URLs are rejected.

## Wake delivery

Every prompt contains the marker `[rooster:<monitor8>.<seq>]` — the first eight hex digits of the monitor hash and the event sequence, unique within one task history (`rooster/markers.py`). The earlier spellings `[rooster-event:<event_id>]` and `[codex-monitor-event:<event_id>]` are still recognised. Before delivery, a live App Server stdio session calls `thread/read(includeTurns=true)` and checks whether all batch markers already exist. The Desktop path also derives a deterministic queued-message id from the task and sorted event ids and checks `~/.codex/.codex-global-state.json` before retry.

Wake text is deliberately compact: one line with marker, observation and bounded summary; an indented `key=value · …` evidence line (`rooster/evidence.py`: scalar leaves, most specific unique key, digests dropped, 280 characters) and the source URL only when present; one shared safety instruction per batch. `monitor_id`, event kind and empty placeholders are omitted because they duplicate the stable event marker or typed observation. Untrusted summary/source whitespace is collapsed to one line. Summary is capped at 300 characters. Adapter evidence above 8 KiB is stored as the same scalar-leaf projection instead of a byte-truncated JSON prefix; full source state remains authoritative and must be re-read by the resumed agent.

For a task with an active Codex Desktop writer, delivery first connects to Desktop's same-user Unix socket and discovers the current owner through `thread-owner-discovery/v1`. It appends a minimal text-only message to Desktop's native `queued-follow-ups` state through `thread-follower-set-queued-follow-ups-state/v1`; it never calls `turn/start` against an active writer. The Desktop owner keeps the message visible with its native **Send now** action while a turn is `inProgress`, and automatically starts the first queued message once the task is idle. A typed success response must contain `ok=true` before delivery is marked `DELIVERED`.

With the default `ROOSTER_CODEX_WAKE_MODE=steer`, the owner is first asked to steer the active turn through `thread-follower-steer-turn/v1` with the same payload Desktop's own "steer" action sends: text input, the queued-message object as `restoreMessage` (Desktop re-queues it if the turn ends before the input is consumed) and the deterministic `clientUserMessageId`. Only the owner's explicit pre-acceptance rejections — no active turn, conversation not streamed, turn kind not steerable — fall back to the native queue, which starts an idle task immediately. Any other steer failure is `UNKNOWN` and is reconciled by marker before retry, never by queueing a second copy. `ROOSTER_CODEX_WAKE_MODE=queue` restores queue-only delivery.

The endpoint must be an absolute non-symlink Unix socket owned by the current uid; its directory and socket may not grant group or other access. The queue state must be a same-user regular JSON file below the active `CODEX_HOME`, is read with a 16 MiB bound and is merged with existing messages before the versioned owner request. Queue payloads contain no attachments or inline credentials and preserve the task cwd/workspace root so Desktop starts the follow-up with the original execution context.

If Desktop has no owner for the task, delivery starts a detached App Server runner. It calls the [public `thread/resume` and `turn/start` APIs](https://learn.chatgpt.com/docs/app-server) without overriding model, cwd, sandbox or approval policy, and confirms only `turn.started`—`thread.started` is insufficient. Interactive/approval requests are rejected rather than auto-approved. PID and log pointers are operational evidence, not a second lifecycle database. A retry first checks history, existing JSONL and non-zombie process liveness.

The Desktop route is deliberately isolated behind a live capability probe because it is a private, versioned application contract rather than a documented OpenAI API. Release gate 2026-08-30 on bundled Codex CLI `0.151.0-alpha.7.1` verified the Desktop queue contract and its busy/idle dispatch logic from the installed application bundle. A protocol mismatch fails closed. If an active owner is known but queue persistence fails or the response is lost, delivery becomes `UNKNOWN` and never falls back to direct `turn/start`; retry first checks both the deterministic queue id and event markers.

Strict exactly-once is not claimed: a crash can occur after Desktop accepts a queue update but before either queue state or history evidence becomes visible. The chosen bias is bounded at-least-once with deterministic queue ids and marker-based duplicate suppression.

## Claude Code transport

Claude Code is a second host behind the same Temporal workflows. MCP resolves
`CLAUDE_CODE_SESSION_ID` (exported by Claude Code to every MCP child) into
`thread_id = claude-<uuid>` only when no Codex identity is present; the prefix
selects the transport in `deliver_wake`.

Per session, `state/claude-sessions/<sha256[:32]>/` holds coordination files
(`rooster/claude_transport.py`):

- `presence.lock` — shared flock held by the session's MCP process. Held means
  the session is loaded, so headless resume is forbidden (a second writer on an
  open transcript forks the conversation).
- `waiter.lock` — exclusive flock of the single `rooster wait` process.
- `inbox/<batch>.json` → `claimed/<batch>.{waiter,headless}` by atomic rename,
  so waiter and headless fallback never both own one batch; `acks/<batch>.json`
  after the waiter flushed the prompt or headless produced a model reply.

Delivery order: ack or confirmed transcript marker → `DELIVERED`; armed waiter
→ wait up to 30 s for its ack; session loaded without waiter → `UNKNOWN`, batch
stays in the inbox for the next waiter; session closed → `claude_runner` enters
`workspace_cwd` and execs `claude -p --resume <id> --output-format stream-json`.
Only an assistant record with a real model counts: a failed run (for example
"Not logged in") still appends the marker plus a `<synthetic>` reply, so a bare
marker in the transcript is not evidence. Pending batches are merged into one
waiter output, i.e. one model turn.

Limits: the waiter dies with the Claude Code process; the headless path needs a
logged-in `claude` CLI visible to the launchd worker (`ROOSTER_CLAUDE_BIN`)
and denies approval prompts; resuming a Desktop-app session from the CLI is not
verified to refresh an open Desktop view.

## Antigravity transport

Antigravity is a third host behind the same Temporal workflows. MCP and `watch`
resolve `ANTIGRAVITY_CONVERSATION_ID` into `thread_id = agy-<conversation_id>`
when neither Codex nor Claude Code identity is present; the prefix selects the
Antigravity waiter transport in `deliver_wake_batch` (`rooster/antigravity_transport.py`).

Per conversation, `state/antigravity-sessions/<sha256[:32]>/` holds:
- `presence.lock` — shared flock held by the MCP server while open.
- `waiter.lock` — exclusive flock held by the single background `rooster wait` process.
- `inbox/<batch>.json` → `claimed/<batch>.waiter` → `acks/<batch>.json` by atomic rename.

Because Antigravity reactively resumes the current chat when a background
`run_command` exits, `rooster watch` (no backend) and `rooster wait` (durable
Temporal monitors) both wake the conversation at zero model-turn cost while idle.
`rooster install-antigravity` registers the global MCP server in
`~/.gemini/config/mcp_config.json` and symlinks the skill to
`~/.agents/skills/rooster` with full rollback on error.

## MCP Events transport

`rooster/mcp_events.py` implements the OpenAI / MCP Events profile over
Streamable HTTP (`rooster serve-events`):

- Capability advertisement (`events: {}`) in `initialize` and MCP 2.0 `server/discover`.
- `events/list`, `events/subscribe`, `events/unsubscribe` backed by a file-locked
  `SubscriptionStore` under `state/mcp-events/subscriptions.json` (`0o600`).
- Each subscription maps to a deterministic `sub_<hash>` ID and `thread_id = mcpevt-<sub_id>`,
  reusing `MonitorWorkflow` and `WakeDispatcherWorkflow` as the single lifecycle
  and delivery-retry owners.
- Callback endpoints require HTTPS, DNS resolution with non-public IP blocking
  (SSRF protection, no redirects), and a signed Standard Webhooks verification
  challenge (returning JSON-RPC `-32015` on failure).
- Event deliveries are signed with Standard Webhooks HMAC-SHA256 (including
  dual-signature secret rotation windows). HTTP `2xx` marks `DELIVERED`
  (acknowledging transport acceptance; remote agent turn execution is asynchronous),
  `410`/`413` marks non-retryable `FAILED`, and transient errors mark `UNKNOWN`
  so Temporal retries with the same `eventId` and a fresh timestamp/signature.
- Local stdio Codex CLI/Desktop does not currently support MCP Events; local
  sessions continue using Desktop IPC + App Server fallback, and diagnostics
  report this explicitly.

## Foreground watch

`rooster watch` (`rooster/watch.py`) runs one source in the caller's
process with the same `adapters.observe` dispatch, three attempts per
observation, five-failure degradation and capped backoff as `MonitorWorkflow`,
then prints a single wake-formatted event and exits with a status-coded exit.
It has no durable state: it exists for hosts that natively resume an agent when
a background command exits (Claude Code). `watch cmd` adds a CLI-only probe
source (argv, 60 s bound, stdout regexes, failure-first precedence, output tail
in evidence); it is deliberately not exposed through MCP, where executables
stay registry-allowlisted.

## Operational map

```text
~/Library/Application Support/Rooster/
  current -> releases/<version>-<digest>/
  bin/rooster
  adapters.toml
  DISABLED
  state/temporal.db
  state/worker-heartbeat.json
  state/wake-processes/*.json

~/Library/Logs/Rooster/
  worker.jsonl
  temporal.*.log
  worker.*.log
  wake/*
```

```text
~/.codex/
  config.toml
  skills/rooster -> .../Rooster/current/source/rooster/skills/rooster
~/.claude/
  skills/rooster -> (same)
```

launchd labels:

- `dev.rooster.temporal`
- `dev.rooster.worker`

The global MCP entry points to the stable launcher and forwards `CODEX_THREAD_ID`, `CODEX_PERMISSION_PROFILE` and `CODEX_INTERNAL_ORIGINATOR_OVERRIDE` when present in its parent environment. Forwarding does not synthesize a task ID. Caller identity is resolved once per access from FastMCP's request-scoped context: `_meta["x-codex-turn-metadata"]` carries native `thread_id` in an object or JSON string; legacy `threadId` is also accepted and all supplied task identities must agree. `session_id` never grants task ownership. Legacy clients may supply `CODEX_THREAD_ID` instead. Malformed metadata or a conflicting environment fails closed; model-supplied `target_thread_id` only checks equality and never grants authority. No per-call identity is stored in process-global environment. Diagnostics and ownership checks share this resolver. This host metadata is a version-sensitive contract, not authentication against arbitrary same-user MCP clients. Verify the native `monitor_context` after reconnecting an upgraded MCP process; an old process keeps its old code even after the active release changes.

The global skill declares that stdio MCP as a dependency and points through the same active `current` release, so agent guidance and tool contracts cannot drift across upgrade or rollback. The worker receives fixed local paths and task queue configuration from its plist.

## Naming and migration

The project was renamed from Codex Monitor to Rooster in 0.5.0. Everything a
user or agent sees moved: package `rooster`, CLI/launcher `rooster`, MCP server
and skill `rooster`, marker `[rooster:…]`, `~/Library/{Application
Support,Logs}/Rooster`, launchd labels `dev.rooster.*`, `ROOSTER_*` variables
(with `CODEX_MONITOR_*` fallback) and `rooster_*` metrics.

`install` migrates a default-layout legacy installation once, after preflight:
it stops `com.openai.codex-monitor.*`, renames the data and log directories in
place (Temporal SQLite, registry, releases, coordination state), repoints
`current`, and removes only legacy registrations that still target the legacy
launcher. An operator `DISABLED` marker in the legacy directory blocks it.
Already running MCP processes keep the old code and must be reconnected.

Frozen v1 contracts did **not** change, because live data references them:

| Contract | Value | Referenced by |
|---|---|---|
| Temporal namespace / task queue | `codex-monitor` / `codex-monitor-v1` | running executions, worker |
| Workflow types | `codex-monitor.v1.{MonitorWorkflow,WakeDispatcherWorkflow}` | event histories (replay) |
| Workflow ids | `monitor:v1:…`, `wake:v1:…` | dispatcher singleton per task |
| Adapter protocol | `codex-monitor/v1` | every registered adapter |
| Desktop queue id namespace | `codex-monitor:` (uuid5 source) | retries of queued wakes |
| Legacy marker | `[codex-monitor-event:…]` | delivered history, still matched |

### Proposed V2 migration for Temporal names

Temporal cannot rename a workflow type, queue or namespace of a running
execution, so the only safe path is side-by-side versions and a drain:

1. **Introduce V2 next to V1.** Add namespace `rooster` (`start-dev` accepts
   several `--namespace`), task queue `rooster-v2`, types
   `rooster.v2.MonitorWorkflow` / `rooster.v2.WakeDispatcherWorkflow` and ids
   `monitor:v2:` / `wake:v2:`. The worker process runs two Temporal workers:
   V1 (old namespace/queue/types, code frozen) and V2.
2. **Route by id.** New monitors start in V2 and signal a V2 dispatcher. The
   control plane resolves the namespace from the id prefix for get, list,
   pause, resume, cancel and `retry_wake`, and lists both versions.
3. **Serialize delivery across versions.** For one task a V1 and a V2
   dispatcher can coexist; take the existing per-task flock around every
   delivery (Desktop queue writes included) so they never interleave the
   whole-queue replacement.
4. **Version the adapter protocol separately.** Registry entries gain
   `protocol` (default `codex-monitor/v1`); the built-in templates accept both
   ids and new registrations default to `rooster/v1`. No user adapter breaks.
5. **Drain V1.** When no `codex-monitor.v1.MonitorWorkflow` is running and V1
   dispatchers hold no `QUEUED`/`UNKNOWN` events, terminate the idle V1
   dispatchers (their loops never complete), then drop the V1 worker in the
   following release. History stays in SQLite under the old namespace.
6. **Rollback rule.** Before the first V2 execution exists, rollback to a
   V1-only release is free; afterwards any rollback target must still register
   the V2 worker, or V2 executions stall.

Gates: replay tests of recorded V1 histories against the dual worker, a live
mixed-version wake on the same task, and a drain dry run listing what would be
terminated.

## Evolution and rollback

Workflow names and task queue contain `v1`. An incompatible workflow change must introduce V2 names and keep a V1 worker until old executions close. Wire dataclasses carry `schema_version`.

Every release is named by a canonical source digest and never edited in place.
Generated workspace directories such as `.venv`, `.git` and caches are excluded
from both the digest and immutable copy. Installation builds and health-checks a
release before registering MCP and its skill. Failure restores the previous
`current` and global skill symlinks. After a successful transaction, bounded
retention keeps the active release plus the newest rollback by default; pruning
accepts only direct child directories with a matching immutable manifest and
reports any cleanup failure without rolling back a healthy deployment. Uninstall
removes both registrations but retains state.

Remote/24×7 operation is out of scope for V1. It requires production Temporal, a continuously available worker, authenticated remote Codex transport and a new threat model.

## Review hardening, 2026-09-09

- Stable launcher uses isolated Python (`-I`) so workspace packages and PYTHONPATH cannot shadow the installed control plane; cwd remains available as workspace data.
- MCP diagnostics expose loaded source, PID, loaded release and active release separately. Updating `current` does not reconnect an already running stdio process.
- Worker heartbeat includes its runtime source; readiness requires a live PID, finite recent timestamp and source inside the active release. Service reload removes the previous heartbeat after unload. Rollback snapshots actual launchd-loaded flags rather than nonexistent BackendStatus fields. Installation refuses an operator-disabled backend; only explicit enable can lift the stop.
- Bounded subprocess execution includes stdin backpressure and process exit after stdout/stderr close. Timeout/output overflow kills the isolated process group and closes pipes.
- Detached runners inherit a per-task file lock under `state/wake-processes/thread-<sha256>.lock`. It remains held after the delivery activity returns or crashes, and the OS releases it when the runner exits. Empty lock files are coordination artifacts, not lifecycle truth. Legacy runners predating this lock need to finish before relying on that guarantee.
- The Desktop whole-queue replacement API has no CAS/atomic append. Concurrent user queue writes can race. This remains an upstream limitation, not a solved property of per-task dispatcher serialization. Socket/protocol failure no longer proves no owner and cannot authorize direct fallback.
- The log adapter tracks device/inode, bounded offset and a 2048-byte reread overlap; it does not persist log text in its cursor. Longer cross-boundary regex spans and in-place same-inode replacement remain limitations. New process attempts need unique log paths and explicit generation increments.

See `docs/runbook.md` for release, reconnect, and rollback operations.
