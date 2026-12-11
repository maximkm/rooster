"""Lightweight foreground monitor: the same adapters without Temporal.

`rooster watch` is meant to run as an agent's background command (Claude
Code `run_in_background`). It polls with the same adapters, retry and
degradation rules as `MonitorWorkflow`, stays silent while the source is
pending, and exits with one wake-formatted event, so the agent pays for exactly
one turn. It lives and dies with its parent process; use the durable MCP
monitor when the wait must survive the session, a restart or a sleep.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any

from .adapters import AdapterError, observe
from .ids import (
    antigravity_thread_id,
    claude_thread_id,
    event_id,
    make_monitor_id,
    validate_subject_id,
)
from .markers import event_marker
from .models import (
    OBSERVATION_ANOMALY,
    OBSERVATION_CANCELLED,
    OBSERVATION_DEGRADED,
    OBSERVATION_FAILED,
    OBSERVATION_PENDING,
    OBSERVATION_SUCCEEDED,
    OBSERVATION_TIMED_OUT,
    TERMINAL_OBSERVATIONS,
    MonitorEvent,
    MonitorSpec,
    Observation,
    ObserveRequest,
)
from .process import run_capped_process
from .redaction import redact_text
from .settings import Settings
from .validation import (
    MAX_DEADLINE,
    normalize_poll_interval,
    utc_now,
    validate_config,
)
from .wake import build_wake_prompt

OBSERVE_ATTEMPTS = 3
DEGRADED_AFTER_ERRORS = 5
DEFAULT_WATCH_DURATION = timedelta(hours=24)
LOCAL_THREAD_ID = "watch-local"

EXIT_SUCCEEDED = 0
EXIT_FAILED = 1  # failed, cancelled or anomaly: the source needs attention
EXIT_TIMED_OUT = 2
EXIT_DEGRADED = 3

_DURATION = re.compile(r"(\d+)([smhd])")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(value: str) -> timedelta:
    """Parse `90m`, `6h`, `1d12h` style durations."""
    text = value.strip().lower()
    parts = _DURATION.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        raise ValueError("duration must look like 30m, 6h or 1d12h")
    total = timedelta(seconds=sum(int(n) * _UNITS[u] for n, u in parts))
    if total <= timedelta(0) or total > MAX_DEADLINE:
        raise ValueError("duration must be positive and at most 30 days")
    return total


@dataclass(frozen=True)
class WatchTarget:
    adapter_type: str
    adapter_name: str
    subject_id: str
    config: dict[str, Any]


def build_spec(
    target: WatchTarget,
    *,
    poll_interval_sec: int,
    duration: timedelta,
    workspace_cwd: Path,
    now: datetime | None = None,
) -> MonitorSpec:
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    agy_conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if session:
        thread_id = claude_thread_id(session)
    elif agy_conv:
        thread_id = antigravity_thread_id(agy_conv)
    else:
        thread_id = LOCAL_THREAD_ID
    subject_id = validate_subject_id(target.subject_id)
    started = now or utc_now()
    return MonitorSpec(
        schema_version=1,
        monitor_id=make_monitor_id(
            thread_id=thread_id,
            adapter_type=target.adapter_type,
            adapter_name=target.adapter_name,
            subject_id=subject_id,
            generation=1,
        ),
        thread_id=thread_id,
        workspace_cwd=str(workspace_cwd.resolve()),
        adapter_type=target.adapter_type,
        adapter_name=target.adapter_name,
        subject_id=subject_id,
        config=validate_config(target.config),
        poll_interval_sec=normalize_poll_interval(poll_interval_sec),
        deadline_at=(started + duration).isoformat().replace("+00:00", "Z"),
        generation=1,
        created_at=started.isoformat().replace("+00:00", "Z"),
    )


COMMAND_TIMEOUT_SEC = 60
COMMAND_TAIL_LINES = 20
# Checked in this order: a failure line wins over a success line in one output.
COMMAND_GROUPS = (
    ("failure_patterns", OBSERVATION_FAILED),
    ("anomaly_patterns", OBSERVATION_ANOMALY),
    ("cancel_patterns", OBSERVATION_CANCELLED),
    ("success_patterns", OBSERVATION_SUCCEEDED),
)


def build_command_config(
    argv: list[str],
    *,
    subject_id: str,
    success_patterns: list[str] | None = None,
    failure_patterns: list[str] | None = None,
    cancel_patterns: list[str] | None = None,
    anomaly_patterns: list[str] | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Probe-command config. CLI-only: the agent already owns its shell, so this
    adds no authority; MCP/Temporal monitors keep the registered-adapter rule."""
    from .presets import build_log_regex_config

    if not argv or not all(isinstance(item, str) and item for item in argv):
        raise ValueError("command must be a non-empty argv")
    patterns = build_log_regex_config(
        subject_id=subject_id,
        file="<command>",
        success_patterns=success_patterns,
        failure_patterns=failure_patterns,
        cancel_patterns=cancel_patterns,
        anomaly_patterns=anomaly_patterns,
        label=label,
    )
    patterns.pop("file")
    for name, _ in COMMAND_GROUPS:
        for expression in patterns[name]:
            try:
                re.compile(expression)
            except re.error as exc:
                raise ValueError(f"invalid regex {expression!r}: {exc}") from exc
    return {"argv": list(argv), **patterns}


def observe_command(request: ObserveRequest, _settings: Settings) -> Observation:
    """Run the probe once and classify its whole stdout against the regexes.

    A nonzero exit or timeout is a transient observation error (for example a
    dropped ssh connection), never a verdict about the watched job.
    """
    config = request.spec.config
    try:
        result = run_capped_process(
            config["argv"],
            cwd=Path(request.spec.workspace_cwd),
            env=os.environ,
            timeout_sec=COMMAND_TIMEOUT_SEC,
        )
    except OSError as exc:
        raise AdapterError(f"probe command failed to start: {exc}") from exc
    stdout = result.stdout.decode("utf-8", errors="replace")
    if result.timed_out or result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()[-500:]
        reason = "timed out" if result.timed_out else f"exited {result.returncode}"
        raise AdapterError(f"probe command {reason}: {stderr}")
    lines = stdout.splitlines()
    tail = "\n".join(lines[-COMMAND_TAIL_LINES:])
    for name, status in COMMAND_GROUPS:
        for expression in config[name]:
            pattern = re.compile(expression)
            matched = next((line for line in lines if pattern.search(line)), None)
            if matched is not None:
                return Observation(
                    status=status,
                    summary=f"{config['label']}: {name.split('_')[0]} pattern "
                    f"matched: {matched.strip()[:300]}",
                    # The tail spares the woken agent a follow-up probe.
                    evidence={"pattern": expression, "output_tail": tail[-1500:]},
                )
    return Observation(status=OBSERVATION_PENDING, summary="no pattern matched")


def _deadline(spec: MonitorSpec) -> datetime:
    return datetime.fromisoformat(spec.deadline_at.replace("Z", "+00:00")).astimezone(
        timezone.utc
    )


def run_watch(
    spec: MonitorSpec,
    settings: Settings,
    *,
    output: IO[str],
    log: IO[str],
    observe_fn: Callable[[ObserveRequest, Settings], Observation] = observe,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] = utc_now,
    json_output: bool = False,
) -> int:
    """Poll until a terminal, timeout or degraded state; print one event; exit."""
    deadline = _deadline(spec)
    cursor: dict[str, Any] = {}
    attempt = 0
    consecutive_errors = 0
    last_error = ""
    log.write(
        f"rooster watch: {spec.adapter_name} {spec.subject_id!r} every "
        f"{spec.poll_interval_sec}s until {spec.deadline_at}\n"
    )
    log.flush()
    while True:
        if clock() >= deadline:
            return _finish(
                spec,
                Observation(
                    status=OBSERVATION_TIMED_OUT,
                    summary=f"Watch deadline reached at {spec.deadline_at}.",
                    evidence={"deadline_at": spec.deadline_at},
                ),
                "timeout",
                output,
                clock,
                json_output=json_output,
            )
        attempt += 1
        observation = None
        for retry in range(OBSERVE_ATTEMPTS):
            try:
                observation = observe_fn(
                    ObserveRequest(spec=spec, attempt=attempt, cursor=cursor), settings
                )
                break
            except AdapterError as exc:
                last_error = redact_text(exc, limit=2000)
                if retry + 1 < OBSERVE_ATTEMPTS:
                    sleep(min(5, 2**retry))
        if observation is None:
            consecutive_errors += 1
            if consecutive_errors >= DEGRADED_AFTER_ERRORS:
                return _finish(
                    spec,
                    Observation(
                        status=OBSERVATION_DEGRADED,
                        summary=f"Watch source failed {consecutive_errors} consecutive checks.",
                        evidence={"last_error": last_error},
                    ),
                    "degraded",
                    output,
                    clock,
                    json_output=json_output,
                )
            sleep(_remaining(spec, consecutive_errors, deadline, clock))
            continue
        consecutive_errors = 0
        cursor = observation.cursor
        if observation.status == OBSERVATION_DEGRADED:
            return _finish(
                spec, observation, "degraded", output, clock, json_output=json_output
            )
        if observation.status in TERMINAL_OBSERVATIONS:
            return _finish(
                spec, observation, "terminal", output, clock, json_output=json_output
            )
        sleep(_remaining(spec, 0, deadline, clock))


def _remaining(
    spec: MonitorSpec,
    consecutive_errors: int,
    deadline: datetime,
    clock: Callable[[], datetime],
) -> float:
    # Same backoff as MonitorWorkflow._degraded_interval, capped by the deadline.
    exponent = min(4, max(0, consecutive_errors - 1)) if consecutive_errors else 0
    interval = min(300, spec.poll_interval_sec * (2**exponent))
    left = (deadline - clock()).total_seconds()
    return max(0.0, min(float(interval), left))


def _finish(
    spec: MonitorSpec,
    observation: Observation,
    kind: str,
    output: IO[str],
    clock: Callable[[], datetime],
    *,
    json_output: bool = False,
) -> int:
    event = MonitorEvent(
        event_id=event_id(spec.monitor_id, 1, kind),
        monitor_id=spec.monitor_id,
        thread_id=spec.thread_id,
        kind=kind,
        observation=observation.status,
        summary=observation.summary,
        evidence=observation.evidence,
        source_url=observation.source_url,
        observed_at=clock().isoformat(),
    )
    if json_output:
        payload = asdict(event)
        payload["marker"] = event_marker(event.event_id)
        output.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
    else:
        output.write(build_wake_prompt([event]) + "\n")
    output.flush()
    if observation.status == OBSERVATION_SUCCEEDED:
        return EXIT_SUCCEEDED
    if observation.status == OBSERVATION_TIMED_OUT:
        return EXIT_TIMED_OUT
    if observation.status == OBSERVATION_DEGRADED:
        return EXIT_DEGRADED
    return EXIT_FAILED
