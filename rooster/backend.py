"""Idempotent launchd-backed backend health and startup checks."""

from __future__ import annotations

import fcntl
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .redaction import redact_text
from .settings import Settings

TEMPORAL_LABEL = "dev.rooster.temporal"
WORKER_LABEL = "dev.rooster.worker"
LEGACY_LABELS = (
    "com.openai.codex-monitor.worker",
    "com.openai.codex-monitor.temporal",
)


@dataclass(frozen=True)
class BackendStatus:
    ready: bool
    temporal_up: bool
    worker_up: bool
    disabled: bool
    setup_required: bool
    detail: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _target_host_port(target: str) -> tuple[str, int]:
    host, separator, raw_port = target.rpartition(":")
    if not separator or not host:
        raise ValueError("Temporal target must be host:port")
    port = int(raw_port)
    if not 1 <= port <= 65535:
        raise ValueError("Temporal port is outside 1..65535")
    return host, port


def temporal_port_up(settings: Settings, timeout: float = 0.5) -> bool:
    try:
        host, port = _target_host_port(settings.temporal_target)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def worker_heartbeat_age(settings: Settings) -> float | None:
    try:
        with settings.worker_heartbeat.open("r", encoding="utf-8") as stream:
            data = json.load(stream)
        timestamp = float(data["timestamp"])
        if not math.isfinite(timestamp) or timestamp > time.time() + 5:
            return None
    except (
        FileNotFoundError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        json.JSONDecodeError,
    ):
        return None
    return max(0.0, time.time() - timestamp)


def worker_up(settings: Settings) -> bool:
    age = worker_heartbeat_age(settings)
    if age is None or age > 20:
        return False
    try:
        data = json.loads(settings.worker_heartbeat.read_text())
        pid = data["pid"]
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
            return False
        os.kill(pid, 0)
        active = settings.data_dir / "current"
        if active.exists():
            source = data.get("runtime_source")
            if not isinstance(source, str) or not Path(source).is_absolute():
                return False
            if not Path(source).resolve().is_relative_to(active.resolve()):
                return False
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return True


def launchd_loaded(label: str) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        result = subprocess.run(
            ["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


def _kickstart(label: str) -> None:
    result = subprocess.run(
        ["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=10,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"launchctl kickstart {label} failed: "
            f"{redact_text(result.stderr.decode('utf-8', errors='replace'))}"
        )


def inspect_backend(settings: Settings | None = None) -> BackendStatus:
    settings = settings or Settings.from_env()
    disabled = settings.disabled_marker.exists()
    temporal = temporal_port_up(settings)
    worker = worker_up(settings)
    loaded = launchd_loaded(TEMPORAL_LABEL) and launchd_loaded(WORKER_LABEL)
    return BackendStatus(
        ready=temporal and worker and not disabled,
        temporal_up=temporal,
        worker_up=worker,
        disabled=disabled,
        setup_required=not loaded,
        detail=(
            "backend disabled by operator"
            if disabled
            else "backend ready"
            if temporal and worker
            else "launchd services are not installed"
            if not loaded
            else "backend services are starting or unhealthy"
        ),
    )


def ensure_backend(
    settings: Settings | None = None, timeout_sec: int = 20
) -> BackendStatus:
    settings = settings or Settings.from_env()
    settings.ensure_runtime_dirs()
    with settings.ensure_lock.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        current = inspect_backend(settings)
        if current.disabled or current.ready or current.setup_required:
            return current
        try:
            if not current.temporal_up:
                _kickstart(TEMPORAL_LABEL)
            if not current.worker_up:
                _kickstart(WORKER_LABEL)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            return BackendStatus(
                ready=False,
                temporal_up=temporal_port_up(settings),
                worker_up=worker_up(settings),
                disabled=False,
                setup_required=False,
                detail=redact_text(exc),
            )
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            current = inspect_backend(settings)
            if current.ready:
                return current
            time.sleep(0.25)
        return inspect_backend(settings)


def write_worker_heartbeat(settings: Settings) -> None:
    settings.ensure_runtime_dirs()
    payload = {
        "schema_version": 1,
        "pid": os.getpid(),
        "runtime_source": str(Path(__file__).resolve()),
        "timestamp": time.time(),
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }
    fd, temp_name = tempfile.mkstemp(
        prefix=".worker-heartbeat.", dir=settings.state_dir
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, settings.worker_heartbeat)
    finally:
        try:
            Path(temp_name).unlink()
        except FileNotFoundError:
            pass
