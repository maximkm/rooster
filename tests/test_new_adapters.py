from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from rooster.presets import (
    build_file_change_config,
    build_github_pr_config,
    build_jira_issue_config,
    monitor_preset_catalog,
)
from rooster.validation import validate_config

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"


def _run_adapter(
    script: str,
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        [sys.executable, str(TEMPLATES_DIR / script)],
        input=json.dumps(payload).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=merged_env,
        timeout=10,
        check=False,
    )
    parsed = None
    if proc.stdout.strip():
        parsed = json.loads(proc.stdout.decode("utf-8"))
    return proc.returncode, parsed, proc.stderr.decode("utf-8", errors="replace")


def test_preset_catalog_includes_new_triggers() -> None:
    names = {item["name"] for item in monitor_preset_catalog()}
    assert {"yql-query", "http-json-status", "local-log-regex", "jira-issue", "file-change", "github-pr"} <= names


def test_jira_config_passes_secret_validation() -> None:
    cfg = build_jira_issue_config(
        issue_key="PROJ-1234",
        base_url="https://jira.example.com",
        ignore_authors=["alice"],
        target_statuses=["Done"],
    )
    assert validate_config(cfg)["issue_key"] == "PROJ-1234"


def test_jira_adapter_baseline_comment_and_status(tmp_path: Path) -> None:
    state: dict[str, Any] = {
        "fields": {
            "status": {"name": "Open"},
            "assignee": {"displayName": "Alice", "name": "alice"},
            "summary": "Test ticket",
            "comment": {
                "comments": [
                    {
                        "id": "100",
                        "author": {"name": "alice", "displayName": "Alice"},
                        "body": "Initial question",
                    }
                ]
            },
        }
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            body = json.dumps(state).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        cfg = build_jira_issue_config(
            issue_key="PROJ-42",
            base_url=base_url,
            ignore_authors=["alice"],
            any_status_change=True,
            bypass_proxy=True,
        )

        # Validate phase must not hit network
        code, res, err = _run_adapter(
            "jira_issue.py",
            {
                "protocol": "codex-monitor/v1",
                "phase": "validate",
                "config": cfg,
                "cursor": {},
                "workspace_cwd": str(tmp_path),
            },
        )
        assert code == 0, err
        assert res and res["status"] == "pending"

        # First observe records baseline
        code, res, err = _run_adapter(
            "jira_issue.py",
            {
                "protocol": "codex-monitor/v1",
                "phase": "observe",
                "config": cfg,
                "cursor": {},
                "workspace_cwd": str(tmp_path),
            },
        )
        assert code == 0, err
        assert res and res["status"] == "pending"
        cursor = res["cursor"]
        assert cursor["initialized"] is True

        # Ignored author's new comment stays pending
        state["fields"]["comment"]["comments"].append(
            {
                "id": "101",
                "author": {"name": "alice", "displayName": "Alice"},
                "body": "Self follow-up",
            }
        )
        code, res, err = _run_adapter(
            "jira_issue.py",
            {
                "protocol": "codex-monitor/v1",
                "phase": "observe",
                "config": cfg,
                "cursor": cursor,
                "workspace_cwd": str(tmp_path),
            },
        )
        assert code == 0, err
        assert res and res["status"] == "pending"
        cursor = res["cursor"]

        # Another author's comment triggers terminal succeeded
        state["fields"]["comment"]["comments"].append(
            {
                "id": "102",
                "author": {"name": "bob", "displayName": "Bob Reviewer"},
                "body": "Approved, you can proceed!",
            }
        )
        code, res, err = _run_adapter(
            "jira_issue.py",
            {
                "protocol": "codex-monitor/v1",
                "phase": "observe",
                "config": cfg,
                "cursor": cursor,
                "workspace_cwd": str(tmp_path),
            },
        )
        assert code == 0, err
        assert res and res["status"] == "terminal" and res["outcome"] == "succeeded"
        assert res["evidence"]["author"] == "Bob Reviewer"
        assert res["evidence"]["comment_id"] == "102"
        assert res["source_url"] == f"{base_url}/browse/PROJ-42"

        # Status change triggers terminal succeeded when comments are already seen
        cursor = res["cursor"]
        state["fields"]["status"]["name"] = "In Progress"
        code, res, err = _run_adapter(
            "jira_issue.py",
            {
                "protocol": "codex-monitor/v1",
                "phase": "observe",
                "config": cfg,
                "cursor": cursor,
                "workspace_cwd": str(tmp_path),
            },
        )
        assert code == 0, err
        assert res and res["status"] == "terminal" and res["outcome"] == "succeeded"
        assert res["evidence"]["event"] == "status_changed"
        assert res["evidence"]["status"] == "In Progress"
    finally:
        server.shutdown()
        server.server_close()


def test_file_change_adapter_modes_and_boundary(tmp_path: Path) -> None:
    target = tmp_path / "artifact.txt"
    cfg = build_file_change_config(subject_id="art", path="artifact.txt", mode="exists")
    code, res, _ = _run_adapter(
        "file_change.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": cfg,
            "cursor": {},
            "workspace_cwd": str(tmp_path),
        },
    )
    assert code == 0 and res and res["status"] == "pending"

    target.write_text("hello", encoding="utf-8")
    code, res, _ = _run_adapter(
        "file_change.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": cfg,
            "cursor": {},
            "workspace_cwd": str(tmp_path),
        },
    )
    assert code == 0 and res and res["status"] == "terminal" and res["outcome"] == "succeeded"

    # Modified mode: baseline then update
    mod_cfg = build_file_change_config(subject_id="art", path="artifact.txt", mode="modified")
    code, res, _ = _run_adapter(
        "file_change.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": mod_cfg,
            "cursor": {},
            "workspace_cwd": str(tmp_path),
        },
    )
    assert code == 0 and res and res["status"] == "pending"
    cursor = res["cursor"]

    target.write_text("hello world!", encoding="utf-8")
    code, res, _ = _run_adapter(
        "file_change.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": mod_cfg,
            "cursor": cursor,
            "workspace_cwd": str(tmp_path),
        },
    )
    assert code == 0 and res and res["status"] == "terminal" and res["outcome"] == "succeeded"

    # Path traversal outside workspace_cwd must fail closed
    escape_cfg = build_file_change_config(subject_id="esc", path="../outside.txt", mode="exists")
    code, _, err = _run_adapter(
        "file_change.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "validate",
            "config": escape_cfg,
            "cursor": {},
            "workspace_cwd": str(tmp_path),
        },
    )
    assert code != 0
    assert "inside the monitor cwd" in err


def test_github_pr_adapter_review_and_checks(tmp_path: Path) -> None:
    payload_file = tmp_path / "pr.json"
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(
        f"#!/bin/sh\ncat {json.dumps(str(payload_file))}\n",
        encoding="utf-8",
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    pr_state: dict[str, Any] = {
        "state": "OPEN",
        "url": "https://github.com/acme/repo/pull/7",
        "title": "Upgrade rooster",
        "mergeStateStatus": "BLOCKED",
        "comments": [],
        "reviews": [],
        "statusCheckRollup": [{"name": "pytest", "status": "IN_PROGRESS", "conclusion": ""}],
    }
    payload_file.write_text(json.dumps(pr_state), encoding="utf-8")

    cfg = build_github_pr_config(
        repo="acme/repo",
        pr_number=7,
        watch_checks=True,
        ignore_authors=["me"],
    )
    code, res, err = _run_adapter(
        "github_pr.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": cfg,
            "cursor": {},
            "workspace_cwd": str(tmp_path),
        },
        env={"GH_BIN": str(fake_gh)},
    )
    assert code == 0, err
    assert res and res["status"] == "pending"
    cursor = res["cursor"]

    # New review by teammate triggers terminal succeeded
    pr_state["reviews"].append(
        {
            "id": "rev-1",
            "author": {"login": "reviewer"},
            "state": "APPROVED",
            "body": "LGTM!",
        }
    )
    payload_file.write_text(json.dumps(pr_state), encoding="utf-8")
    code, res, err = _run_adapter(
        "github_pr.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": cfg,
            "cursor": cursor,
            "workspace_cwd": str(tmp_path),
        },
        env={"GH_BIN": str(fake_gh)},
    )
    assert code == 0, err
    assert res and res["status"] == "terminal" and res["outcome"] == "succeeded"
    assert res["evidence"]["event"] == "review_approved"
    assert res["evidence"]["author"] == "reviewer"

    # Failing CI check triggers terminal failed
    pr_state["statusCheckRollup"] = [
        {"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}
    ]
    payload_file.write_text(json.dumps(pr_state), encoding="utf-8")
    code, res, err = _run_adapter(
        "github_pr.py",
        {
            "protocol": "codex-monitor/v1",
            "phase": "observe",
            "config": cfg,
            "cursor": res["cursor"],
            "workspace_cwd": str(tmp_path),
        },
        env={"GH_BIN": str(fake_gh)},
    )
    assert code == 0, err
    assert res and res["status"] == "terminal" and res["outcome"] == "failed"
