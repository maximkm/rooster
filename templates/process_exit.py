#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): watch a local PID until exit with PID-reuse protection."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

MAX_LABEL_CHARS = 160
MAX_TAIL_BYTES = 4096


def fail(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def read_request() -> dict:
    try:
        request = json.load(sys.stdin)
    except json.JSONDecodeError:
        fail("stdin must contain one JSON object")
    if not isinstance(request, dict) or request.get("protocol") != "codex-monitor/v1":
        fail("unsupported protocol")
    return request


def _resolve_workspace_file(raw_path: object, cwd: Path, field: str) -> Path | None:
    if raw_path is None:
        return None
    if not isinstance(raw_path, str) or not raw_path.strip():
        fail(f"config.{field} must be a non-empty path")
    candidate = Path(raw_path.strip())
    if not candidate.is_absolute():
        candidate = cwd / candidate
    resolved = candidate.resolve(strict=False)
    if resolved != cwd and not resolved.is_relative_to(cwd):
        fail(f"config.{field} must resolve inside the monitor workspace_cwd")
    return resolved


def validate(request: dict) -> tuple[dict, Path | None, Path | None]:
    config = request.get("config")
    if not isinstance(config, dict):
        fail("config must be an object")
    pid = config.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        fail("config.pid must be a positive integer")
    raw_workspace = request.get("workspace_cwd")
    if raw_workspace is None:
        cwd = Path.cwd().resolve()
    elif not isinstance(raw_workspace, str) or not Path(raw_workspace).is_absolute():
        fail("workspace_cwd must be an absolute path")
    else:
        try:
            cwd = Path(raw_workspace).resolve(strict=True)
        except OSError as exc:
            fail(f"workspace_cwd cannot be resolved: {exc}")
        if not cwd.is_dir():
            fail("workspace_cwd must be an existing directory")
    exit_code_file = _resolve_workspace_file(config.get("exit_code_file"), cwd, "exit_code_file")
    log_file = _resolve_workspace_file(config.get("log_file"), cwd, "log_file")
    expected_start = config.get("expected_start_time")
    if expected_start is not None and (
        not isinstance(expected_start, str) or not expected_start.strip() or len(expected_start) > 120
    ):
        fail("config.expected_start_time must be a non-empty string <= 120 chars")
    label = config.get("label")
    if label is not None and (
        not isinstance(label, str)
        or not label.strip()
        or len(label) > MAX_LABEL_CHARS
        or any(ord(char) < 32 or ord(char) == 127 for char in label)
    ):
        fail(f"config.label must be a safe string of at most {MAX_LABEL_CHARS} chars")
    return config, exit_code_file, log_file


def output(payload: dict) -> None:
    payload["protocol"] = "codex-monitor/v1"
    json.dump(payload, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")


def _process_start_time(pid: int) -> str | None:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    try:
        result = subprocess.run(
            ["/bin/ps", "-o", "stat=,lstart=", "-p", str(pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = result.stdout.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    parts = text.split(None, 1)
    if not parts or parts[0].startswith("Z"):
        return None
    return parts[1].strip() if len(parts) > 1 else None


def _read_exit_code(path: Path | None) -> int | None:
    if path is None or not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
        return int(raw.splitlines()[0].strip())
    except (OSError, ValueError, IndexError):
        return None


def _read_log_tail(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - MAX_TAIL_BYTES))
            data = stream.read(MAX_TAIL_BYTES)
        lines = data.decode("utf-8", errors="replace").splitlines()
        return "\n".join(lines[-10:])[:1500]
    except OSError:
        return None


def main() -> None:
    request = read_request()
    config, exit_code_file, log_file = validate(request)
    pid = int(config["pid"])
    prefix = f"{config['label']}: " if config.get("label") else f"PID {pid}: "

    if request.get("phase") == "validate":
        output({"status": "pending", "summary": f"Process exit adapter config is valid for PID {pid}."})
        return

    cursor = request.get("cursor") if isinstance(request.get("cursor"), dict) else {}
    recorded_start = cursor.get("lstart") or config.get("expected_start_time")
    current_start = _process_start_time(pid)

    exited = current_start is None or (
        isinstance(recorded_start, str) and recorded_start != current_start
    )
    if not exited:
        output({
            "status": "pending",
            "summary": f"{prefix}process is still running.",
            "evidence": {"pid": pid, "running": True, "lstart": current_start},
            "cursor": {"lstart": recorded_start or current_start},
        })
        return

    exit_code = _read_exit_code(exit_code_file)
    log_tail = _read_log_tail(log_file)
    outcome = "failed" if (exit_code is not None and exit_code != 0) else "succeeded"
    evidence: dict[str, object] = {
        "pid": pid,
        "running": False,
        "pid_reused": bool(current_start is not None and recorded_start != current_start),
    }
    if exit_code is not None:
        evidence["exit_code"] = exit_code
    if log_tail:
        evidence["log_tail"] = log_tail

    code_note = f" with exit code {exit_code}" if exit_code is not None else ""
    output({
        "status": "terminal",
        "outcome": outcome,
        "summary": f"{prefix}process exited{code_note}.",
        "evidence": evidence,
        "cursor": {"lstart": recorded_start},
    })


if __name__ == "__main__":
    main()
