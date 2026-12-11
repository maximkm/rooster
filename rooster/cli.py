"""Operator CLI for installation, stop/recovery, and adapter registration."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from dataclasses import asdict
from pathlib import Path

from .adapters.registry import AdapterRegistry
from .install import (
    disable_global,
    enable_global,
    install_antigravity,
    install_claude,
    install_codex,
    install_global,
    installation_status,
    preflight_install,
    preflight_runtime,
    prune_releases,
    register_adapter,
    source_project_dir,
    uninstall_antigravity,
    uninstall_claude,
    uninstall_codex,
    uninstall_global,
)
from .settings import Settings


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _adapter_init(template_name: str, destination: Path) -> None:
    templates = {
        "http-json": "http_json.py",
        "log-regex": "log_regex.py",
        "jira-issue": "jira_issue.py",
        "file-change": "file_change.py",
        "github-pr": "github_pr.py",
        "github-actions": "github_actions.py",
        "process-exit": "process_exit.py",
        "endpoint-ready": "endpoint_ready.py",
        "git-ref": "git_ref.py",
        "k8s-job": "k8s_job.py",
    }
    filename = templates[template_name]
    candidates = (
        source_project_dir() / "templates" / filename,
        Path(__file__).resolve().parent / "_templates" / filename,
    )
    source = next((p for p in candidates if p.is_file()), candidates[0])
    destination = destination.expanduser().resolve()
    if destination.exists():
        raise RuntimeError(f"refusing to overwrite existing file: {destination}")
    if not destination.parent.is_dir():
        raise RuntimeError(f"destination parent does not exist: {destination.parent}")
    shutil.copy2(source, destination)
    destination.chmod(0o755)


def _wait(args: argparse.Namespace) -> int:
    from .antigravity_transport import run_antigravity_waiter
    from .claude_transport import run_waiter
    from .ids import validate_antigravity_conversation_id, validate_claude_session_id

    settings = Settings.from_env()
    launcher = settings.launcher
    hint = (
        "(rooster waiter exited. If monitors remain active, run "
        f'"{launcher}" wait again in the background.)'
    )
    # Explicit CLI flags always take precedence over ambient environment vars.
    session = args.session
    conversation = args.conversation
    if not session and not conversation:
        session = os.environ.get("CLAUDE_CODE_SESSION_ID")
        conversation = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if session:
        return run_waiter(
            validate_claude_session_id(session),
            settings,
            output=sys.stdout,
            poll_interval_sec=max(0.2, args.poll_interval),
            timeout_sec=args.timeout,
            rearm_hint=hint,
        )
    if conversation:
        return run_antigravity_waiter(
            validate_antigravity_conversation_id(conversation),
            settings,
            output=sys.stdout,
            poll_interval_sec=max(0.2, args.poll_interval),
            timeout_sec=args.timeout,
            rearm_hint=hint,
        )
    raise RuntimeError(
        "no Claude Code session or Antigravity conversation: pass --session / "
        "--conversation or run inside Claude Code / Antigravity"
    )


def _add_watch_parser(sub: argparse._SubParsersAction) -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--interval", type=int, default=30, help="poll seconds")
    common.add_argument("--for", dest="duration", default="24h", help="e.g. 90m, 6h")
    common.add_argument("--label", help="short name shown in the wake event")
    common.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="emit the terminal event as JSON instead of a wake prompt",
    )
    watch = sub.add_parser(
        "watch",
        help="poll one source in the foreground (no Temporal) and exit with one event",
    )
    kinds = watch.add_subparsers(dest="watch_kind", required=True)
    yql = kinds.add_parser("yql", parents=[common], help="YQL Query Tracker query")
    yql.add_argument("query_id")
    yql.add_argument(
        "--proxy",
        default=None,
        help="Allowlisted YTsaurus proxy hostname (default: $ROOSTER_YQL_DEFAULT_PROXY)",
    )
    http = kinds.add_parser("http", parents=[common], help="HTTP JSON status field")
    http.add_argument("subject_id")
    http.add_argument("url")
    http.add_argument("--status-path", default="status")
    for group in ("pending", "success", "failed", "cancelled", "anomaly"):
        http.add_argument(f"--{group}", action="append", dest=f"{group}_values")
    http.add_argument("--case-sensitive", action="store_true")
    log = kinds.add_parser("log", parents=[common], help="regexes in a local log")
    log.add_argument("subject_id")
    log.add_argument("file")
    for group in ("success", "failure", "cancel", "anomaly"):
        log.add_argument(f"--{group}", action="append", dest=f"{group}_patterns")
    command = kinds.add_parser(
        "cmd",
        parents=[common],
        help="run a probe command each poll and match regexes in its stdout",
    )
    command.add_argument("subject_id")
    for group in ("success", "failure", "cancel", "anomaly"):
        command.add_argument(f"--{group}", action="append", dest=f"{group}_patterns")
    command.epilog = "The probe argv follows `--`, after all options."
    adapter = kinds.add_parser(
        "json", parents=[common], help="explicitly registered JSON adapter"
    )
    adapter.add_argument("adapter_name")
    adapter.add_argument("subject_id")
    adapter.add_argument("--config", default="{}", help="adapter config as JSON")

    jira = kinds.add_parser(
        "jira", parents=[common], help="Jira issue comments, status, or assignee"
    )
    jira.set_defaults(interval=60)
    jira.add_argument("issue_key", help="Jira issue key, e.g. PROJ-1234")
    jira.add_argument("--base-url", help="Jira base URL (default: $JIRA_URL)")
    jira.add_argument("--no-comments", action="store_true")
    jira.add_argument("--no-status", action="store_true")
    jira.add_argument("--watch-assignee", action="store_true")
    jira.add_argument("--any-status-change", action="store_true")
    jira.add_argument("--target-status", action="append", dest="target_statuses")
    jira.add_argument("--failure-status", action="append", dest="failure_statuses")
    jira.add_argument("--cancel-status", action="append", dest="cancel_statuses")
    jira.add_argument("--ignore-author", action="append", dest="ignore_authors")
    jira.add_argument("--author", action="append", dest="authors")
    jira.add_argument("--comment-pattern")
    jira.add_argument("--bypass-proxy", action="store_true")

    file_watch = kinds.add_parser(
        "file", parents=[common], help="local file or directory change"
    )
    file_watch.add_argument("subject_id")
    file_watch.add_argument("path")
    file_watch.add_argument(
        "--mode",
        choices=["exists", "missing", "modified", "size_at_least"],
        default="exists",
    )
    file_watch.add_argument("--min-bytes", type=int)
    file_watch.add_argument("--no-hash", action="store_true")

    pr = kinds.add_parser(
        "pr", parents=[common], help="GitHub PR reviews, comments, checks, or merge"
    )
    pr.set_defaults(interval=60)
    pr.add_argument("repo", help="GitHub repository in owner/name format")
    pr.add_argument("pr_number", type=int)
    pr.add_argument("--no-merge", action="store_true")
    pr.add_argument("--no-reviews", action="store_true")
    pr.add_argument("--no-comments", action="store_true")
    pr.add_argument("--watch-checks", action="store_true")
    pr.add_argument("--ignore-author", action="append", dest="ignore_authors")

    ci = kinds.add_parser(
        "ci", parents=[common], help="GitHub Actions workflow run completion"
    )
    ci.add_argument("repo", help="GitHub repository in owner/name format")
    ci.add_argument("--run-id", type=int)
    ci.add_argument("--branch")
    ci.add_argument("--workflow")

    pid = kinds.add_parser(
        "pid", parents=[common], help="local process PID exit (with PID-reuse guard)"
    )
    pid.set_defaults(interval=15)
    pid.add_argument("subject_id")
    pid.add_argument("pid", type=int)
    pid.add_argument("--exit-code-file")
    pid.add_argument("--log-file")

    ready = kinds.add_parser(
        "ready", parents=[common], help="TCP port or HTTP(S) endpoint readiness"
    )
    ready.set_defaults(interval=15)
    ready.add_argument("subject_id")
    ready.add_argument("target", help="http(s)://... URL or host:port")
    ready.add_argument(
        "--status",
        type=int,
        action="append",
        dest="expected_status",
        help="expected HTTP status code (default: 200)",
    )
    ready.add_argument("--body-regex")

    git_w = kinds.add_parser(
        "git", parents=[common], help="Git remote branch or tag update"
    )
    git_w.add_argument("ref", help="branch or tag ref (e.g. main, refs/tags/v1.0.0)")
    git_w.add_argument("--remote", default="origin")
    git_w.add_argument(
        "--mode", choices=["changed", "exists", "matches"], default="changed"
    )
    git_w.add_argument("--expected-sha")

    k8s_w = kinds.add_parser(
        "k8s", parents=[common], help="Kubernetes Job or Pod lifecycle via kubectl"
    )
    k8s_w.add_argument("name", help="Job or Pod resource name")
    k8s_w.add_argument("--kind", choices=["job", "pod"], default="job")
    k8s_w.add_argument("--namespace", "-n", default="default")
    k8s_w.add_argument("--context")
    k8s_w.add_argument("--wait-ready", action="store_true")


def _watch_target(args: argparse.Namespace):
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
    )
    from .watch import WatchTarget
    from .yql_contract import (
        allowed_yql_proxies,
        default_yql_proxy,
        validate_yql_proxy,
    )

    if args.watch_kind == "yql":
        proxy = validate_yql_proxy(
            args.proxy or default_yql_proxy(), allowed_yql_proxies()
        )
        return WatchTarget("yql", "yql", args.query_id, {"proxy": proxy})
    if args.watch_kind == "http":
        config = build_http_json_config(
            subject_id=args.subject_id,
            url=args.url,
            status_path=args.status_path,
            pending_values=args.pending_values,
            success_values=args.success_values,
            failed_values=args.failed_values,
            cancelled_values=args.cancelled_values,
            anomaly_values=args.anomaly_values,
            case_insensitive=not args.case_sensitive,
            label=args.label,
        )
        return WatchTarget("json", "http-json", args.subject_id, config)
    if args.watch_kind == "log":
        config = build_log_regex_config(
            subject_id=args.subject_id,
            file=args.file,
            success_patterns=args.success_patterns,
            failure_patterns=args.failure_patterns,
            cancel_patterns=args.cancel_patterns,
            anomaly_patterns=args.anomaly_patterns,
            label=args.label,
        )
        return WatchTarget("json", "log-regex", args.subject_id, config)
    if args.watch_kind == "cmd":
        from .watch import build_command_config

        config = build_command_config(
            args.probe_argv,
            subject_id=args.subject_id,
            success_patterns=args.success_patterns,
            failure_patterns=args.failure_patterns,
            cancel_patterns=args.cancel_patterns,
            anomaly_patterns=args.anomaly_patterns,
            label=args.label,
        )
        return WatchTarget("command", "command", args.subject_id, config)
    if args.watch_kind == "jira":
        config = build_jira_issue_config(
            issue_key=args.issue_key,
            base_url=args.base_url,
            watch_comments=not args.no_comments,
            watch_status=not args.no_status,
            watch_assignee=args.watch_assignee,
            target_statuses=args.target_statuses,
            failure_statuses=args.failure_statuses,
            cancel_statuses=args.cancel_statuses,
            any_status_change=args.any_status_change,
            ignore_authors=args.ignore_authors,
            authors=args.authors,
            comment_pattern=args.comment_pattern,
            bypass_proxy=args.bypass_proxy,
            label=args.label,
        )
        return WatchTarget("json", "jira-issue", args.issue_key.strip(), config)
    if args.watch_kind == "file":
        config = build_file_change_config(
            subject_id=args.subject_id,
            path=args.path,
            mode=args.mode,
            min_bytes=args.min_bytes,
            hash_content=not args.no_hash,
            label=args.label,
        )
        return WatchTarget("json", "file-change", args.subject_id, config)
    if args.watch_kind == "pr":
        config = build_github_pr_config(
            repo=args.repo,
            pr_number=args.pr_number,
            watch_merge_or_close=not args.no_merge,
            watch_reviews=not args.no_reviews,
            watch_comments=not args.no_comments,
            watch_checks=args.watch_checks,
            ignore_authors=args.ignore_authors,
            label=args.label,
        )
        return WatchTarget(
            "json", "github-pr", f"{args.repo.strip()}#{args.pr_number}", config
        )
    if args.watch_kind == "ci":
        config = build_github_actions_config(
            repo=args.repo,
            run_id=args.run_id,
            branch=args.branch,
            workflow=args.workflow,
            label=args.label,
        )
        subject = (
            f"{args.repo.strip()}#run-{args.run_id}"
            if args.run_id is not None
            else f"{args.repo.strip()}:{args.workflow or args.branch}"
        )
        return WatchTarget("json", "github-actions", subject, config)
    if args.watch_kind == "pid":
        config = build_process_exit_config(
            subject_id=args.subject_id,
            pid=args.pid,
            exit_code_file=args.exit_code_file,
            log_file=args.log_file,
            label=args.label,
        )
        return WatchTarget("json", "process-exit", args.subject_id, config)
    if args.watch_kind == "ready":
        config = build_endpoint_ready_config(
            subject_id=args.subject_id,
            target=args.target,
            expected_status=args.expected_status,
            body_regex=args.body_regex,
            label=args.label,
        )
        return WatchTarget("json", "endpoint-ready", args.subject_id, config)
    if args.watch_kind == "git":
        config = build_git_ref_config(
            ref=args.ref,
            remote=args.remote,
            mode=args.mode,
            expected_sha=args.expected_sha,
            label=args.label,
        )
        return WatchTarget(
            "json", "git-ref", f"{args.remote.strip()}:{args.ref.strip()}"[:120], config
        )
    if args.watch_kind == "k8s":
        config = build_k8s_job_config(
            name=args.name,
            kind=args.kind,
            namespace=args.namespace,
            context=args.context,
            wait_ready=args.wait_ready,
            label=args.label,
        )
        return WatchTarget(
            "json",
            "k8s-job",
            f"{args.namespace.strip()}/{args.kind.lower()}/{args.name.strip()}"[:120],
            config,
        )
    config = json.loads(args.config)
    return WatchTarget("json", args.adapter_name, args.subject_id, config)


def _watch(args: argparse.Namespace) -> int:
    from .adapters import observe
    from .adapters.json_exec import observe_json_adapter, preflight_json_adapter
    from .models import ObserveRequest
    from .watch import build_spec, observe_command, parse_duration, run_watch

    settings = Settings.from_env()
    spec = build_spec(
        _watch_target(args),
        poll_interval_sec=args.interval,
        duration=parse_duration(args.duration),
        workspace_cwd=Path.cwd(),
    )
    allow_builtin = args.watch_kind != "json"
    if spec.adapter_type == "json":
        # Fail fast on a bad registration instead of degrading after minutes.
        preflight_json_adapter(
            ObserveRequest(spec=spec, attempt=0),
            settings,
            allow_builtin_fallback=allow_builtin,
        )
        observe_fn = lambda req, st: observe_json_adapter(  # noqa: E731
            req, st, allow_builtin_fallback=allow_builtin
        )
    elif spec.adapter_type == "command":
        observe_fn = observe_command
    else:
        observe_fn = observe
    return run_watch(
        spec,
        settings,
        output=sys.stdout,
        log=sys.stderr,
        observe_fn=observe_fn,
        json_output=bool(getattr(args, "json_output", False)),
    )


def _resolve_monitor_id(states: list, query: str) -> str:
    cleaned = query.strip()
    if not cleaned:
        raise RuntimeError("monitor_id must be a non-empty id or prefix")
    if any(s.spec.monitor_id == cleaned for s in states):
        return cleaned
    matches = [
        s.spec.monitor_id
        for s in states
        if s.spec.monitor_id.startswith(cleaned)
        or s.spec.monitor_id.removeprefix("monitor:v1:").startswith(cleaned)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RuntimeError(f"ambiguous monitor id prefix {cleaned!r}: matches {len(matches)} monitors")
    return cleaned


def _cli_ls(show_all: bool, as_json: bool) -> None:
    import asyncio

    from .service import connect_temporal, list_monitor_states, monitor_view

    async def _run() -> list[dict]:
        client = await connect_temporal(Settings.from_env())
        states = await list_monitor_states(client, running_only=not show_all)
        return [await monitor_view(client, st) for st in states]

    views = asyncio.run(_run())
    if as_json:
        _print(views)
        return
    if not views:
        print("No active monitors." if not show_all else "No monitors found.")
        return
    header = f"{'ID':<14} {'ADAPTER':<15} {'SUBJECT':<26} {'LIFECYCLE':<10} {'OBS':<10} {'DELIVERY':<13} {'DEADLINE'}"
    print(header)
    print("-" * len(header))
    for v in views:
        spec = v.get("spec") or {}
        mid = str(spec.get("monitor_id", "")).removeprefix("monitor:v1:")[:12]
        adapter = str(spec.get("adapter_name", ""))[:14]
        subject = str(spec.get("subject_id", ""))[:25]
        lifecycle = str(v.get("lifecycle", ""))[:9]
        obs = str(v.get("observation", ""))[:9]
        delivery = str(v.get("delivery", ""))[:12]
        deadline = str(spec.get("deadline_at", ""))[:19]
        print(f"{mid:<14} {adapter:<15} {subject:<26} {lifecycle:<10} {obs:<10} {delivery:<13} {deadline}")


def _cli_signal(monitor_id: str, signal_name: str) -> None:
    import asyncio

    from .service import (
        connect_temporal,
        list_monitor_states,
        monitor_view,
        signal_monitor,
    )

    async def _run() -> dict:
        client = await connect_temporal(Settings.from_env())
        states = await list_monitor_states(client, running_only=True)
        resolved = _resolve_monitor_id(states, monitor_id)
        updated = await signal_monitor(client, resolved, signal_name)
        return await monitor_view(client, updated)

    _print(asyncio.run(_run()))


def _cli_self_test(as_json: bool, require_backend: bool = False) -> int:
    import asyncio
    import tempfile

    from .adapters.json_exec import observe_json_adapter
    from .backend import inspect_backend, worker_heartbeat_age
    from .models import OBSERVATION_SUCCEEDED, ObserveRequest
    from .presets import build_file_change_config
    from .watch import WatchTarget, build_spec, parse_duration

    settings = Settings.from_env()
    checks: dict[str, object] = {}
    ok = True

    # 1. Built-in watch adapter smoke test (works on both macOS and Linux)
    try:
        settings.ensure_runtime_dirs()
        with tempfile.TemporaryDirectory(dir=settings.adapter_runtime_dir) as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "probe.ok").write_text("ok\n", encoding="utf-8")
            spec = build_spec(
                WatchTarget(
                    "json",
                    "file-change",
                    "self-test",
                    build_file_change_config(subject_id="self-test", path="probe.ok", mode="exists"),
                ),
                poll_interval_sec=5,
                duration=parse_duration("1m"),
                workspace_cwd=tmp_dir,
            )
            obs = observe_json_adapter(
                ObserveRequest(spec=spec, attempt=1),
                settings,
                allow_builtin_fallback=True,
            )
            passed = obs.status == OBSERVATION_SUCCEEDED
            checks["watch_adapter"] = {"ok": passed, "summary": obs.summary}
            if not passed:
                ok = False
    except Exception as exc:
        checks["watch_adapter"] = {"ok": False, "error": str(exc)}
        ok = False

    # 2. Durable Temporal backend check (if installed / running)
    backend = inspect_backend(settings)
    checks["backend"] = backend.to_dict()
    checks["worker_heartbeat_age_sec"] = worker_heartbeat_age(settings)
    if backend.ready:
        try:
            from .service import connect_temporal, list_monitor_states

            async def _ping_temporal() -> int:
                client = await asyncio.wait_for(connect_temporal(settings), timeout=10)
                return len(
                    await asyncio.wait_for(
                        list_monitor_states(client, running_only=True), timeout=10
                    )
                )

            active_count = asyncio.run(_ping_temporal())
            checks["temporal_rpc"] = {"ok": True, "active_monitors": active_count}
        except Exception as exc:
            checks["temporal_rpc"] = {"ok": False, "error": str(exc)}
            ok = False
    else:
        checks["temporal_rpc"] = {
            "ok": False if require_backend else None,
            "detail": "durable backend not running (watch mode still works)",
        }
        if require_backend:
            ok = False

    if as_json:
        _print({"ok": ok, "checks": checks})
    else:
        print(f"watch adapter: {'OK' if checks['watch_adapter']['ok'] else 'FAIL'}")
        if backend.ready:
            rpc_ok = checks["temporal_rpc"]["ok"]
            print(f"temporal rpc : {'OK' if rpc_ok else 'FAIL'} (active monitors: {checks['temporal_rpc'].get('active_monitors', '?')})")
            hb = checks["worker_heartbeat_age_sec"]
            hb_str = f"{hb:.1f}s" if isinstance(hb, (int, float)) else "unknown"
            print(f"worker       : OK (heartbeat age: {hb_str})")
        else:
            print(f"durable stack: not running ({backend.detail}); foreground `rooster watch` is ready")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rooster")
    sub = parser.add_subparsers(dest="command", required=True)
    install = sub.add_parser(
        "install", help="install immutable release, launchd services, and global MCP"
    )
    install.add_argument("--source-root", type=Path, default=source_project_dir())
    install.add_argument("--keep-releases", type=int, default=2)
    install.add_argument(
        "--no-codex",
        action="store_true",
        help="install core backend without requiring or registering Codex",
    )
    sub.add_parser(
        "install-codex",
        help="register the active release with Codex (global MCP + skill)",
    )
    sub.add_parser("uninstall-codex", help="remove the Codex registration")
    sub.add_parser(
        "install-claude",
        help="register the active release with Claude Code (user MCP + skill)",
    )
    sub.add_parser("uninstall-claude", help="remove the Claude Code registration")
    sub.add_parser(
        "install-antigravity",
        help="register the active release with Antigravity (global MCP + skill)",
    )
    sub.add_parser(
        "uninstall-antigravity", help="remove the Antigravity registration"
    )
    preflight = sub.add_parser(
        "preflight", help="validate source input or active release without writes"
    )
    preflight.add_argument("--source-root", type=Path)
    preflight.add_argument(
        "--no-codex",
        action="store_true",
        help="skip Codex checks when preflighting a source install",
    )
    sub.add_parser("status", help="show backend and installation status")
    sub.add_parser("doctor", help="alias for status")
    ls_cmd = sub.add_parser("ls", help="list durable Temporal monitors")
    ls_cmd.add_argument("--all", action="store_true", dest="show_all", help="include completed/closed monitors")
    ls_cmd.add_argument("--json", action="store_true", dest="as_json", help="output JSON")
    for sig_name, sig_help in (
        ("pause", "pause a running durable monitor"),
        ("resume", "resume a paused durable monitor"),
        ("cancel", "cancel a running durable monitor"),
    ):
        sig_p = sub.add_parser(sig_name, help=sig_help)
        sig_p.add_argument("monitor_id", help="full monitor_id or unique short prefix")
    st_cmd = sub.add_parser("self-test", help="run a fast local E2E self-test")
    st_cmd.add_argument("--json", action="store_true", dest="as_json", help="output JSON")
    st_cmd.add_argument(
        "--require-backend",
        action="store_true",
        dest="require_backend",
        help="fail if the durable Temporal backend is not running",
    )
    sub.add_parser("enable", help="enable and start the durable backend")
    sub.add_parser("disable", help="durably stop the backend")
    sub.add_parser(
        "uninstall",
        help="remove launchd/MCP registration but retain state and releases",
    )
    prune = sub.add_parser(
        "prune-releases",
        help="plan or apply manifest-validated immutable release retention",
    )
    prune.add_argument("--keep", type=int, default=2)
    prune.add_argument(
        "--apply",
        action="store_true",
        help="delete planned old releases; omission is a dry run",
    )
    wait = sub.add_parser(
        "wait",
        help="block until a monitor event for this Claude Code or Antigravity session, print it, exit",
    )
    wait.add_argument(
        "--session",
        default=None,
        help="Claude Code session id (default: $CLAUDE_CODE_SESSION_ID)",
    )
    wait.add_argument(
        "--conversation",
        default=None,
        help="Antigravity conversation id (default: $ANTIGRAVITY_CONVERSATION_ID)",
    )
    wait.add_argument("--timeout", type=float, help="give up after this many seconds")
    wait.add_argument("--poll-interval", type=float, default=1.0)
    _add_watch_parser(sub)
    sub.add_parser("mcp", help="run the stdio MCP server")
    serve_events = sub.add_parser(
        "serve-events",
        help="run the Streamable HTTP MCP Events server",
    )
    serve_events.add_argument("--host", default="127.0.0.1")
    serve_events.add_argument("--port", type=int, default=8765)
    serve_events.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="scoped workspace directory for file/log/process events (default: cwd)",
    )
    serve_events.add_argument(
        "--allow-private-callbacks",
        action="store_true",
        help="allow non-public HTTP/HTTPS callbacks (local testing only)",
    )
    sub.add_parser("worker", help="run the Temporal worker")

    adapter = sub.add_parser("adapter", help="manage executable adapter allowlist")
    adapter_sub = adapter.add_subparsers(dest="adapter_command", required=True)
    adapter_sub.add_parser("list")
    register = adapter_sub.add_parser("register")
    register.add_argument("name")
    register.add_argument("executable", type=Path)
    register.add_argument("--allow-cwd-root", type=Path, action="append", required=True)
    register.add_argument("--env-var", action="append", default=[])
    initialize = adapter_sub.add_parser("init")
    initialize.add_argument(
        "template",
        choices=[
            "http-json",
            "log-regex",
            "jira-issue",
            "file-change",
            "github-pr",
            "github-actions",
            "process-exit",
            "endpoint-ready",
            "git-ref",
            "k8s-job",
        ],
    )
    initialize.add_argument("destination", type=Path)
    return parser


def main() -> None:
    argv = sys.argv[1:]
    # `watch cmd ... -- probe args`: split before argparse so probe flags such as
    # `-o` are never parsed as ours, whatever their position.
    probe_argv: list[str] = []
    if argv[:2] == ["watch", "cmd"] and "--" in argv:
        split = argv.index("--")
        argv, probe_argv = argv[:split], argv[split + 1 :]
    args = build_parser().parse_args(argv)
    args.probe_argv = probe_argv
    try:
        if args.command == "install":
            _print(
                asdict(
                    install_global(
                        args.source_root,
                        keep_releases=args.keep_releases,
                        register_codex=not args.no_codex,
                    )
                )
            )
        elif args.command == "install-codex":
            _print(install_codex())
        elif args.command == "uninstall-codex":
            uninstall_codex()
            _print({"codex_registration_removed": True})
        elif args.command == "install-claude":
            _print(install_claude())
        elif args.command == "uninstall-claude":
            uninstall_claude()
            _print({"claude_registration_removed": True})
        elif args.command == "install-antigravity":
            _print(install_antigravity())
        elif args.command == "uninstall-antigravity":
            uninstall_antigravity()
            _print({"antigravity_registration_removed": True})
        elif args.command == "preflight":
            _print(
                preflight_install(
                    args.source_root, register_codex=not args.no_codex
                )
                if args.source_root is not None
                else preflight_runtime()
            )
        elif args.command == "status":
            _print(installation_status())
        elif args.command == "doctor":
            inst = installation_status()
            pref = preflight_runtime()
            _print({"installation": inst, "runtime_preflight": pref})
            backend = inst.get("backend")
            if not (isinstance(backend, dict) and backend.get("ready") is True):
                raise SystemExit(1)
        elif args.command == "ls":
            _cli_ls(show_all=args.show_all, as_json=args.as_json)
        elif args.command in {"pause", "resume", "cancel"}:
            _cli_signal(args.monitor_id, args.command)
        elif args.command == "self-test":
            raise SystemExit(
                _cli_self_test(
                    as_json=args.as_json, require_backend=args.require_backend
                )
            )
        elif args.command == "enable":
            enable_global()
            _print(installation_status())
        elif args.command == "disable":
            disable_global()
            _print(installation_status())
        elif args.command == "uninstall":
            uninstall_global()
            _print({"uninstalled": True, "state_retained": True})
        elif args.command == "prune-releases":
            _print(asdict(prune_releases(keep=args.keep, apply=args.apply)))
        elif args.command == "wait":
            raise SystemExit(_wait(args))
        elif args.command == "watch":
            raise SystemExit(_watch(args))
        elif args.command == "mcp":
            from .mcp_server import main as mcp_main

            mcp_main()
        elif args.command == "serve-events":
            from .mcp_events import serve_mcp_events_http

            serve_mcp_events_http(
                Settings.from_env(),
                host=args.host,
                port=args.port,
                allow_private_callbacks=args.allow_private_callbacks,
                workspace_cwd=args.workspace,
            )
        elif args.command == "worker":
            from .worker import main as worker_main

            worker_main()
        elif args.command == "adapter" and args.adapter_command == "list":
            entries = AdapterRegistry(Settings.from_env().registry_file).read()
            _print(
                {
                    name: {
                        "executable": str(entry.executable),
                        "sha256": entry.sha256,
                        "allowed_cwd_roots": [
                            str(root) for root in entry.allowed_cwd_roots
                        ],
                        "env_vars": list(entry.env_vars),
                    }
                    for name, entry in entries.items()
                }
            )
        elif args.command == "adapter" and args.adapter_command == "register":
            register_adapter(
                name=args.name,
                executable=args.executable,
                allowed_cwd_roots=args.allow_cwd_root,
                env_vars=args.env_var,
            )
            _print({"registered": args.name})
        elif args.command == "adapter" and args.adapter_command == "init":
            _adapter_init(args.template, args.destination)
            _print({"created": str(args.destination.expanduser().resolve())})
    except Exception as exc:
        print(f"rooster: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
