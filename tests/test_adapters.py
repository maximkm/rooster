from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from rooster.adapters.json_exec import (
    AdapterSecurityError,
    observe_json_adapter,
    preflight_json_adapter,
)
from rooster.adapters.registry import AdapterRegistry, sha256_file
from rooster.models import (
    OBSERVATION_PENDING,
    OBSERVATION_SUCCEEDED,
    MonitorSpec,
    ObserveRequest,
)
from rooster.settings import Settings

THREAD_ID = "019ff609-1838-7f90-a382-e6158c313054"


def _settings(tmp_path: Path, registry_file: Path) -> Settings:
    base = Settings.from_env()
    return replace(
        base,
        data_dir=tmp_path,
        state_dir=tmp_path / "state",
        log_dir=tmp_path / "logs",
        registry_file=registry_file,
        disabled_marker=tmp_path / "DISABLED",
        ensure_lock=tmp_path / "state" / "ensure.lock",
        worker_heartbeat=tmp_path / "state" / "worker-heartbeat.json",
        wake_process_dir=tmp_path / "state" / "wake-processes",
        adapter_runtime_dir=tmp_path / "state" / "adapter-runtime",
    )


def _spec(tmp_path: Path, *, config: dict | None = None) -> MonitorSpec:
    return MonitorSpec(
        schema_version=1,
        monitor_id="monitor:v1:abc",
        thread_id=THREAD_ID,
        workspace_cwd=str(tmp_path),
        adapter_type="json",
        adapter_name="fixture",
        subject_id="subject",
        config=config or {},
        poll_interval_sec=30,
        deadline_at="2026-08-22T00:00:00Z",
        generation=1,
        created_at="2026-08-15T00:00:00Z",
    )


def _write_adapter(tmp_path: Path) -> Path:
    script = tmp_path / "adapter.py"
    script.write_text(
        """#!/usr/bin/env python3
import json, os, sys
request = json.load(sys.stdin)
json.dump({
    \"protocol\": \"codex-monitor/v1\",
    \"status\": \"pending\" if request[\"phase\"] == \"validate\" else \"terminal\",
    **({} if request[\"phase\"] == \"validate\" else {\"outcome\": \"succeeded\"}),
    \"summary\": \"token=secret-value\",
    \"evidence\": {
        \"authorization\": \"Authorization: abc\",
        \"process_cwd\": os.getcwd(),
        \"workspace_cwd\": request[\"workspace_cwd\"]
    }
}, sys.stdout)
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _write_registry(registry: Path, executable: Path, root: Path) -> None:
    registry.write_text(
        "\n".join(
            [
                "schema_version = 1",
                "[adapters.fixture]",
                f"executable = {json.dumps(str(executable))}",
                f'sha256 = "{sha256_file(executable)}"',
                f"allowed_cwd_roots = [{json.dumps(str(root))}]",
                "env_vars = []",
                "",
            ]
        ),
        encoding="utf-8",
    )


def test_json_adapter_preflight_terminal_mapping_and_redaction(tmp_path: Path) -> None:
    executable = _write_adapter(tmp_path)
    registry = tmp_path / "adapters.toml"
    _write_registry(registry, executable, tmp_path)
    settings = _settings(tmp_path, registry)
    request = ObserveRequest(spec=_spec(tmp_path), attempt=1)
    assert preflight_json_adapter(request, settings).status == OBSERVATION_PENDING
    observed = observe_json_adapter(request, settings)
    assert observed.status == OBSERVATION_SUCCEEDED
    assert "secret-value" not in observed.summary
    assert "abc" not in str(observed.evidence)
    assert observed.evidence["process_cwd"] == str(settings.adapter_runtime_dir)
    assert observed.evidence["workspace_cwd"] == str(tmp_path)


def test_changed_executable_is_rejected(tmp_path: Path) -> None:
    executable = _write_adapter(tmp_path)
    registry = tmp_path / "adapters.toml"
    _write_registry(registry, executable, tmp_path)
    executable.write_text(executable.read_text() + "\n# changed\n", encoding="utf-8")
    with pytest.raises(AdapterSecurityError, match="hash changed"):
        observe_json_adapter(
            ObserveRequest(spec=_spec(tmp_path), attempt=1),
            _settings(tmp_path, registry),
        )


def test_symlink_cwd_escape_is_rejected(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    link = allowed / "escape"
    link.symlink_to(outside, target_is_directory=True)
    executable = _write_adapter(tmp_path)
    registry = tmp_path / "adapters.toml"
    _write_registry(registry, executable, allowed)
    entry = AdapterRegistry(registry).get("fixture")
    with pytest.raises(ValueError, match="outside"):
        entry.verify(link)


@pytest.mark.parametrize("template", ["http_json.py", "log_regex.py"])
def test_bundled_template_validate_protocol(template: str, tmp_path: Path) -> None:
    template_file = Path(__file__).resolve().parents[1] / "templates" / template
    config = (
        {"url": "https://example.test/status", "pending_values": ["running"]}
        if template == "http_json.py"
        else {"file": "training.log", "success_patterns": ["DONE"]}
    )
    result = subprocess.run(
        [sys.executable, str(template_file)],
        input=json.dumps(
            {
                "protocol": "codex-monitor/v1",
                "phase": "validate",
                "monitor_id": "monitor:v1:test",
                "subject_id": "subject",
                "attempt": 0,
                "config": config,
                "cursor": {},
            }
        ),
        text=True,
        capture_output=True,
        cwd=tmp_path,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout)
    assert response["protocol"] == "codex-monitor/v1"
    assert response["status"] == "pending"


def test_log_template_incremental_terminal_detection(tmp_path: Path) -> None:
    template_file = Path(__file__).resolve().parents[1] / "templates" / "log_regex.py"
    log_file = tmp_path / "training.log"
    log_file.write_text("epoch 1\nDONE accuracy=0.9\n", encoding="utf-8")
    request = {
        "protocol": "codex-monitor/v1",
        "phase": "observe",
        "monitor_id": "monitor:v1:test",
        "subject_id": "training",
        "attempt": 1,
        "config": {
            "file": "training.log",
            "success_patterns": ["DONE"],
            "label": "nightly training",
        },
        "cursor": {},
    }
    result = subprocess.run(
        [sys.executable, str(template_file)],
        input=json.dumps(request),
        text=True,
        capture_output=True,
        cwd=tmp_path,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout)
    assert response["status"] == "terminal"
    assert response["outcome"] == "succeeded"
    assert response["summary"] == "nightly training: succeeded pattern matched."


def test_http_template_case_insensitive_labeled_terminal(tmp_path: Path) -> None:
    observed_user_agents: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib callback name
            observed_user_agents.append(self.headers.get("User-Agent"))
            body = json.dumps({"run": {"state": "COMPLETED"}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        template_file = (
            Path(__file__).resolve().parents[1] / "templates" / "http_json.py"
        )
        request = {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "monitor_id": "monitor:v1:test",
            "subject_id": "training",
            "attempt": 1,
            "config": {
                "url": f"http://127.0.0.1:{server.server_port}/status",
                "status_path": "run.state",
                "pending_values": ["running"],
                "success_values": ["completed"],
                "case_insensitive": True,
                "label": "nightly training",
            },
            "cursor": {},
        }
        result = subprocess.run(
            [sys.executable, str(template_file)],
            input=json.dumps(request),
            text=True,
            capture_output=True,
            cwd=tmp_path,
            timeout=5,
            check=False,
            env={
                **{
                    key: value
                    for key, value in os.environ.items()
                    if key.lower()
                    not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
                },
                "ROOSTER_HTTP_ALLOW_PRIVATE": "1",
            },
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout)
    assert response["status"] == "terminal"
    assert response["outcome"] == "succeeded"
    assert response["summary"] == (
        "nightly training: HTTP status is 'COMPLETED' (succeeded)."
    )
    assert observed_user_agents == ["rooster-adapter/v1"]
