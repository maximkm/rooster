"""Antigravity wake transport: local background waiter handoff.

An active Antigravity session runs ``rooster wait`` via ``run_command`` in the
background (short ``WaitMsBeforeAsync``). The waiter consumes zero model turns
while idle; when Temporal delivers an event batch into the session inbox, the
waiter prints the wake prompt and exits, and Antigravity reactively resumes the
conversation with the command output.

Coordination files live under ``state/antigravity-sessions/<sha256[:32]>/``:
- ``presence.lock`` — shared flock held by the session's MCP server while open.
- ``waiter.lock`` — exclusive flock held by the single live waiter.
- ``inbox/<batch>.json`` -> ``claimed/<batch>.waiter`` by atomic rename.
- ``acks/<batch>.json`` — written after the waiter flushes the prompt.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .ids import validate_antigravity_conversation_id
from .models import (
    DELIVERY_DELIVERED,
    DELIVERY_UNKNOWN,
    WakeBatch,
    WakeDeliveryResult,
)
from .settings import Settings

WAITER_ACK_TIMEOUT_SEC = 30
WAITER_BUSY = 3
_presence_fds: dict[str, int] = {}


@dataclass(frozen=True)
class AntigravitySessionPaths:
    root: Path

    @property
    def presence_lock(self) -> Path:
        return self.root / "presence.lock"

    @property
    def waiter_lock(self) -> Path:
        return self.root / "waiter.lock"

    @property
    def inbox(self) -> Path:
        return self.root / "inbox"

    @property
    def claimed(self) -> Path:
        return self.root / "claimed"

    @property
    def acks(self) -> Path:
        return self.root / "acks"


def session_paths(conversation_id: str, settings: Settings) -> AntigravitySessionPaths:
    key = hashlib.sha256(
        validate_antigravity_conversation_id(conversation_id).encode("utf-8")
    ).hexdigest()
    return AntigravitySessionPaths(settings.antigravity_state_dir / key[:32])


def _ensure_dirs(paths: AntigravitySessionPaths) -> None:
    for directory in (paths.root, paths.inbox, paths.claimed, paths.acks):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)


def _lock_is_held(file_path: Path) -> bool:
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


def hold_antigravity_presence(conversation_id: str, settings: Settings) -> None:
    """Mark an Antigravity conversation as open for the lifetime of this process."""
    if conversation_id in _presence_fds:
        return
    paths = session_paths(conversation_id, settings)
    settings.ensure_runtime_dirs()
    _ensure_dirs(paths)
    fd = os.open(paths.presence_lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        fcntl.flock(fd, fcntl.LOCK_SH)
    _presence_fds[conversation_id] = fd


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


def _requeue_orphaned_claims(paths: AntigravitySessionPaths) -> None:
    """Return unacknowledged waiter claims to inbox when no waiter holds the lock."""
    if not paths.claimed.is_dir():
        return
    for claimed in list(paths.claimed.glob("*.waiter")):
        key = claimed.stem
        if (paths.acks / f"{key}.json").is_file():
            claimed.unlink(missing_ok=True)
            continue
        target = paths.inbox / f"{key}.json"
        if target.exists():
            claimed.unlink(missing_ok=True)
            continue
        try:
            os.replace(claimed, target)
        except OSError:
            pass


def deliver_antigravity_batch(
    batch: WakeBatch,
    conversation_id: str,
    prompt: str,
    event_ids: set[str],
    settings: Settings,
) -> WakeDeliveryResult:
    """Enqueue a wake batch for an Antigravity background waiter and await ack."""
    paths = session_paths(conversation_id, settings)
    _ensure_dirs(paths)
    key = batch_key(batch)
    ack_file = paths.acks / f"{key}.json"
    if ack_file.is_file():
        return WakeDeliveryResult(
            DELIVERY_DELIVERED, "Antigravity waiter already acknowledged this batch"
        )

    waiter_armed = _lock_is_held(paths.waiter_lock)
    if not waiter_armed:
        _requeue_orphaned_claims(paths)

    inbox_file = paths.inbox / f"{key}.json"
    claimed_file = paths.claimed / f"{key}.waiter"
    if not inbox_file.exists() and not claimed_file.exists():
        _atomic_json(
            inbox_file,
            {
                "schema_version": 1,
                "batch_key": key,
                "conversation_id": conversation_id,
                "event_ids": sorted(event_ids),
                "prompt": prompt,
                "enqueued_at": time.time(),
            },
        )

    if not waiter_armed:
        return WakeDeliveryResult(
            DELIVERY_UNKNOWN,
            "Antigravity waiter is not armed; batch is queued in inbox until "
            "`rooster wait` runs in the background",
        )

    deadline = time.monotonic() + WAITER_ACK_TIMEOUT_SEC
    while time.monotonic() < deadline:
        if ack_file.is_file():
            return WakeDeliveryResult(
                DELIVERY_DELIVERED,
                "Antigravity background waiter flushed the event batch",
            )
        if not _lock_is_held(paths.waiter_lock):
            _requeue_orphaned_claims(paths)
            break
        time.sleep(0.1)

    if ack_file.is_file():
        return WakeDeliveryResult(
            DELIVERY_DELIVERED,
            "Antigravity background waiter flushed the event batch",
        )
    return WakeDeliveryResult(
        DELIVERY_UNKNOWN,
        "Antigravity waiter did not acknowledge the batch within timeout; "
        "batch remains queued for retry",
    )


def _inbox_entries_by_mtime(paths: AntigravitySessionPaths) -> list[Path]:
    entries = list(paths.inbox.glob("*.json"))

    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    return sorted(entries, key=_mtime)


def run_antigravity_waiter(
    conversation_id: str,
    settings: Settings,
    *,
    output: IO[str] = sys.stdout,
    poll_interval_sec: float = 0.5,
    timeout_sec: float | None = None,
    rearm_hint: str | None = None,
) -> int:
    """Block until one or more batches arrive in the Antigravity inbox, print them, and exit."""
    paths = session_paths(conversation_id, settings)
    settings.ensure_runtime_dirs()
    _ensure_dirs(paths)

    lock_fd = os.open(paths.waiter_lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                "rooster wait: waiter is already armed for this Antigravity conversation",
                file=sys.stderr,
            )
            return WAITER_BUSY

        # We now exclusively own the waiter lock: recover any claims left behind
        # by a previously crashed or SIGKILLed waiter.
        _requeue_orphaned_claims(paths)

        deadline = (
            time.monotonic() + timeout_sec if timeout_sec is not None else None
        )
        while True:
            entries = _inbox_entries_by_mtime(paths)
            if entries:
                prompts: list[str] = []
                acked: list[tuple[Path, Path, dict[str, Any]]] = []
                for entry in entries:
                    claimed = paths.claimed / f"{entry.stem}.waiter"
                    try:
                        os.replace(entry, claimed)
                    except FileNotFoundError:
                        continue
                    try:
                        payload = json.loads(claimed.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                        # Remove corrupt claim so Temporal retries can re-enqueue cleanly.
                        claimed.unlink(missing_ok=True)
                        continue
                    prompt_text = payload.get("prompt")
                    if isinstance(prompt_text, str) and prompt_text.strip():
                        prompts.append(prompt_text.strip())
                    acked.append((claimed, paths.acks / f"{entry.stem}.json", payload))
                if prompts:
                    try:
                        output.write("\n\n".join(prompts) + "\n")
                        if rearm_hint:
                            output.write(rearm_hint + "\n")
                        output.flush()
                    except Exception:
                        # Requeue before propagating so batches are never stranded.
                        for claimed, _, _ in acked:
                            try:
                                os.replace(claimed, paths.inbox / f"{claimed.stem}.json")
                            except OSError:
                                pass
                        raise
                    for claimed, ack_file, payload in acked:
                        _atomic_json(
                            ack_file,
                            {
                                "schema_version": 1,
                                "batch_key": payload.get("batch_key", claimed.stem),
                                "acked_at": time.time(),
                            },
                        )
                        claimed.unlink(missing_ok=True)
                    return 0
            if deadline is not None and time.monotonic() >= deadline:
                output.write("(rooster wait timed out with no events.)\n")
                output.flush()
                return 2
            time.sleep(max(0.1, poll_interval_sec))
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def antigravity_transport_snapshot(
    conversation_id: str, settings: Settings
) -> dict[str, Any]:
    paths = session_paths(conversation_id, settings)
    waiter_armed = _lock_is_held(paths.waiter_lock)
    session_open = _lock_is_held(paths.presence_lock)
    inbox_count = len(list(paths.inbox.glob("*.json"))) if paths.inbox.is_dir() else 0
    claimed_count = (
        len(list(paths.claimed.glob("*.waiter"))) if paths.claimed.is_dir() else 0
    )
    return {
        "mode": "antigravity-waiter",
        "conversation_id": conversation_id,
        "session_open": session_open,
        "waiter_armed": waiter_armed,
        "pending_batches": inbox_count + claimed_count,
        "ready": True,
        "detail": (
            "Antigravity background waiter is armed and ready for reactive wake"
            if waiter_armed
            else "Start `rooster wait` in the background (`run_command` with short "
            "WaitMsBeforeAsync) after creating durable monitors, or use `rooster watch` "
            "directly for in-session waits"
        ),
    }
