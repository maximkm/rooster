"""Extended test coverage for git-ref, k8s-job, Linux watch fallback, Jira >200 comments, MCP Events HTTP, and CLI."""

from __future__ import annotations

import base64
import io
import json
import os
import secrets
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from rooster.adapters.json_exec import (
    AdapterSecurityError,
    observe_json_adapter,
    preflight_json_adapter,
)
from rooster.cli import _resolve_monitor_id, build_parser
from rooster.mcp_events import McpEventsHandler, event_catalog
from rooster.models import (
    OBSERVATION_SUCCEEDED,
    MonitorSpec,
    MonitorState,
    Observation,
    ObserveRequest,
)
from rooster.presets import build_file_change_config
from rooster.settings import Settings
from rooster.watch import WatchTarget, build_spec, parse_duration, run_watch

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"


def _run_template(
    name: str,
    request: dict,
    *,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(TEMPLATES_DIR / name)],
        input=json.dumps(request),
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        timeout=15,
        check=False,
    )


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "data" / "state",
        log_dir=tmp_path / "logs",
        registry_file=tmp_path / "data" / "adapters.toml",
        disabled_marker=tmp_path / "data" / "DISABLED",
        ensure_lock=tmp_path / "data" / "state" / "ensure.lock",
        worker_heartbeat=tmp_path / "data" / "state" / "worker-heartbeat.json",
        wake_process_dir=tmp_path / "data" / "state" / "wake-processes",
        adapter_runtime_dir=tmp_path / "data" / "state" / "adapter-runtime",
        temporal_target="127.0.0.1:7233",
        temporal_namespace="codex-monitor",
        task_queue="codex-monitor-v1",
        codex_bin="/usr/bin/true",
        yt_bin="/usr/bin/true",
    )


# 1. git_ref.py against a real local bare Git repo ----------------------------


def test_git_ref_template_changed_exists_and_credential_rejection(tmp_path: Path) -> None:
    bare = tmp_path / "remote.git"
    work = tmp_path / "work"
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True, capture_output=True)
    (work / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "a.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)

    # First observation records baseline -> pending
    r1 = _run_template(
        "git_ref.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "workspace_cwd": str(work),
            "config": {"remote": "origin", "ref": "refs/heads/main", "mode": "changed"},
        },
        cwd=work,
    )
    assert r1.returncode == 0, r1.stderr
    p1 = json.loads(r1.stdout)
    assert p1["status"] == "pending"
    assert p1["cursor"]["baseline_sha"]

    # Push a new commit -> second observation fires succeeded
    (work / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "commit", "-am", "v2"], env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)

    r2 = _run_template(
        "git_ref.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "workspace_cwd": str(work),
            "cursor": p1["cursor"],
            "config": {"remote": "origin", "ref": "refs/heads/main", "mode": "changed"},
        },
        cwd=work,
    )
    assert r2.returncode == 0, r2.stderr
    p2 = json.loads(r2.stdout)
    assert p2["status"] == "terminal"
    assert p2["outcome"] == "succeeded"
    assert p2["evidence"]["previous_sha"] != p2["evidence"]["sha"]

    # Inline credential URL must be rejected
    bad = _run_template(
        "git_ref.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "validate",
            "config": {"remote": "https://user:token@github.com/o/r.git", "ref": "main"},
        },
        cwd=work,
    )
    assert bad.returncode == 2
    assert "credentials" in bad.stderr

    # Git remote helper syntax (ext::) must be rejected
    bad_ext = _run_template(
        "git_ref.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "validate",
            "config": {"remote": "ext::sh -c id", "ref": "main"},
        },
        cwd=work,
    )
    assert bad_ext.returncode == 2
    assert "remote helper" in bad_ext.stderr

    # Legitimate ssh://git@ URL must be accepted in validate phase
    ok_ssh = _run_template(
        "git_ref.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "validate",
            "config": {"remote": "ssh://git@github.com/org/repo.git", "ref": "main"},
        },
        cwd=work,
    )
    assert ok_ssh.returncode == 0, ok_ssh.stderr


# 2. k8s_job.py with fake kubectl ---------------------------------------------


def test_k8s_job_template_job_complete_and_pod_crashloop(tmp_path: Path) -> None:
    fake_kubectl = tmp_path / "fake_kubectl"
    fake_kubectl.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "kind = sys.argv[2]\n"
        "if kind == 'job':\n"
        "    print(json.dumps({'status': {'succeeded': 1, 'conditions': [{'type': 'Complete', 'status': 'True'}]}}))\n"
        "else:\n"
        "    print(json.dumps({'status': {'phase': 'Running', 'containerStatuses': [{'name': 'trainer', 'state': {'waiting': {'reason': 'CrashLoopBackOff'}}}]}}))\n",
        encoding="utf-8",
    )
    fake_kubectl.chmod(0o755)

    r_job = _run_template(
        "k8s_job.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": {"kind": "job", "name": "train-job-1", "namespace": "ml"},
        },
        cwd=tmp_path,
        extra_env={"KUBECTL_BIN": str(fake_kubectl)},
    )
    assert r_job.returncode == 0, r_job.stderr
    p_job = json.loads(r_job.stdout)
    assert p_job["status"] == "terminal" and p_job["outcome"] == "succeeded"

    r_pod = _run_template(
        "k8s_job.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": {"kind": "pod", "name": "trainer-0", "namespace": "ml", "wait_ready": True},
        },
        cwd=tmp_path,
        extra_env={"KUBECTL_BIN": str(fake_kubectl)},
    )
    assert r_pod.returncode == 0, r_pod.stderr
    p_pod = json.loads(r_pod.stdout)
    assert p_pod["status"] == "terminal" and p_pod["outcome"] == "anomaly"
    assert p_pod["evidence"]["reason"] == "CrashLoopBackOff"


# 3. Linux out-of-the-box watch fallback without adapters.toml ----------------


def test_watch_builtin_fallback_without_registry_and_strict_worker_fail_closed(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert not settings.registry_file.exists()
    (tmp_path / "done.txt").write_text("ok\n", encoding="utf-8")
    spec = build_spec(
        WatchTarget(
            "json",
            "file-change",
            "linux-test",
            build_file_change_config(subject_id="linux-test", path="done.txt", mode="exists"),
        ),
        poll_interval_sec=5,
        duration=parse_duration("1m"),
        workspace_cwd=tmp_path,
    )
    req = ObserveRequest(spec=spec, attempt=1)

    # Strict mode (Temporal worker / MCP) MUST still fail closed without adapters.toml
    with pytest.raises(AdapterSecurityError):
        preflight_json_adapter(req, settings)

    # Watch fallback succeeds without adapters.toml
    preflight_json_adapter(req, settings, allow_builtin_fallback=True)
    obs = observe_json_adapter(req, settings, allow_builtin_fallback=True)
    assert obs.status == OBSERVATION_SUCCEEDED

    # Registered adapter with mismatched sha256 MUST fail closed even with allow_builtin_fallback=True
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    tampered = tmp_path / "tampered.py"
    tampered.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    tampered.chmod(0o755)
    settings.registry_file.write_text(
        'schema_version = 1\n\n[adapters.file-change]\n'
        f'executable = "{tampered}"\n'
        'sha256 = "' + ("0" * 64) + '"\n'
        f'allowed_cwd_roots = ["{tmp_path}"]\n'
        'env_vars = []\n',
        encoding="utf-8",
    )
    with pytest.raises(AdapterSecurityError):
        observe_json_adapter(req, settings, allow_builtin_fallback=True)


def test_run_watch_json_output_mode(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    spec = build_spec(
        WatchTarget("json", "file-change", "json-out", {"path": "x", "mode": "exists"}),
        poll_interval_sec=5,
        duration=parse_duration("1m"),
        workspace_cwd=tmp_path,
    )
    out = io.StringIO()
    log = io.StringIO()
    rc = run_watch(
        spec,
        settings,
        output=out,
        log=log,
        observe_fn=lambda *_: Observation(OBSERVATION_SUCCEEDED, "done", {"size": 42}),
        json_output=True,
    )
    assert rc == 0
    doc = json.loads(out.getvalue())
    assert doc["observation"] == "SUCCEEDED"
    assert doc["marker"].startswith("[rooster:")
    assert doc["evidence"] == {"size": 42}


# 4. Jira >200 historical comments (no false positives) -----------------------


def test_jira_issue_handles_over_200_historical_comments_without_false_positive(tmp_path: Path) -> None:
    comments = [
        {"id": str(1000 + i), "author": {"name": "alice"}, "body": f"old comment {i}"}
        for i in range(220)
    ]
    state = {"comments": list(comments)}

    class JiraHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({
                "key": "PROJ-200",
                "fields": {
                    "status": {"name": "In Progress"},
                    "assignee": {"displayName": "Alice"},
                    "comment": {"comments": state["comments"]},
                },
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), JiraHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = {"issue_key": "PROJ-200", "base_url": f"http://127.0.0.1:{srv.server_port}"}
        # Poll 1: baseline
        r1 = _run_template("jira_issue.py", {"protocol": "codex-monitor/v1", "phase": "observe", "config": cfg}, cwd=tmp_path)
        assert r1.returncode == 0, r1.stderr
        p1 = json.loads(r1.stdout)
        assert p1["status"] == "pending"

        # Poll 2: unchanged 220 comments -> MUST stay pending
        r2 = _run_template("jira_issue.py", {"protocol": "codex-monitor/v1", "phase": "observe", "config": cfg, "cursor": p1["cursor"]}, cwd=tmp_path)
        assert r2.returncode == 0, r2.stderr
        p2 = json.loads(r2.stdout)
        assert p2["status"] == "pending"

        # Poll 3: comment #221 arrives -> MUST fire terminal succeeded
        state["comments"].append({"id": "1220", "author": {"displayName": "Bob"}, "body": "LGTM!"})
        r3 = _run_template("jira_issue.py", {"protocol": "codex-monitor/v1", "phase": "observe", "config": cfg, "cursor": p2["cursor"]}, cwd=tmp_path)
        assert r3.returncode == 0, r3.stderr
        p3 = json.loads(r3.stdout)
        assert p3["status"] == "terminal" and p3["outcome"] == "succeeded"
        assert p3["evidence"]["comment_id"] == "1220"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


# 5. MCP Events rollback on start_monitor failure & 11-event catalog ----------


@pytest.mark.asyncio
async def test_mcp_events_rollback_on_start_failure_and_catalog_size(tmp_path: Path) -> None:
    assert len(event_catalog()) == 11
    settings = _settings(tmp_path)
    secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")

    async def failing_start(_spec, _settings):
        raise ValueError("temporal unavailable")

    handler = McpEventsHandler(
        settings,
        workspace_cwd=tmp_path,
        allow_private_callbacks=True,
        start_monitor_fn=failing_start,
    )
    handler.store.mark_callback_verified("default", "http://127.0.0.1:9999/cb", secret)
    resp = await handler.handle_request({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "events/subscribe",
        "params": {
            "name": "rooster.file.changed",
            "arguments": {"subject_id": "s", "path": "a.txt"},
            "delivery": {"mode": "webhook", "url": "http://127.0.0.1:9999/cb", "secret": secret},
        },
    })
    assert "error" in resp
    assert handler.store.list_all() == []


# 6. CLI parser & prefix resolution & codex_wake_mode -------------------------


def test_cli_parser_new_subcommands_and_prefix_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    parser = build_parser()
    assert parser.parse_args(["ls", "--all", "--json"]).show_all is True
    assert parser.parse_args(["self-test", "--json"]).as_json is True
    assert parser.parse_args(["install", "--no-codex"]).no_codex is True
    assert parser.parse_args(["watch", "git", "main", "--json"]).json_output is True
    assert parser.parse_args(["watch", "k8s", "job-1", "--kind", "pod", "--wait-ready"]).wait_ready is True

    monkeypatch.setenv("ROOSTER_CODEX_WAKE_MODE", "app-server")
    assert Settings.from_env().codex_wake_mode == "app-server"

    def _state(mid: str) -> MonitorState:
        return MonitorState(
            spec=MonitorSpec(
                schema_version=1,
                monitor_id=mid,
                thread_id="t",
                workspace_cwd="/tmp",
                adapter_type="json",
                adapter_name="file-change",
                subject_id="s",
                config={},
                poll_interval_sec=30,
                deadline_at="2026-12-12T00:00:00Z",
                generation=1,
                created_at="2026-12-11T00:00:00Z",
            )
        )

    states = [_state("monitor:v1:aaaa1111bbbb"), _state("monitor:v1:cccc2222dddd")]
    assert _resolve_monitor_id(states, "aaaa") == "monitor:v1:aaaa1111bbbb"
    assert _resolve_monitor_id(states, "monitor:v1:cccc2222dddd") == "monitor:v1:cccc2222dddd"
    with pytest.raises(RuntimeError, match="non-empty"):
        _resolve_monitor_id(states, "")
    with pytest.raises(RuntimeError, match="non-empty"):
        _resolve_monitor_id(states, "   ")
