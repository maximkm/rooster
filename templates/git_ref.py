#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): watch a Git remote ref for new commits or tags."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

MAX_OUTPUT_BYTES = 256 * 1024
MAX_LABEL_CHARS = 160
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
REF_RE = re.compile(r"^[A-Za-z0-9._/@{}-]{1,200}$")
MODES = {"changed", "exists", "matches"}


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


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_remote(remote: object) -> str:
    if (
        not isinstance(remote, str)
        or not remote.strip()
        or len(remote) > 300
        or remote.strip().startswith("-")
        or _has_control_chars(remote)
    ):
        fail("config.remote must be a safe non-empty remote name or URL")
    remote_clean = remote.strip()
    # Reject Git remote helper syntax such as ext::..., fd::..., helper::...
    stripped_ipv6 = re.sub(r"\[[0-9a-fA-F:]+\]", "", remote_clean)
    if "::" in stripped_ipv6:
        fail("config.remote must not use Git remote helper '::' syntax")
    if "://" in remote_clean:
        parsed = urlsplit(remote_clean)
        if parsed.scheme.lower() not in {"https", "http", "ssh", "git", "file"}:
            fail("config.remote URL scheme must be https, http, ssh, git, or file")
        if parsed.password is not None:
            fail("config.remote URL must not contain inline credentials")
        if parsed.username is not None and parsed.scheme.lower() != "ssh":
            fail("config.remote URL must not contain inline credentials")
    elif "@" in remote_clean:
        userinfo = remote_clean.split("@", 1)[0]
        if ":" in userinfo:
            fail("config.remote must not contain inline credentials")
    return remote_clean


def validate_config(config: object) -> dict:
    if not isinstance(config, dict):
        fail("config must be an object")
    _validate_remote(config.get("remote", "origin"))
    ref = config.get("ref")
    if (
        not isinstance(ref, str)
        or not REF_RE.fullmatch(ref.strip())
        or ref.strip().startswith("-")
        or ".." in ref
    ):
        fail("config.ref must be a safe non-empty Git ref (e.g. refs/heads/main or main)")
    mode = config.get("mode", "changed")
    if mode not in MODES:
        fail(f"config.mode must be one of {sorted(MODES)}")
    expected_sha = config.get("expected_sha")
    if mode == "matches":
        if not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha.strip()):
            fail("config.expected_sha must be a 7-40 hex SHA for mode='matches'")
    elif expected_sha is not None and (
        not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha.strip())
    ):
        fail("config.expected_sha must be a 7-40 hex SHA when provided")
    timeout = config.get("timeout_sec", 12)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 15:
        fail("config.timeout_sec must be between 1 and 15")
    label = config.get("label")
    if label is not None and (
        not isinstance(label, str)
        or not label.strip()
        or len(label) > MAX_LABEL_CHARS
        or any(ord(char) < 32 or ord(char) == 127 for char in label)
    ):
        fail(f"config.label must be a safe string of at most {MAX_LABEL_CHARS} chars")
    return config


def output(payload: dict) -> None:
    if isinstance(payload.get("summary"), str) and len(payload["summary"]) > 1800:
        payload["summary"] = payload["summary"][:1800]
    payload["protocol"] = "codex-monitor/v1"
    json.dump(payload, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")


def _git_bin() -> str:
    raw = os.environ.get("GIT_BIN") or "git"
    resolved = shutil.which(raw) if "/" not in raw else raw
    if not resolved or not os.path.isfile(resolved):
        fail(f"git CLI not found: {raw}")
    return resolved


def _ls_remote(remote: str, ref: str, cwd: Path, timeout_sec: float) -> tuple[str | None, str | None]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ALLOW_PROTOCOL"] = "https:http:ssh:git:file"
    try:
        result = subprocess.run(
            [_git_bin(), "ls-remote", "--", remote, ref],
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_sec,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        fail(f"git ls-remote failed: {exc}")
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()[:500]
        fail(f"git ls-remote exited {result.returncode}: {err}")
    if len(result.stdout) > MAX_OUTPUT_BYTES:
        fail("git ls-remote output exceeded 256 KiB")
    lines = [
        line.strip()
        for line in result.stdout.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    if not lines:
        return None, None
    accepted_refs = {ref, f"refs/heads/{ref}", f"refs/tags/{ref}"}
    if ref == "HEAD":
        accepted_refs.add("HEAD")
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[1] in accepted_refs:
            return parts[0], parts[1]
    return None, None


def main() -> None:
    request = read_request()
    config = validate_config(request.get("config"))
    remote = config.get("remote", "origin").strip()
    ref = config["ref"].strip()
    mode = config.get("mode", "changed")
    timeout_sec = float(config.get("timeout_sec", 12))
    prefix = f"{config['label']}: " if config.get("label") else f"{ref}: "

    if request.get("phase") == "validate":
        output({"status": "pending", "summary": f"Git ref adapter config is valid for {remote} {ref}."})
        return

    raw_ws = request.get("workspace_cwd")
    cwd = Path(raw_ws).resolve() if isinstance(raw_ws, str) and Path(raw_ws).is_dir() else Path.cwd().resolve()
    sha, matched_ref = _ls_remote(remote, ref, cwd, timeout_sec)
    cursor = request.get("cursor") if isinstance(request.get("cursor"), dict) else {}
    initialized = bool(cursor.get("initialized"))
    baseline_sha = cursor.get("baseline_sha")
    next_cursor = {
        "initialized": True,
        "baseline_sha": baseline_sha if initialized else sha,
        "last_sha": sha,
    }
    short_sha = sha[:10] if sha else "missing"

    if mode == "exists":
        if sha is not None:
            output({
                "status": "terminal",
                "outcome": "succeeded",
                "summary": f"{prefix}ref {matched_ref} exists at {short_sha}.",
                "evidence": {"remote": remote, "ref": matched_ref or ref, "sha": sha},
                "cursor": next_cursor,
            })
            return
        output({
            "status": "pending",
            "summary": f"{prefix}ref not found on {remote} yet.",
            "evidence": {"remote": remote, "ref": ref, "sha": None},
            "cursor": next_cursor,
        })
        return

    if mode == "matches":
        expected = config["expected_sha"].strip().lower()
        if sha is not None and sha.lower().startswith(expected):
            output({
                "status": "terminal",
                "outcome": "succeeded",
                "summary": f"{prefix}ref {matched_ref} reached expected SHA {short_sha}.",
                "evidence": {"remote": remote, "ref": matched_ref or ref, "sha": sha},
                "cursor": next_cursor,
            })
            return
        output({
            "status": "pending",
            "summary": f"{prefix}ref is at {short_sha} (waiting for {expected[:10]}).",
            "evidence": {"remote": remote, "ref": matched_ref or ref, "sha": sha},
            "cursor": next_cursor,
        })
        return

    # mode == "changed"
    if not initialized:
        output({
            "status": "pending",
            "summary": f"{prefix}baseline recorded at {short_sha}.",
            "evidence": {"remote": remote, "ref": matched_ref or ref, "sha": sha},
            "cursor": next_cursor,
        })
        return
    if sha != baseline_sha:
        prev_short = str(baseline_sha)[:10] if baseline_sha else "missing"
        output({
            "status": "terminal",
            "outcome": "succeeded",
            "summary": f"{prefix}ref updated {prev_short} -> {short_sha}.",
            "evidence": {
                "remote": remote,
                "ref": matched_ref or ref,
                "previous_sha": baseline_sha,
                "sha": sha,
            },
            "cursor": next_cursor,
        })
        return
    output({
        "status": "pending",
        "summary": f"{prefix}unchanged at {short_sha}.",
        "evidence": {"remote": remote, "ref": matched_ref or ref, "sha": sha},
        "cursor": next_cursor,
    })


if __name__ == "__main__":
    main()
