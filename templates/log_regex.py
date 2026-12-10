#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): incrementally classify a local UTF-8 log."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

MAX_READ_BYTES = 1024 * 1024
OVERLAP_BYTES = 2048
MAX_PATTERN_CHARS = 512
MAX_LABEL_CHARS = 160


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


def patterns(config: dict, name: str) -> list[re.Pattern[str]]:
    raw = config.get(name, [])
    if not isinstance(raw, list) or len(raw) > 20:
        fail(f"config.{name} must be a list with at most 20 regexes")
    compiled = []
    for expression in raw:
        if (
            not isinstance(expression, str)
            or not expression
            or len(expression) > MAX_PATTERN_CHARS
        ):
            fail(f"config.{name} contains an invalid regex")
        try:
            compiled.append(re.compile(expression))
        except re.error as exc:
            fail(f"config.{name} regex is invalid: {exc}")
    return compiled


def validate(request: dict) -> tuple[dict, Path, dict[str, list[re.Pattern[str]]]]:
    config = request.get("config")
    if not isinstance(config, dict):
        fail("config must be an object")
    raw_file = config.get("file")
    if not isinstance(raw_file, str) or not raw_file:
        fail("config.file must be a non-empty path")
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
    candidate = Path(raw_file)
    if not candidate.is_absolute():
        candidate = cwd / candidate
    resolved = candidate.resolve(strict=False)
    if resolved != cwd and not resolved.is_relative_to(cwd):
        fail("config.file must resolve inside the monitor cwd")
    groups = {
        "failed": patterns(config, "failure_patterns"),
        "cancelled": patterns(config, "cancel_patterns"),
        "anomaly": patterns(config, "anomaly_patterns"),
        "succeeded": patterns(config, "success_patterns"),
    }
    if not any(groups.values()):
        fail("at least one terminal pattern is required")
    label = config.get("label")
    if label is not None and (
        not isinstance(label, str)
        or not label.strip()
        or len(label) > MAX_LABEL_CHARS
        or any(ord(char) < 32 or ord(char) == 127 for char in label)
    ):
        fail(f"config.label must be a safe string of at most {MAX_LABEL_CHARS} chars")
    return config, resolved, groups


def output(payload: dict) -> None:
    payload["protocol"] = "codex-monitor/v1"
    json.dump(payload, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")


def main() -> None:
    request = read_request()
    config, log_file, groups = validate(request)
    prefix = f"{config['label']}: " if config.get("label") else ""
    if request.get("phase") == "validate":
        output(
            {
                "status": "pending",
                "summary": "Log regex adapter configuration is valid.",
            }
        )
        return
    if not log_file.exists() or not log_file.is_file():
        output(
            {
                "status": "pending",
                "summary": f"{prefix}log file does not exist yet.",
                "cursor": {"offset": 0},
            }
        )
        return

    cursor = request.get("cursor") or {}
    offset = cursor.get("offset", 0) if isinstance(cursor, dict) else 0
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        fail("cursor.offset must be a non-negative integer")
    with log_file.open("rb") as stream:
        metadata = os.fstat(stream.fileno())
        identity = [metadata.st_dev, metadata.st_ino]
        previous_identity = (
            cursor.get("file_identity") if isinstance(cursor, dict) else None
        )
        if offset > metadata.st_size or (
            previous_identity is not None and previous_identity != identity
        ):
            offset = 0
        # Re-read a bounded overlap; cursor retains no potentially sensitive log text.
        scan_offset = max(0, offset - OVERLAP_BYTES)
        stream.seek(scan_offset)
        data = stream.read(MAX_READ_BYTES)
        next_offset = stream.tell()
    if scan_offset > 0:
        while data and (data[0] & 0xC0) == 0x80:
            data = data[1:]
            scan_offset += 1
    next_cursor = {"offset": next_offset, "file_identity": identity}
    new_bytes = max(0, next_offset - offset)
    text = data.decode("utf-8", errors="replace")
    for outcome in ("failed", "cancelled", "anomaly", "succeeded"):
        for expression in groups[outcome]:
            match = expression.search(text)
            if match:
                matched = match.group(0)[:500]
                output(
                    {
                        "status": "terminal",
                        "outcome": outcome,
                        "summary": f"{prefix}{outcome} pattern matched.",
                        "evidence": {
                            "matched_text": matched,
                            "offset": scan_offset
                            + len(text[: match.start()].encode("utf-8")),
                        },
                        "cursor": next_cursor,
                    }
                )
                return
    output(
        {
            "status": "pending",
            "summary": f"{prefix}no terminal pattern in {new_bytes} new log bytes.",
            "evidence": {"bytes_scanned": len(data), "new_bytes": new_bytes},
            "cursor": next_cursor,
        }
    )


if __name__ == "__main__":
    main()
