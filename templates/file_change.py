#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): watch a local file or directory for creation, removal, growth, or modification."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

MAX_LABEL_CHARS = 160
MAX_HASH_BYTES = 16 * 1024 * 1024
VALID_MODES = {"exists", "missing", "modified", "size_at_least"}


def fail(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def read_request() -> dict:
    try:
        value = json.load(sys.stdin)
    except json.JSONDecodeError:
        fail("stdin must contain one JSON object")
    if not isinstance(value, dict) or value.get("protocol") != "codex-monitor/v1":
        fail("unsupported protocol")
    return value


def validate(request: dict) -> tuple[dict, Path]:
    config = request.get("config")
    if not isinstance(config, dict):
        fail("config must be an object")
    raw_path = config.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        fail("config.path must be a non-empty path")
    raw_workspace = request.get("workspace_cwd")
    if raw_workspace is None:
        cwd = Path.cwd().resolve()
    elif not isinstance(raw_workspace, str) or not Path(raw_workspace).is_absolute():
        fail("workspace_cwd must be an absolute path")
    else:
        try:
            cwd = Path(raw_workspace).resolve(strict=True)
        except OSError as exc:
            fail(f"workspace_cwd is not accessible: {exc}")
        if not cwd.is_dir():
            fail("workspace_cwd must be an existing directory")
    candidate = Path(raw_path.strip())
    if not candidate.is_absolute():
        candidate = cwd / candidate
    resolved = candidate.resolve(strict=False)
    if resolved != cwd and not resolved.is_relative_to(cwd):
        fail("config.path must resolve inside the monitor cwd")

    mode = config.get("mode", "exists")
    if not isinstance(mode, str) or mode not in VALID_MODES:
        fail(f"config.mode must be one of {sorted(VALID_MODES)}")
    if mode == "size_at_least":
        min_bytes = config.get("min_bytes")
        if isinstance(min_bytes, bool) or not isinstance(min_bytes, int) or min_bytes < 0:
            fail("config.min_bytes must be a non-negative integer for size_at_least mode")
    hash_content = config.get("hash_content", True)
    if not isinstance(hash_content, bool):
        fail("config.hash_content must be a boolean")
    label = config.get("label")
    if label is not None and (
        not isinstance(label, str)
        or not label.strip()
        or len(label) > MAX_LABEL_CHARS
        or any(ord(char) < 32 or ord(char) == 127 for char in label)
    ):
        fail(f"config.label must be a safe string of at most {MAX_LABEL_CHARS} chars")
    return config, resolved


def _bounded_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    remaining = MAX_HASH_BYTES
    with path.open("rb") as stream:
        while remaining > 0:
            chunk = stream.read(min(65536, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def _snapshot(path: Path, hash_content: bool) -> dict:
    if not path.exists():
        return {"exists": False, "is_file": False, "size": 0, "mtime_ns": 0, "sha256": None}
    stat = path.stat()
    is_file = path.is_file()
    digest = _bounded_sha256(path) if (hash_content and is_file and stat.st_size <= MAX_HASH_BYTES) else None
    return {
        "exists": True,
        "is_file": is_file,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": digest,
    }


def output(payload: dict) -> None:
    payload["protocol"] = "codex-monitor/v1"
    json.dump(payload, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")


def main() -> None:
    request = read_request()
    config, target = validate(request)
    mode = config.get("mode", "exists")
    prefix = f"{config['label']}: " if config.get("label") else f"{target.name}: "
    if request.get("phase") == "validate":
        output(
            {
                "status": "pending",
                "summary": f"File change adapter configuration is valid ({mode}).",
            }
        )
        return

    snap = _snapshot(target, config.get("hash_content", True))
    if mode == "exists":
        if snap["exists"]:
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": f"{prefix}path exists ({snap['size']} bytes).",
                    "evidence": {"path": str(target), "exists": True, "size": snap["size"]},
                }
            )
            return
        output(
            {
                "status": "pending",
                "summary": f"{prefix}waiting for path to exist.",
                "evidence": {"path": str(target), "exists": False},
            }
        )
        return

    if mode == "missing":
        if not snap["exists"]:
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": f"{prefix}path is now missing.",
                    "evidence": {"path": str(target), "exists": False},
                }
            )
            return
        output(
            {
                "status": "pending",
                "summary": f"{prefix}path still exists ({snap['size']} bytes).",
                "evidence": {"path": str(target), "exists": True, "size": snap["size"]},
            }
        )
        return

    if mode == "size_at_least":
        min_bytes = config["min_bytes"]
        if snap["exists"] and snap["size"] >= min_bytes:
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": f"{prefix}path reached {snap['size']} bytes (>= {min_bytes}).",
                    "evidence": {"path": str(target), "size": snap["size"], "min_bytes": min_bytes},
                }
            )
            return
        output(
            {
                "status": "pending",
                "summary": f"{prefix}waiting for size >= {min_bytes} (currently {snap['size']}).",
                "evidence": {"path": str(target), "exists": snap["exists"], "size": snap["size"]},
            }
        )
        return

    # mode == "modified"
    cursor = request.get("cursor") if isinstance(request.get("cursor"), dict) else {}
    if not cursor.get("initialized"):
        output(
            {
                "status": "pending",
                "summary": f"{prefix}baseline recorded (exists={snap['exists']}, size={snap['size']}).",
                "evidence": {"path": str(target), "exists": snap["exists"], "size": snap["size"]},
                "cursor": {"initialized": True, **snap},
            }
        )
        return

    changed_fields = [
        key for key in ("exists", "size", "mtime_ns", "sha256") if cursor.get(key) != snap.get(key)
    ]
    if changed_fields:
        output(
            {
                "status": "terminal",
                "outcome": "succeeded",
                "summary": f"{prefix}path modified ({', '.join(changed_fields)}).",
                "evidence": {
                    "path": str(target),
                    "changed": ",".join(changed_fields),
                    "exists": snap["exists"],
                    "size": snap["size"],
                    "previous_size": cursor.get("size"),
                },
                "cursor": {"initialized": True, **snap},
            }
        )
        return

    output(
        {
            "status": "pending",
            "summary": f"{prefix}no change detected.",
            "evidence": {"path": str(target), "exists": snap["exists"], "size": snap["size"]},
            "cursor": {"initialized": True, **snap},
        }
    )


if __name__ == "__main__":
    main()
