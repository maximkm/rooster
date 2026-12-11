"""Global FastMCP control plane for Rooster durable monitors."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context

from . import APP_NAME, __version__
from .adapters.json_exec import preflight_json_adapter
from .antigravity_transport import (
    antigravity_transport_snapshot,
    hold_antigravity_presence,
)
from .backend import (
    BackendStatus,
    ensure_backend,
    inspect_backend,
    worker_heartbeat_age,
)
from .claude_transport import hold_session_presence, transport_snapshot
from .desktop_ipc import probe_desktop_ipc
from .ids import (
    antigravity_conversation_id,
    antigravity_thread_id,
    claude_session_id,
    claude_thread_id,
    make_monitor_id,
    validate_subject_id,
    validate_thread_id,
)
from .models import MonitorSpec, ObserveRequest
from .presets import (
    build_endpoint_ready_config,
    build_file_change_config,
    build_git_ref_config,
    build_github_actions_config,
    build_github_pr_config,
    build_http_json_config,
    build_jira_issue_config,
    build_k8s_job_config,
    build_log_regex_config,
    build_process_exit_config,
    monitor_preset_catalog,
)
from .process import run_capped_process
from .redaction import redact_text
from .service import (
    connect_temporal,
    get_monitor_state,
    list_monitor_states,
    monitor_view,
    retry_wake_event,
    signal_monitor,
    start_monitor,
)
from .settings import Settings
from .validation import (
    normalize_deadline,
    normalize_poll_interval,
    utc_now,
    validate_config,
)
from .yql_contract import (
    allowed_yql_proxies,
    default_yql_proxy,
    validate_yql_proxy,
)

READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
CONTROL = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}
STOP_CONTROL = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": True,
    "openWorldHint": False,
}

mcp = FastMCP(APP_NAME, version=__version__)
_startup_status: BackendStatus | None = None


def _fail(message: str) -> NoReturn:
    raise ToolError(message)


def _caller_thread_id() -> str | None:
    """Resolve host-supplied identity without trusting model tool arguments."""
    current = os.environ.get("CODEX_THREAD_ID")
    try:
        request = get_context().request_context
    except RuntimeError:
        request = None
    raw_meta = request.meta if request else None
    if isinstance(raw_meta, dict):
        meta = raw_meta
    elif raw_meta is not None and hasattr(raw_meta, "model_dump"):
        meta = raw_meta.model_dump()
    else:
        meta = {}
    key = "x-codex-turn-metadata"
    if key in meta:
        metadata = meta[key]
        try:
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            if not isinstance(metadata, dict):
                raise ValueError("metadata must be an object")
            # Desktop supplies thread_id; older clients used threadId. session_id
            # identifies a host session and must never grant task ownership.
            identities = []
            for field in ("thread_id", "threadId"):
                if field in metadata:
                    value = metadata[field]
                    if not isinstance(value, str):
                        raise ValueError("invalid task identity type")
                    identities.append(validate_thread_id(value))
            if not identities or len(set(identities)) != 1:
                raise ValueError("missing or conflicting task identity")
            supplied = identities[0]
            if current and validate_thread_id(current) != supplied:
                raise ValueError("environment and request disagree")
            current = supplied
        except (ValueError, RecursionError):
            shape = type(metadata).__name__
            if isinstance(metadata, dict):
                shape += ", " + ", ".join(
                    f"{field}={type(metadata[field]).__name__}"
                    if field in metadata
                    else f"{field}=absent"
                    for field in ("threadId", "thread_id", "session_id")
                )
            _fail(f"invalid or conflicting Codex task context ({shape})")
    if current:
        try:
            return validate_thread_id(current)
        except ValueError:
            _fail("invalid Codex task context")
    return _claude_thread_id() or _antigravity_thread_id()


def _antigravity_thread_id() -> str | None:
    """Antigravity exports ANTIGRAVITY_CONVERSATION_ID to agent environments."""
    conversation_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if not conversation_id:
        return None
    try:
        thread_id = antigravity_thread_id(conversation_id)
    except ValueError:
        _fail("invalid Antigravity conversation context")
    try:
        hold_antigravity_presence(conversation_id, Settings.from_env())
    except OSError:
        pass
    return thread_id


def _claude_thread_id() -> str | None:
    """Claude Code exports its session id to every MCP server it spawns.

    Codex identity wins when both exist (Codex launched inside Claude Code owns
    the MCP process). The model cannot set the parent environment, so this
    carries the same trust as the legacy CODEX_THREAD_ID route.
    """
    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session_id:
        return None
    try:
        thread_id = claude_thread_id(session_id)
    except ValueError:
        _fail("invalid Claude Code session context")
    try:
        hold_session_presence(session_id, Settings.from_env())
    except OSError:
        # Presence only narrows headless fallback; it never grants identity.
        pass
    return thread_id


def _current_thread_id(target_thread_id: str | None = None) -> str:
    current = _caller_thread_id()
    if not current:
        _fail(
            "SETUP_REQUIRED: task context is missing; Codex must supply "
            "x-codex-turn-metadata or CODEX_THREAD_ID, Claude Code CLAUDE_CODE_SESSION_ID, "
            "or Antigravity ANTIGRAVITY_CONVERSATION_ID"
        )
    try:
        current = validate_thread_id(current)
        if (
            target_thread_id is not None
            and validate_thread_id(target_thread_id) != current
        ):
            _fail(
                "cross-task wake is disabled in v1; target_thread_id must match this task"
            )
        return current
    except ValueError as exc:
        _fail(str(exc))


def _runtime_snapshot(
    settings: Settings, *, module_file: Path | None = None
) -> dict[str, Any]:
    source = (module_file or Path(__file__)).resolve()
    loaded = next(
        (parent for parent in source.parents if (parent / "release.json").is_file()),
        None,
    )
    active = (settings.data_dir / "current").resolve()
    return {
        "version": __version__,
        "pid": os.getpid(),
        "loaded_source": str(source),
        "loaded_release_id": loaded.name if loaded else None,
        "active_release_id": active.name if active.is_dir() else None,
        "reconnect_required": loaded != active if loaded else None,
    }


def _wake_transport_snapshot(
    settings: Settings, thread_id: str | None = None
) -> dict[str, Any]:
    if thread_id is None:
        thread_id = _caller_thread_id()
    session_id = claude_session_id(thread_id) if thread_id else None
    if session_id is not None:
        return transport_snapshot(session_id, settings)
    agy_id = antigravity_conversation_id(thread_id) if thread_id else None
    if agy_id is not None:
        return antigravity_transport_snapshot(agy_id, settings)
    originator = os.environ.get("CODEX_INTERNAL_ORIGINATOR_OVERRIDE")
    try:
        result = run_capped_process(
            [settings.codex_bin, "--version"],
            timeout_sec=5,
            max_stdout_bytes=256,
            max_stderr_bytes=256,
        )
        codex_version = result.stdout.decode("utf-8", errors="replace").strip()
    except OSError as exc:
        codex_version = redact_text(exc)
    desktop_probe = probe_desktop_ipc(settings, thread_id)
    if settings.codex_wake_mode == "app-server":
        return {
            "mode": "app-server",
            "codex_version": codex_version,
            "originator": originator,
            "desktop_active_writer_supported": False,
            "desktop_ipc": desktop_probe.to_dict(),
            "app_server_fallback": True,
            "ready": True,
            "detail": (
                "ROOSTER_CODEX_WAKE_MODE=app-server: wakes resume directly via Codex App Server "
                "(explicit CLI-only mode)"
            ),
        }
    desktop_owner_ready = (
        desktop_probe.owner_present is True and desktop_probe.queue_state_ready
    )
    ready = desktop_owner_ready or desktop_probe.owner_present is False
    if desktop_owner_ready:
        detail = (
            "Desktop IPC found the active task writer and its native follow-up queue; "
            "App Server remains the fallback for unloaded tasks"
        )
    elif not ready:
        detail = (
            "Desktop ownership or queue readiness is unknown; delivery fails closed until the live "
            "capability probe establishes ownership"
        )
    else:
        detail = (
            "Desktop IPC has no active owner; the App Server fallback is eligible and "
            "final delivery is verified per event"
        )
    return {
        "mode": "desktop-ipc+app-server-fallback",
        "codex_version": codex_version,
        "originator": originator,
        "desktop_active_writer_supported": desktop_owner_ready,
        "desktop_ipc": desktop_probe.to_dict(),
        "app_server_fallback": True,
        "private_contract": "thread-follower-set-queued-follow-ups-state/v1",
        "mcp_events": {
            "server_command": f'"{_launcher(settings)}" serve-events',
            "supported_clients": ["mcp-events-http"],
            "local_stdio_codex_supported": False,
            "note": (
                "MCP Events requires a Streamable HTTP / MCP 2.0 endpoint and HTTPS "
                "webhook callbacks; local stdio Codex uses desktop-ipc + app-server-fallback."
            ),
        },
        "ready": ready,
        "detail": detail,
    }


async def _ready() -> tuple[Settings, Any]:
    settings = Settings.from_env()
    status = await asyncio.to_thread(ensure_backend, settings)
    if not status.ready:
        _fail(f"BACKEND_UNAVAILABLE: {status.detail}; run rooster doctor")
    try:
        return settings, await connect_temporal(settings)
    except Exception as exc:
        _fail(f"BACKEND_UNAVAILABLE: {redact_text(exc)}")


def _spec(
    *,
    adapter_type: str,
    adapter_name: str,
    subject_id: str,
    config: dict[str, Any],
    poll_interval_sec: int,
    deadline_at: str | None,
    generation: int,
    target_thread_id: str | None,
) -> MonitorSpec:
    thread_id = _current_thread_id(target_thread_id)
    if (
        isinstance(generation, bool)
        or not isinstance(generation, int)
        or not 1 <= generation <= 1_000_000
    ):
        _fail("generation must be an integer between 1 and 1000000")
    try:
        subject_id = validate_subject_id(subject_id)
        config = validate_config(config)
        interval = normalize_poll_interval(poll_interval_sec)
        deadline = normalize_deadline(deadline_at)
        monitor_id = make_monitor_id(
            thread_id=thread_id,
            adapter_type=adapter_type,
            adapter_name=adapter_name,
            subject_id=subject_id,
            generation=generation,
        )
    except ValueError as exc:
        _fail(str(exc))
    return MonitorSpec(
        schema_version=1,
        monitor_id=monitor_id,
        thread_id=thread_id,
        workspace_cwd=str(Path.cwd().resolve()),
        adapter_type=adapter_type,
        adapter_name=adapter_name,
        subject_id=subject_id,
        config=config,
        poll_interval_sec=interval,
        deadline_at=deadline,
        generation=generation,
        created_at=utc_now().isoformat().replace("+00:00", "Z"),
        permission_profile=os.environ.get("CODEX_PERMISSION_PROFILE"),
    )


def _launcher(settings: Settings) -> str:
    return str(settings.launcher)


def _with_wake_hint(view: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Claude Code and Antigravity receive durable wakes through an armed background waiter."""
    thread_id = view["spec"]["thread_id"]
    if claude_session_id(thread_id) is not None:
        view["claude_wake"] = {
            "run_background": f'"{_launcher(settings)}" wait',
            "note": "Start once in the background (no timeout); it exits on the "
            "next event, after which re-arm while monitors remain active.",
        }
    elif antigravity_conversation_id(thread_id) is not None:
        view["antigravity_wake"] = {
            "run_background": f'"{_launcher(settings)}" wait',
            "note": "Run via `run_command` with WaitMsBeforeAsync=500; it stays "
            "silent while idle and exits on the next event to wake this chat.",
        }
    return view


async def _owned_state(client: Any, monitor_id: str):
    try:
        state = await get_monitor_state(client, monitor_id)
    except Exception as exc:
        _fail(f"monitor lookup failed: {redact_text(exc)}")
    if state.spec.thread_id != _current_thread_id():
        _fail("monitor belongs to another task")
    return state


@mcp.tool(annotations=READ_ONLY)
async def monitor_context() -> dict[str, Any]:
    """Return current task identity, workspace, and durable backend readiness."""
    settings = Settings.from_env()
    thread_id = _caller_thread_id()
    status, transport = await asyncio.gather(
        asyncio.to_thread(inspect_backend, settings),
        asyncio.to_thread(_wake_transport_snapshot, settings, thread_id),
    )
    return {
        "runtime": _runtime_snapshot(settings),
        "thread_id": thread_id,
        "workspace_cwd": str(Path.cwd().resolve()),
        "permission_profile": os.environ.get("CODEX_PERMISSION_PROFILE"),
        "backend": status.to_dict(),
        "wake_transport": transport,
    }


@mcp.tool(annotations=READ_ONLY)
async def list_monitor_presets() -> list[dict[str, Any]]:
    """List curated monitor presets, their intended use, required inputs, and defaults."""
    return monitor_preset_catalog()


@mcp.tool(annotations=CONTROL)
async def create_yql_monitor(
    query_id: str,
    proxy: str | None = None,
    poll_interval_sec: int = 30,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Durably monitor one existing YQL query and wake this task on terminal/degraded state."""
    try:
        resolved_proxy = validate_yql_proxy(
            proxy or default_yql_proxy(), allowed_yql_proxies()
        )
    except ValueError as exc:
        _fail(str(exc))
    spec = _spec(
        adapter_type="yql",
        adapter_name="yql",
        subject_id=query_id,
        config={"proxy": resolved_proxy},
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )
    settings, client = await _ready()
    try:
        state = await start_monitor(client, spec, settings)
        return _with_wake_hint(await monitor_view(client, state), settings)
    except Exception as exc:
        _fail(redact_text(exc))


async def _create_json_monitor(
    *,
    adapter_name: str,
    subject_id: str,
    config: dict[str, Any],
    poll_interval_sec: int = 30,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None,
) -> dict[str, Any]:
    spec = _spec(
        adapter_type="json",
        adapter_name=adapter_name,
        subject_id=subject_id,
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )
    settings, client = await _ready()
    try:
        await asyncio.to_thread(
            preflight_json_adapter,
            ObserveRequest(spec=spec, attempt=0, cursor={}),
            settings,
        )
        state = await start_monitor(client, spec, settings)
        return _with_wake_hint(await monitor_view(client, state), settings)
    except Exception as exc:
        _fail(redact_text(exc))


@mcp.tool(annotations=CONTROL)
async def create_http_json_monitor(
    subject_id: str,
    url: str,
    status_path: str = "status",
    pending_values: list[str] | None = None,
    success_values: list[str] | None = None,
    failed_values: list[str] | None = None,
    cancelled_values: list[str] | None = None,
    anomaly_values: list[str] | None = None,
    case_insensitive: bool = True,
    timeout_sec: int = 10,
    label: str | None = None,
    poll_interval_sec: int = 30,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: monitor one read-only HTTP JSON status field with common lifecycle defaults."""
    try:
        config = build_http_json_config(
            subject_id=subject_id,
            url=url,
            status_path=status_path,
            pending_values=pending_values,
            success_values=success_values,
            failed_values=failed_values,
            cancelled_values=cancelled_values,
            anomaly_values=anomaly_values,
            case_insensitive=case_insensitive,
            timeout_sec=timeout_sec,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    return await _create_json_monitor(
        adapter_name="http-json",
        subject_id=subject_id,
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_log_monitor(
    subject_id: str,
    file: str,
    success_patterns: list[str] | None = None,
    failure_patterns: list[str] | None = None,
    cancel_patterns: list[str] | None = None,
    anomaly_patterns: list[str] | None = None,
    label: str | None = None,
    poll_interval_sec: int = 30,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: incrementally watch a local UTF-8 log for explicit terminal regexes."""
    try:
        config = build_log_regex_config(
            subject_id=subject_id,
            file=file,
            success_patterns=success_patterns,
            failure_patterns=failure_patterns,
            cancel_patterns=cancel_patterns,
            anomaly_patterns=anomaly_patterns,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    return await _create_json_monitor(
        adapter_name="log-regex",
        subject_id=subject_id,
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_jira_monitor(
    issue_key: str,
    base_url: str | None = None,
    watch_comments: bool = True,
    watch_status: bool = True,
    watch_assignee: bool = False,
    target_statuses: list[str] | None = None,
    failure_statuses: list[str] | None = None,
    cancel_statuses: list[str] | None = None,
    any_status_change: bool = False,
    ignore_authors: list[str] | None = None,
    authors: list[str] | None = None,
    comment_pattern: str | None = None,
    bypass_proxy: bool = False,
    timeout_sec: int = 10,
    label: str | None = None,
    poll_interval_sec: int = 60,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: watch a Jira issue for new comments, status transitions, or assignee changes."""
    try:
        config = build_jira_issue_config(
            issue_key=issue_key,
            base_url=base_url,
            watch_comments=watch_comments,
            watch_status=watch_status,
            watch_assignee=watch_assignee,
            target_statuses=target_statuses,
            failure_statuses=failure_statuses,
            cancel_statuses=cancel_statuses,
            any_status_change=any_status_change,
            ignore_authors=ignore_authors,
            authors=authors,
            comment_pattern=comment_pattern,
            bypass_proxy=bypass_proxy,
            timeout_sec=timeout_sec,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    return await _create_json_monitor(
        adapter_name="jira-issue",
        subject_id=issue_key.strip(),
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_file_monitor(
    subject_id: str,
    path: str,
    mode: str = "exists",
    min_bytes: int | None = None,
    hash_content: bool = True,
    label: str | None = None,
    poll_interval_sec: int = 30,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: watch a local file or directory inside the workspace for exists/missing/modified/size_at_least."""
    try:
        config = build_file_change_config(
            subject_id=subject_id,
            path=path,
            mode=mode,
            min_bytes=min_bytes,
            hash_content=hash_content,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    return await _create_json_monitor(
        adapter_name="file-change",
        subject_id=subject_id,
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_github_pr_monitor(
    repo: str,
    pr_number: int,
    watch_merge_or_close: bool = True,
    watch_reviews: bool = True,
    watch_comments: bool = True,
    watch_checks: bool = False,
    ignore_authors: list[str] | None = None,
    timeout_sec: int = 12,
    label: str | None = None,
    poll_interval_sec: int = 60,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: watch a GitHub Pull Request for reviews, comments, CI checks, or merge/close."""
    try:
        config = build_github_pr_config(
            repo=repo,
            pr_number=pr_number,
            watch_merge_or_close=watch_merge_or_close,
            watch_reviews=watch_reviews,
            watch_comments=watch_comments,
            watch_checks=watch_checks,
            ignore_authors=ignore_authors,
            timeout_sec=timeout_sec,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    return await _create_json_monitor(
        adapter_name="github-pr",
        subject_id=f"{repo.strip()}#{pr_number}",
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_github_actions_monitor(
    repo: str,
    run_id: int | None = None,
    branch: str | None = None,
    workflow: str | None = None,
    timeout_sec: int = 12,
    label: str | None = None,
    poll_interval_sec: int = 30,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: watch a GitHub Actions workflow run until completion, failure, or cancellation."""
    try:
        config = build_github_actions_config(
            repo=repo,
            run_id=run_id,
            branch=branch,
            workflow=workflow,
            timeout_sec=timeout_sec,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    subject = (
        f"{repo.strip()}#run-{run_id}"
        if run_id is not None
        else f"{repo.strip()}:{workflow or branch}"
    )
    return await _create_json_monitor(
        adapter_name="github-actions",
        subject_id=subject,
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_process_monitor(
    subject_id: str,
    pid: int,
    exit_code_file: str | None = None,
    log_file: str | None = None,
    expected_start_time: str | None = None,
    label: str | None = None,
    poll_interval_sec: int = 15,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: watch a local OS PID until it exits (with PID-reuse protection and optional log tail)."""
    try:
        config = build_process_exit_config(
            subject_id=subject_id,
            pid=pid,
            exit_code_file=exit_code_file,
            log_file=log_file,
            expected_start_time=expected_start_time,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    return await _create_json_monitor(
        adapter_name="process-exit",
        subject_id=subject_id,
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_endpoint_monitor(
    subject_id: str,
    target: str,
    expected_status: list[int] | None = None,
    body_regex: str | None = None,
    timeout_sec: int = 5,
    label: str | None = None,
    poll_interval_sec: int = 15,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: wait for a TCP port (host:port) or HTTP(S) health endpoint to become ready."""
    try:
        config = build_endpoint_ready_config(
            subject_id=subject_id,
            target=target,
            expected_status=expected_status,
            body_regex=body_regex,
            timeout_sec=timeout_sec,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    return await _create_json_monitor(
        adapter_name="endpoint-ready",
        subject_id=subject_id,
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_git_monitor(
    ref: str,
    remote: str = "origin",
    mode: str = "changed",
    expected_sha: str | None = None,
    timeout_sec: int = 12,
    label: str | None = None,
    poll_interval_sec: int = 30,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: watch a Git remote branch or tag for new commits, tag creation, or expected SHA."""
    try:
        config = build_git_ref_config(
            ref=ref,
            remote=remote,
            mode=mode,
            expected_sha=expected_sha,
            timeout_sec=timeout_sec,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    return await _create_json_monitor(
        adapter_name="git-ref",
        subject_id=f"{remote.strip()}:{ref.strip()}"[:120],
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_k8s_monitor(
    name: str,
    kind: str = "job",
    namespace: str = "default",
    context: str | None = None,
    wait_ready: bool = False,
    timeout_sec: int = 12,
    label: str | None = None,
    poll_interval_sec: int = 30,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Preset: watch a Kubernetes Job or Pod for completion, Ready state, failure, or CrashLoopBackOff."""
    try:
        config = build_k8s_job_config(
            name=name,
            kind=kind,
            namespace=namespace,
            context=context,
            wait_ready=wait_ready,
            timeout_sec=timeout_sec,
            label=label,
        )
    except ValueError as exc:
        _fail(str(exc))
    return await _create_json_monitor(
        adapter_name="k8s-job",
        subject_id=f"{namespace.strip()}/{kind.lower()}/{name.strip()}"[:120],
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=CONTROL)
async def create_json_monitor(
    adapter_name: str,
    subject_id: str,
    config: dict[str, Any],
    poll_interval_sec: int = 30,
    deadline_at: str | None = None,
    generation: int = 1,
    target_thread_id: str | None = None,
) -> dict[str, Any]:
    """Advanced: run one explicitly registered JSON adapter; prefer a typed preset when available."""
    return await _create_json_monitor(
        adapter_name=adapter_name,
        subject_id=subject_id,
        config=config,
        poll_interval_sec=poll_interval_sec,
        deadline_at=deadline_at,
        generation=generation,
        target_thread_id=target_thread_id,
    )


@mcp.tool(annotations=READ_ONLY)
async def get_monitor(monitor_id: str) -> dict[str, Any]:
    """Get lifecycle, observation, and merged wake-delivery state for one monitor."""
    _, client = await _ready()
    state = await _owned_state(client, monitor_id)
    return await monitor_view(client, state)


@mcp.tool(annotations=READ_ONLY)
async def list_monitors(
    state: str | None = None, monitor_type: str | None = None
) -> list[dict[str, Any]]:
    """List monitors owned by this task, optionally filtering lifecycle/observation and adapter type."""
    _, client = await _ready()
    current = _current_thread_id()
    items = []
    for item in await list_monitor_states(client):
        if item.spec.thread_id != current:
            continue
        if state and state.upper() not in {item.lifecycle, item.observation}:
            continue
        if monitor_type and item.spec.adapter_type != monitor_type.lower():
            continue
        items.append(await monitor_view(client, item))
    return items


async def _signal_owned(monitor_id: str, signal_name: str) -> dict[str, Any]:
    _, client = await _ready()
    await _owned_state(client, monitor_id)
    try:
        updated = await signal_monitor(client, monitor_id, signal_name)
        return await monitor_view(client, updated)
    except Exception as exc:
        _fail(redact_text(exc))


@mcp.tool(annotations=CONTROL)
async def pause_monitor(monitor_id: str) -> dict[str, Any]:
    """Pause observations without deleting durable state or extending the deadline."""
    return await _signal_owned(monitor_id, "pause")


@mcp.tool(annotations=CONTROL)
async def resume_monitor(monitor_id: str) -> dict[str, Any]:
    """Resume a paused monitor with its original deadline."""
    return await _signal_owned(monitor_id, "resume")


@mcp.tool(annotations=STOP_CONTROL)
async def cancel_monitor(monitor_id: str) -> dict[str, Any]:
    """Stop one monitor without waking the task for the operator-initiated cancellation."""
    return await _signal_owned(monitor_id, "cancel")


@mcp.tool(annotations=CONTROL)
async def retry_wake(event_id: str) -> dict[str, Any]:
    """Retry a retained UNKNOWN/FAILED event for the current task; other states fail closed."""
    _, client = await _ready()
    try:
        dispatcher = await retry_wake_event(client, _current_thread_id(), event_id)
        return asdict(dispatcher)
    except Exception as exc:
        _fail(redact_text(exc))


@mcp.tool(annotations=READ_ONLY)
async def doctor() -> dict[str, Any]:
    """Diagnose setup, Temporal, worker heartbeat, Codex/YT binaries, and task context."""
    settings = Settings.from_env()
    thread_id = _caller_thread_id()
    status, heartbeat_age, transport = await asyncio.gather(
        asyncio.to_thread(inspect_backend, settings),
        asyncio.to_thread(worker_heartbeat_age, settings),
        asyncio.to_thread(_wake_transport_snapshot, settings, thread_id),
    )
    return {
        "version": __version__,
        "runtime": _runtime_snapshot(settings),
        "backend": status.to_dict(),
        "thread_id_present": bool(thread_id),
        "permission_profile_present": bool(os.environ.get("CODEX_PERMISSION_PROFILE")),
        "workspace_exists": Path.cwd().exists(),
        "codex_bin": settings.codex_bin,
        "yt_bin": settings.yt_bin,
        "adapter_registry_exists": settings.registry_file.exists(),
        "worker_heartbeat_age_sec": heartbeat_age,
        "wake_transport": transport,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def main() -> None:
    mcp.run(show_banner=False)


if __name__ == "__main__":
    main()
