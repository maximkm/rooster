"""Regression tests for security hardening, clean-Mac portability, and new built-in triggers."""

from __future__ import annotations

import base64
import io
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from rooster import install
from rooster.antigravity_transport import (
    WAITER_BUSY,
    deliver_antigravity_batch,
    run_antigravity_waiter,
    session_paths,
)
from rooster.mcp_events import McpEventsHandler, SubscriptionStore
from rooster.models import MonitorEvent, WakeBatch
from rooster.redaction import redact_text
from rooster.settings import Settings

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
        timeout=10,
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
        codex_bin="/nonexistent/codex",
        yt_bin="/usr/bin/true",
    )


# 1. Security hardening -------------------------------------------------------


def test_http_json_blocks_loopback_by_default_and_blocks_redirects(tmp_path: Path) -> None:
    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9999/secret")
            self.end_headers()

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": {
                "url": f"http://127.0.0.1:{server.server_port}/status",
                "status_path": "status",
                "success_values": ["ok"],
            },
        }
        blocked = _run_template("http_json.py", req, cwd=tmp_path)
        assert blocked.returncode == 2
        assert "non-global IP" in blocked.stderr

        redirect_blocked = _run_template(
            "http_json.py",
            req,
            cwd=tmp_path,
            extra_env={"ROOSTER_HTTP_ALLOW_PRIVATE": "1"},
        )
        assert redirect_blocked.returncode == 2
        assert "redirect" in redirect_blocked.stderr.lower()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_json_rejects_invalid_header_name(tmp_path: Path) -> None:
    req = {
        "protocol": "codex-monitor/v1",
        "phase": "validate",
        "config": {
            "url": "https://example.com/status",
            "env_headers": [{"name": "Bad Header\r\nX-Inject: 1", "env": "FOO"}],
        },
    }
    res = _run_template("http_json.py", req, cwd=tmp_path)
    assert res.returncode == 2
    assert "not a valid HTTP header name" in res.stderr


def test_jira_issue_pins_pat_to_allowlisted_host_and_blocks_redirect(tmp_path: Path) -> None:
    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", "https://evil.example/steal")
            self.end_headers()

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": {
                "issue_key": "PROJ-1",
                "base_url": f"http://127.0.0.1:{server.server_port}",
            },
        }
        # Host mismatch against JIRA_URL must fail closed before sending token
        mismatch = _run_template(
            "jira_issue.py",
            req,
            cwd=tmp_path,
            extra_env={
                "JIRA_URL": "https://jira.company.example",
                "JIRA_PERSONAL_TOKEN": "super-secret-pat",
            },
        )
        assert mismatch.returncode == 2
        assert "non-allowlisted host" in mismatch.stderr

        # Allowlisted host still blocks HTTP redirects
        redir = _run_template(
            "jira_issue.py",
            req,
            cwd=tmp_path,
            extra_env={
                "ROOSTER_JIRA_ALLOWED_HOSTS": "127.0.0.1",
                "JIRA_PERSONAL_TOKEN": "super-secret-pat",
            },
        )
        assert redir.returncode == 2
        assert "redirect" in redir.stderr.lower()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_redaction_covers_json_quoted_secrets() -> None:
    raw = '{"token": "ghp_secret123", "api_key": "sk-999", "Authorization": "Bearer abc.def"}'
    redacted = redact_text(raw)
    assert "ghp_secret123" not in redacted
    assert "sk-999" not in redacted
    assert "abc.def" not in redacted
    assert "[REDACTED]" in redacted


# 2. Clean-Mac --no-codex portability -----------------------------------------


def test_preflight_no_codex_succeeds_without_codex_binary(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    settings = _settings(tmp_path)
    result = install.preflight_install(repo_root, settings, register_codex=False)
    assert result["ready"] is True
    assert result["register_codex"] is False
    assert "codex" not in result["binaries"]


# 3. New built-in triggers ----------------------------------------------------


def test_github_actions_template_pending_and_failed_jobs(tmp_path: Path) -> None:
    fake_gh = tmp_path / "fake_gh"
    fake_gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['run', 'list']:\n"
        "    print(json.dumps([{'databaseId': 999, 'status': 'completed', 'conclusion': 'failure', 'workflowName': 'CI', 'headBranch': 'main', 'url': 'https://github.com/o/r/actions/runs/999'}]))\n"
        "elif args[:2] == ['run', 'view']:\n"
        "    print(json.dumps({'databaseId': 999, 'status': 'completed', 'conclusion': 'failure', 'workflowName': 'CI', 'headBranch': 'main', 'url': 'https://github.com/o/r/actions/runs/999', 'jobs': [{'name': 'test', 'conclusion': 'failure', 'steps': [{'name': 'pytest', 'conclusion': 'failure'}]}]}))\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)

    res = _run_template(
        "github_actions.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": {"repo": "owner/repo", "branch": "main"},
        },
        cwd=tmp_path,
        extra_env={"GH_BIN": str(fake_gh)},
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["status"] == "terminal"
    assert payload["outcome"] == "failed"
    assert payload["evidence"]["failed_jobs"] == ["test (pytest)"]
    assert payload["cursor"] == {"run_id": 999}


def test_process_exit_template_live_process_and_exit_code(tmp_path: Path) -> None:
    log_file = tmp_path / "job.log"
    exit_file = tmp_path / "job.exit"
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        # First observation while alive -> pending with recorded lstart
        first = _run_template(
            "process_exit.py",
            {
                "protocol": "codex-monitor/v1",
                "phase": "observe",
                "workspace_cwd": str(tmp_path),
                "config": {
                    "pid": proc.pid,
                    "exit_code_file": "job.exit",
                    "log_file": "job.log",
                    "label": "train",
                },
            },
            cwd=tmp_path,
        )
        assert first.returncode == 0, first.stderr
        p1 = json.loads(first.stdout)
        assert p1["status"] == "pending"
        assert p1["cursor"]["lstart"]

        # Terminate process and write exit code + log tail
        proc.terminate()
        proc.wait(timeout=5)
        exit_file.write_text("1\n", encoding="utf-8")
        log_file.write_text("line1\nCUDA OOM\n", encoding="utf-8")

        second = _run_template(
            "process_exit.py",
            {
                "protocol": "codex-monitor/v1",
                "phase": "observe",
                "workspace_cwd": str(tmp_path),
                "cursor": p1["cursor"],
                "config": {
                    "pid": proc.pid,
                    "exit_code_file": "job.exit",
                    "log_file": "job.log",
                    "label": "train",
                },
            },
            cwd=tmp_path,
        )
        assert second.returncode == 0, second.stderr
        p2 = json.loads(second.stdout)
        assert p2["status"] == "terminal"
        assert p2["outcome"] == "failed"
        assert p2["evidence"]["exit_code"] == 1
        assert "CUDA OOM" in p2["evidence"]["log_tail"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_endpoint_ready_template_tcp_and_http(tmp_path: Path) -> None:
    # TCP test
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    port = sock.getsockname()[1]
    try:
        tcp_res = _run_template(
            "endpoint_ready.py",
            {
                "protocol": "codex-monitor/v1",
                "phase": "observe",
                "config": {"target": f"127.0.0.1:{port}"},
            },
            cwd=tmp_path,
        )
        assert tcp_res.returncode == 0, tcp_res.stderr
        assert json.loads(tcp_res.stdout)["outcome"] == "succeeded"
    finally:
        sock.close()

    # HTTP test with body_regex
    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b"status: READY"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        http_res = _run_template(
            "endpoint_ready.py",
            {
                "protocol": "codex-monitor/v1",
                "phase": "observe",
                "config": {
                    "target": f"http://127.0.0.1:{server.server_port}/health",
                    "expected_status": [200],
                    "body_regex": "READY",
                },
            },
            cwd=tmp_path,
        )
        assert http_res.returncode == 0, http_res.stderr
        payload = json.loads(http_res.stdout)
        assert payload["status"] == "terminal"
        assert payload["outcome"] == "succeeded"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# 4. MCP Events workspace guard & re-subscribe generation ---------------------


@pytest.mark.asyncio
async def test_mcp_events_refuses_home_workspace_and_bumps_generation(tmp_path: Path) -> None:
    secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    settings = _settings(tmp_path)

    # Home workspace must reject file events
    home_handler = McpEventsHandler(
        settings,
        workspace_cwd=Path.home(),
        allow_private_callbacks=True,
        start_monitor_fn=lambda *_: None,
    )
    resp = await home_handler.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "events/subscribe",
            "params": {
                "name": "rooster.file.changed",
                "arguments": {"subject_id": "s", "path": ".ssh/id_rsa"},
                "delivery": {
                    "mode": "webhook",
                    "url": "http://127.0.0.1:9999/cb",
                    "secret": secret,
                },
            },
        }
    )
    assert "error" in resp
    assert "scoped --workspace" in resp["error"]["message"]

    # Re-subscribe after unsubscribe must increment generation
    started_specs = []

    async def fake_start(spec, _settings):
        started_specs.append(spec)

    async def fake_cancel(_mid, _settings):
        return None

    scoped_handler = McpEventsHandler(
        settings,
        workspace_cwd=tmp_path,
        allow_private_callbacks=True,
        start_monitor_fn=fake_start,
        cancel_monitor_fn=fake_cancel,
    )
    scoped_handler.store.mark_callback_verified("default", "http://127.0.0.1:9999/cb", secret)
    sub_params = {
        "name": "rooster.file.changed",
        "arguments": {"subject_id": "artifact", "path": "out.txt"},
        "delivery": {
            "mode": "webhook",
            "url": "http://127.0.0.1:9999/cb",
            "secret": secret,
        },
    }
    r1 = await scoped_handler.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "events/subscribe", "params": sub_params}
    )
    assert "result" in r1
    await scoped_handler.handle_request(
        {"jsonrpc": "2.0", "id": 2, "method": "events/unsubscribe", "params": sub_params}
    )
    r2 = await scoped_handler.handle_request(
        {"jsonrpc": "2.0", "id": 3, "method": "events/subscribe", "params": sub_params}
    )
    assert "result" in r2
    assert [s.generation for s in started_specs] == [1, 2]
    assert started_specs[0].monitor_id != started_specs[1].monitor_id
    # Store persisted generation metadata
    store = SubscriptionStore(settings.mcp_events_dir)
    assert store.next_generation(r1["result"]["id"]) == 3


# 5. Antigravity transport orphan recovery & WAITER_BUSY ----------------------


def test_antigravity_waiter_recovers_orphan_and_rejects_second_waiter(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    conv_id = "11111111-2222-3333-4444-555555555555"
    paths = session_paths(conv_id, settings)
    settings.ensure_runtime_dirs()
    for d in (paths.root, paths.inbox, paths.claimed, paths.acks):
        d.mkdir(parents=True, exist_ok=True)

    # Plant an orphaned claim (simulating SIGKILLed waiter)
    (paths.claimed / "orphan123.waiter").write_text(
        json.dumps({"batch_key": "orphan123", "prompt": "[rooster:aaaa1111.1] RECOVERED"}),
        encoding="utf-8",
    )
    buf = io.StringIO()
    rc = run_antigravity_waiter(conv_id, settings, output=buf, poll_interval_sec=0.1, timeout_sec=2)
    assert rc == 0
    assert "[rooster:aaaa1111.1] RECOVERED" in buf.getvalue()
    assert (paths.acks / "orphan123.json").is_file()

    # Second concurrent waiter must exit WAITER_BUSY
    event = MonitorEvent(
        event_id="ev-1",
        monitor_id="monitor:v1:abc",
        thread_id=f"agy-{conv_id}",
        kind="TERMINAL",
        observation="SUCCEEDED",
        summary="done",
        evidence={},
        source_url=None,
        observed_at="2026-12-11T00:00:00Z",
    )
    batch = WakeBatch(thread_id=f"agy-{conv_id}", workspace_cwd=str(tmp_path), events=[event])

    out1 = io.StringIO()
    t = threading.Thread(
        target=run_antigravity_waiter,
        args=(conv_id, settings),
        kwargs={"output": out1, "poll_interval_sec": 0.1, "timeout_sec": 5},
    )
    t.start()
    time.sleep(0.2)
    try:
        out2 = io.StringIO()
        rc2 = run_antigravity_waiter(conv_id, settings, output=out2, poll_interval_sec=0.1, timeout_sec=1)
        assert rc2 == WAITER_BUSY
        res = deliver_antigravity_batch(batch, conv_id, "[rooster:bbbb2222.1] DONE", {"ev-1"}, settings)
        assert res.status == "DELIVERED"
    finally:
        t.join(timeout=5)
    assert "[rooster:bbbb2222.1] DONE" in out1.getvalue()
