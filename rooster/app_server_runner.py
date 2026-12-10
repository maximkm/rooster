"""Detached App Server client that starts one existing Codex task turn."""

from __future__ import annotations

import json
import selectors
import subprocess
import sys
import time
from typing import Any

from . import __version__
from .redaction import redact_text

START_TIMEOUT_SEC = 45
TURN_TIMEOUT_SEC = 24 * 60 * 60


def _emit(event_type: str, **values: Any) -> None:
    print(
        json.dumps({"type": event_type, **values}, ensure_ascii=False, sort_keys=True),
        flush=True,
    )


def _read_request() -> dict[str, str]:
    try:
        value = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise ValueError("runner stdin must be one JSON object") from exc
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("runner request schema_version must be 1")
    result = {}
    for key in ("codex_bin", "thread_id", "prompt"):
        item = value.get(key)
        if not isinstance(item, str) or not item:
            raise ValueError(f"runner request {key} must be a non-empty string")
        result[key] = item
    return result


def _send(stream: Any, value: dict[str, Any]) -> None:
    stream.write((json.dumps(value, separators=(",", ":")) + "\n").encode("utf-8"))
    stream.flush()


def _reject_server_request(stream: Any, message: dict[str, Any]) -> None:
    request_id = message.get("id")
    if request_id is None or "method" not in message:
        return
    _send(
        stream,
        {
            "id": request_id,
            "error": {
                "code": -32000,
                "message": "Rooster cannot approve or answer interactive requests",
            },
        },
    )


def run() -> int:
    request = _read_request()
    proc = subprocess.Popen(
        [request["codex_bin"], "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
    )
    assert (
        proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    )
    _send(
        proc.stdin,
        {
            "method": "initialize",
            "id": 0,
            "params": {
                "clientInfo": {
                    "name": "rooster",
                    "title": "Rooster",
                    "version": __version__,
                }
            },
        },
    )
    _send(proc.stdin, {"method": "initialized", "params": {}})
    _send(
        proc.stdin,
        {
            "method": "thread/resume",
            "id": 1,
            "params": {"threadId": request["thread_id"]},
        },
    )

    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
    selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
    start_deadline = time.monotonic() + START_TIMEOUT_SEC
    turn_deadline: float | None = None
    stderr_tail = bytearray()
    turn_started = False
    exit_code = 1
    try:
        while selector.get_map() and proc.poll() is None:
            deadline = turn_deadline if turn_deadline is not None else start_deadline
            if time.monotonic() >= deadline:
                _emit("turn.timeout" if turn_started else "turn.start_failed")
                break
            for key, _ in selector.select(0.25):
                stream = proc.stdout if key.data == "stdout" else proc.stderr
                line = stream.readline()
                if not line:
                    selector.unregister(key.fileobj)
                    continue
                if key.data == "stderr":
                    stderr_tail.extend(line)
                    if len(stderr_tail) > 64 * 1024:
                        del stderr_tail[: len(stderr_tail) - 64 * 1024]
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if message.get("id") == 1:
                    if "error" in message:
                        _emit("turn.start_failed", stage="thread/resume")
                        return 1
                    _send(
                        proc.stdin,
                        {
                            "method": "turn/start",
                            "id": 2,
                            "params": {
                                "threadId": request["thread_id"],
                                "input": [{"type": "text", "text": request["prompt"]}],
                            },
                        },
                    )
                elif message.get("id") == 2:
                    if "error" in message:
                        _emit("turn.start_failed", stage="turn/start")
                        return 1
                    result = message.get("result") or {}
                    turn = result.get("turn") if isinstance(result, dict) else None
                    turn_id = turn.get("id") if isinstance(turn, dict) else None
                    _emit(
                        "turn.started",
                        thread_id=request["thread_id"],
                        turn_id=turn_id,
                    )
                    turn_started = True
                    turn_deadline = time.monotonic() + TURN_TIMEOUT_SEC
                    exit_code = 0
                elif message.get("method") == "turn/completed":
                    _emit("turn.completed", thread_id=request["thread_id"])
                    return 0
                else:
                    _reject_server_request(proc.stdin, message)
    finally:
        selector.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if exit_code != 0 and stderr_tail:
            print(
                redact_text(stderr_tail.decode("utf-8", errors="replace"), limit=2000),
                file=sys.stderr,
            )
    return exit_code


def main() -> None:
    try:
        raise SystemExit(run())
    except (OSError, ValueError) as exc:
        print(redact_text(exc), file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
