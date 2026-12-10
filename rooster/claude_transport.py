"""Claude Code wake transport: local waiter handoff with headless resume fallback.

An attended Claude Code session arms ``rooster wait`` as a background
command. The waiter costs no model turns; when it prints a batch and exits,
Claude Code re-invokes the agent natively. Each session directory holds:

- ``presence.lock`` — shared flock held by the session's MCP process while the
  session is loaded. A held lock forbids headless resume: a second writer on an
  open transcript would fork the conversation.
- ``waiter.lock`` — exclusive flock held by the single live waiter.
- ``inbox/<batch>.json`` — undelivered batch; ownership moves by atomic rename
  into ``claimed/<batch>.<owner>`` so the waiter and the headless fallback can
  never both deliver one batch.
- ``acks/<batch>.json`` — written after the waiter has flushed the prompt.

Delivery truth stays with the dispatcher; these files are coordination
evidence, not a second lifecycle database.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .ids import claude_session_id, validate_claude_session_id
from .markers import contains_event
from .models import (
    DELIVERY_DELIVERED,
    DELIVERY_FAILED,
    DELIVERY_UNKNOWN,
    WakeBatch,
    WakeDeliveryResult,
)
from .redaction import redact_text
from .settings import Settings

WAITER_ACK_TIMEOUT_SEC = 30
HEADLESS_START_TIMEOUT_SEC = 30
SYNTHETIC_MODEL = "<synthetic>"
MAX_TRANSCRIPT_SCAN_BYTES = 256 * 1024 * 1024
# Session-scoped variables of the worker's own environment must never leak into
# the resumed process, or it would believe it is a child of another session.
_SESSION_ENV_PREFIXES = ("CLAUDE_CODE_", "CLAUDECODE")
_ENV_KEEP = {
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
}

_presence_fds: dict[str, int] = {}


@dataclass(frozen=True)
class SessionPaths:
    root: Path

    @property
    def presence_lock(self) -> Path:
        return self.root / "presence.lock"

    @property
    def waiter_lock(self) -> Path:
        return self.root / "waiter.lock"

    @property
    def headless_lock(self) -> Path:
        return self.root / "headless.lock"

    @property
    def inbox(self) -> Path:
        return self.root / "inbox"

    @property
    def claimed(self) -> Path:
        return self.root / "claimed"

    @property
    def acks(self) -> Path:
        return self.root / "acks"

    @property
    def logs(self) -> Path:
        return self.root / "headless-logs"


def session_paths(session_id: str, settings: Settings) -> SessionPaths:
    key = hashlib.sha256(validate_claude_session_id(session_id).encode()).hexdigest()
    return SessionPaths(settings.claude_state_dir / key[:32])


def _ensure_dirs(paths: SessionPaths) -> None:
    for directory in (paths.root, paths.inbox, paths.claimed, paths.acks, paths.logs):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)


def _lock_is_held(file_path: Path) -> bool:
    """Probe a flock without creating lifecycle state; absent file means not held."""
    try:
        fd = os.open(file_path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def hold_session_presence(session_id: str, settings: Settings) -> None:
    """Mark the session as loaded for the lifetime of this (MCP) process."""
    if session_id in _presence_fds:
        return
    paths = session_paths(session_id, settings)
    settings.ensure_runtime_dirs()
    _ensure_dirs(paths)
    fd = os.open(paths.presence_lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        # Only an exclusive probe can block us, and only momentarily.
        fcntl.flock(fd, fcntl.LOCK_SH)
    _presence_fds[session_id] = fd


def batch_key(batch: WakeBatch) -> str:
    source = "\n".join(sorted(event.event_id for event in batch.events))
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:32]


def _atomic_json(file_path: Path, payload: dict[str, Any]) -> None:
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{file_path.name}.", suffix=".tmp", dir=file_path.parent
    )
    os.chmod(tmp_name, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, file_path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


# Transcript evidence ---------------------------------------------------------


def transcript_path(session_id: str, settings: Settings) -> Path | None:
    projects = settings.claude_config_dir / "projects"
    matches = sorted(projects.glob(f"*/{validate_claude_session_id(session_id)}.jsonl"))
    return matches[0] if matches else None


def _record_text(record: dict[str, Any]) -> str:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return json.dumps(content, ensure_ascii=False) if content is not None else ""


def transcript_confirms_markers(
    session_id: str, event_ids: set[str], settings: Settings
) -> bool | None:
    """True only if every marker reached the model and got a real reply.

    A failed headless attempt (for example, not logged in) still appends the
    user message plus a synthetic assistant record, so a marker alone does not
    prove delivery.
    """
    path = transcript_path(session_id, settings)
    if path is None:
        return None
    awaiting: set[str] = set()
    confirmed: set[str] = set()
    try:
        with path.open("rb") as stream:
            if path.stat().st_size > MAX_TRANSCRIPT_SCAN_BYTES:
                stream.seek(-MAX_TRANSCRIPT_SCAN_BYTES, os.SEEK_END)
                stream.readline()
            for line in stream:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("type") == "user":
                    text = _record_text(record)
                    awaiting |= contains_event(text, event_ids)
                elif record.get("type") == "assistant" and awaiting:
                    message = record.get("message")
                    model = message.get("model") if isinstance(message, dict) else None
                    if model and model != SYNTHETIC_MODEL:
                        confirmed |= awaiting
                        awaiting = set()
    except OSError:
        return None
    return confirmed >= event_ids


# Delivery --------------------------------------------------------------------


def _requeue_orphaned_claims(paths: SessionPaths, key: str) -> None:
    """A waiter that died between claim and ack leaves an undelivered batch."""
    lock_fd = os.open(paths.waiter_lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            orphan = paths.claimed / f"{key}.waiter"
            if orphan.exists() and not (paths.acks / f"{key}.json").exists():
                try:
                    os.replace(orphan, paths.inbox / f"{key}.json")
                except FileNotFoundError:
                    pass
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def deliver_claude_batch(
    batch: WakeBatch, prompt: str, event_ids: set[str], settings: Settings
) -> WakeDeliveryResult:
    session_id = claude_session_id(batch.thread_id)
    if session_id is None:
        raise ValueError("not a Claude Code thread")
    settings.ensure_runtime_dirs()
    paths = session_paths(session_id, settings)
    _ensure_dirs(paths)
    key = batch_key(batch)
    ack = paths.acks / f"{key}.json"
    if ack.exists():
        return WakeDeliveryResult(DELIVERY_DELIVERED, "waiter acknowledged this batch")
    if transcript_confirms_markers(session_id, event_ids, settings):
        return WakeDeliveryResult(
            DELIVERY_DELIVERED, "all event markers already reached the session"
        )

    _requeue_orphaned_claims(paths, key)
    inbox_file = paths.inbox / f"{key}.json"
    headless_claim = paths.claimed / f"{key}.headless"
    if not inbox_file.exists() and not any(paths.claimed.glob(f"{key}.*")):
        _atomic_json(
            inbox_file,
            {
                "schema_version": 1,
                "thread_id": batch.thread_id,
                "event_ids": sorted(event.event_id for event in batch.events),
                "prompt": prompt,
                "created_at": time.time(),
            },
        )

    if _lock_is_held(paths.waiter_lock):
        deadline = time.monotonic() + WAITER_ACK_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if ack.exists():
                return WakeDeliveryResult(DELIVERY_DELIVERED, "waiter acknowledged")
            time.sleep(0.25)
        return WakeDeliveryResult(
            DELIVERY_UNKNOWN, "a waiter is armed but has not acknowledged the batch"
        )

    if headless_claim.exists():
        return _confirm_headless(session_id, key, event_ids, paths, settings)
    if _lock_is_held(paths.presence_lock):
        return WakeDeliveryResult(
            DELIVERY_UNKNOWN,
            "Claude Code session is open without an armed waiter; the batch waits "
            "in its inbox for the next `rooster wait`",
        )
    try:
        os.replace(inbox_file, headless_claim)
    except FileNotFoundError:
        # A waiter claimed it between our checks; its ack decides the outcome.
        return WakeDeliveryResult(
            DELIVERY_UNKNOWN, "batch was claimed concurrently; awaiting waiter ack"
        )
    return _start_headless(batch, session_id, key, prompt, event_ids, paths, settings)


def _headless_env() -> dict[str, str]:
    return {
        name: value
        for name, value in os.environ.items()
        if name in _ENV_KEEP or not name.startswith(_SESSION_ENV_PREFIXES)
    }


def runner_command() -> list[str]:
    return [sys.executable, "-m", "rooster.claude_runner"]


def _start_headless(
    batch: WakeBatch,
    session_id: str,
    key: str,
    prompt: str,
    event_ids: set[str],
    paths: SessionPaths,
    settings: Settings,
) -> WakeDeliveryResult:
    lock_fd = os.open(paths.headless_lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.replace(paths.claimed / f"{key}.headless", paths.inbox / f"{key}.json")
            return WakeDeliveryResult(
                DELIVERY_UNKNOWN,
                "a headless Claude Code turn for this session is active",
            )
        stdout_file = paths.logs / f"{key}.jsonl"
        stderr_file = paths.logs / f"{key}.stderr.log"
        try:
            with stdout_file.open("ab") as out, stderr_file.open("ab") as err:
                proc = subprocess.Popen(
                    runner_command(),
                    stdin=subprocess.PIPE,
                    stdout=out,
                    stderr=err,
                    cwd=settings.adapter_runtime_dir,
                    env=_headless_env(),
                    shell=False,
                    start_new_session=True,
                    pass_fds=(lock_fd,),
                )
                assert proc.stdin is not None
                proc.stdin.write(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "claude_bin": settings.claude_bin,
                            "session_id": session_id,
                            "workspace_cwd": batch.workspace_cwd,
                            "prompt": prompt,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                )
                proc.stdin.close()
        except OSError as exc:
            os.replace(paths.claimed / f"{key}.headless", paths.inbox / f"{key}.json")
            return WakeDeliveryResult(
                DELIVERY_FAILED,
                f"headless Claude Code resume failed: {redact_text(exc)}",
            )
    finally:
        # Do not LOCK_UN: the runner shares this open file description.
        os.close(lock_fd)

    deadline = time.monotonic() + HEADLESS_START_TIMEOUT_SEC
    while time.monotonic() < deadline:
        result = _headless_stream_status(stdout_file)
        if result is not None:
            return _settle_headless(result, key, paths, proc.pid)
        if proc.poll() is not None:
            result = _headless_stream_status(stdout_file)
            if result is not None:
                return _settle_headless(result, key, paths, proc.pid)
            return _settle_headless(
                WakeDeliveryResult(
                    DELIVERY_FAILED,
                    f"claude exited {proc.returncode}: {_tail(stderr_file)}",
                ),
                key,
                paths,
                proc.pid,
            )
        time.sleep(0.25)
    return WakeDeliveryResult(
        DELIVERY_UNKNOWN,
        f"headless claude pid {proc.pid} has not produced a model reply yet",
        proc.pid,
    )


def _confirm_headless(
    session_id: str,
    key: str,
    event_ids: set[str],
    paths: SessionPaths,
    settings: Settings,
) -> WakeDeliveryResult:
    result = _headless_stream_status(paths.logs / f"{key}.jsonl")
    if result is not None:
        return _settle_headless(result, key, paths, None)
    if _lock_is_held(paths.headless_lock):
        return WakeDeliveryResult(
            DELIVERY_UNKNOWN, "headless Claude Code turn is still starting"
        )
    # The runner exited without a verdict; hand the batch back for a new attempt.
    os.replace(paths.claimed / f"{key}.headless", paths.inbox / f"{key}.json")
    return WakeDeliveryResult(
        DELIVERY_UNKNOWN, "previous headless attempt ended without a model reply"
    )


def _settle_headless(
    result: WakeDeliveryResult, key: str, paths: SessionPaths, pid: int | None
) -> WakeDeliveryResult:
    claim = paths.claimed / f"{key}.headless"
    if result.status == DELIVERY_FAILED and claim.exists():
        os.replace(claim, paths.inbox / f"{key}.json")
    elif result.status == DELIVERY_DELIVERED:
        _atomic_json(
            paths.acks / f"{key}.json", {"via": "headless", "acked_at": time.time()}
        )
        claim.unlink(missing_ok=True)
    return WakeDeliveryResult(result.status, result.detail, pid)


def _headless_stream_status(stdout_file: Path) -> WakeDeliveryResult | None:
    """Read Claude Code stream-json: a real model reply proves the turn started."""
    try:
        with stdout_file.open("rb") as stream:
            data = stream.read(4 * 1024 * 1024)
    except OSError:
        return None
    synthetic: list[str] = []
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "assistant":
            message = event.get("message") or {}
            model = message.get("model") if isinstance(message, dict) else None
            if model and model != SYNTHETIC_MODEL:
                return WakeDeliveryResult(
                    DELIVERY_DELIVERED, "headless Claude Code turn started"
                )
            synthetic.append(_record_text(event)[:500])
        elif event.get("type") == "result":
            detail = event.get("result") or "; ".join(synthetic) or "no model reply"
            return WakeDeliveryResult(
                DELIVERY_FAILED,
                f"headless Claude Code turn ended without a model reply: "
                f"{redact_text(detail, limit=1000)}",
            )
        elif event.get("type") == "runner_error":
            return WakeDeliveryResult(
                DELIVERY_FAILED, redact_text(event.get("detail", ""), limit=1000)
            )
    return None


def _tail(file_path: Path) -> str:
    try:
        return redact_text(
            file_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        )
    except OSError:
        return ""


# Waiter ----------------------------------------------------------------------

WAITER_BUSY = 3
WAITER_TIMEOUT = 2


def run_waiter(
    session_id: str,
    settings: Settings,
    *,
    output: IO[str],
    poll_interval_sec: float = 1.0,
    timeout_sec: float | None = None,
    rearm_hint: str = "",
) -> int:
    """Block without model turns until a batch arrives, print it, ack, exit."""
    settings.ensure_runtime_dirs()
    paths = session_paths(session_id, settings)
    _ensure_dirs(paths)
    lock_fd = os.open(paths.waiter_lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            output.write("rooster: another waiter is already armed for this session\n")
            return WAITER_BUSY
        # Claims left by a waiter that died before acking are ours to retry.
        for orphan in paths.claimed.glob("*.waiter"):
            key = orphan.name.removesuffix(".waiter")
            if not (paths.acks / f"{key}.json").exists():
                os.replace(orphan, paths.inbox / f"{key}.json")
        deadline = None if timeout_sec is None else time.monotonic() + timeout_sec
        while True:
            claimed = _claim_inbox(paths)
            if claimed:
                return _emit_batches(claimed, paths, output, rearm_hint)
            if deadline is not None and time.monotonic() >= deadline:
                output.write("rooster: wait timed out with no monitor events\n")
                return WAITER_TIMEOUT
            time.sleep(poll_interval_sec)
    finally:
        os.close(lock_fd)


def _claim_inbox(paths: SessionPaths) -> list[tuple[str, Path, dict[str, Any]]]:
    claimed = []

    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    for inbox_file in sorted(paths.inbox.glob("*.json"), key=_mtime):
        key = inbox_file.stem
        target = paths.claimed / f"{key}.waiter"
        try:
            os.replace(inbox_file, target)
        except FileNotFoundError:
            continue
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            target.unlink(missing_ok=True)
            continue
        claimed.append((key, target, payload))
    return claimed


def _emit_batches(
    claimed: list[tuple[str, Path, dict[str, Any]]],
    paths: SessionPaths,
    output: IO[str],
    rearm_hint: str,
) -> int:
    text = "\n\n".join(str(payload.get("prompt", "")) for _, _, payload in claimed)
    if rearm_hint:
        text += "\n\n" + rearm_hint
    try:
        output.write(text + "\n")
        output.flush()
    except OSError:
        for key, target, _ in claimed:
            os.replace(target, paths.inbox / f"{key}.json")
        raise
    for key, target, payload in claimed:
        _atomic_json(
            paths.acks / f"{key}.json",
            {"event_ids": payload.get("event_ids", []), "acked_at": time.time()},
        )
        target.unlink(missing_ok=True)
    return 0


def transport_snapshot(session_id: str, settings: Settings) -> dict[str, Any]:
    paths = session_paths(session_id, settings)
    inbox = list(paths.inbox.glob("*.json")) if paths.inbox.is_dir() else []
    claude_bin = settings.claude_bin
    return {
        "mode": "claude-waiter+headless-resume",
        "session_loaded": _lock_is_held(paths.presence_lock),
        "waiter_armed": _lock_is_held(paths.waiter_lock),
        "undelivered_batches": len(inbox),
        "transcript_found": transcript_path(session_id, settings) is not None,
        "claude_bin": claude_bin,
        "claude_bin_found": Path(claude_bin).is_file()
        or bool(shutil.which(claude_bin)),
        "ready": True,
        "detail": (
            "Arm `rooster wait` in the background so wakes arrive in this "
            "session; when the session is closed, delivery resumes it headlessly "
            "with `claude -p --resume`, which requires a logged-in claude CLI"
        ),
    }
