"""Durable wire contracts. Keep fields primitive for Temporal compatibility."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

LIFECYCLE_RUNNING = "RUNNING"
LIFECYCLE_PAUSED = "PAUSED"
LIFECYCLE_TERMINAL = "TERMINAL"

OBSERVATION_PENDING = "PENDING"
OBSERVATION_SUCCEEDED = "SUCCEEDED"
OBSERVATION_FAILED = "FAILED"
OBSERVATION_CANCELLED = "CANCELLED"
OBSERVATION_ANOMALY = "ANOMALY"
OBSERVATION_DEGRADED = "DEGRADED"
OBSERVATION_TIMED_OUT = "TIMED_OUT"

TERMINAL_OBSERVATIONS = frozenset(
    {
        OBSERVATION_SUCCEEDED,
        OBSERVATION_FAILED,
        OBSERVATION_CANCELLED,
        OBSERVATION_ANOMALY,
        OBSERVATION_TIMED_OUT,
    }
)

DELIVERY_NOT_REQUIRED = "NOT_REQUIRED"
DELIVERY_QUEUED = "QUEUED"
DELIVERY_DELIVERED = "DELIVERED"
DELIVERY_UNKNOWN = "UNKNOWN"
DELIVERY_FAILED = "FAILED"


@dataclass
class MonitorSpec:
    schema_version: int
    monitor_id: str
    thread_id: str
    workspace_cwd: str
    adapter_type: str
    adapter_name: str
    subject_id: str
    config: dict[str, Any]
    poll_interval_sec: int
    deadline_at: str
    generation: int
    created_at: str
    permission_profile: str | None = None


@dataclass
class ObserveRequest:
    spec: MonitorSpec
    attempt: int
    cursor: dict[str, Any] = field(default_factory=dict)


@dataclass
class Observation:
    status: str
    summary: str
    evidence: dict[str, Any] = field(default_factory=dict)
    cursor: dict[str, Any] = field(default_factory=dict)
    source_url: str | None = None
    raw_state: str | None = None


@dataclass
class MonitorEvent:
    event_id: str
    monitor_id: str
    thread_id: str
    kind: str
    observation: str
    summary: str
    evidence: dict[str, Any]
    source_url: str | None
    observed_at: str


@dataclass
class MonitorState:
    spec: MonitorSpec
    lifecycle: str = LIFECYCLE_RUNNING
    observation: str = OBSERVATION_PENDING
    delivery: str = DELIVERY_NOT_REQUIRED
    observation_count: int = 0
    run_observation_count: int = 0
    consecutive_errors: int = 0
    degradation_episode: int = 0
    degraded_event_sent: bool = False
    event_sequence: int = 0
    cursor: dict[str, Any] = field(default_factory=dict)
    last_observation: Observation | None = None
    last_error: str | None = None
    recent_events: list[MonitorEvent] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DispatcherInput:
    thread_id: str
    workspace_cwd: str


@dataclass
class DispatcherState:
    thread_id: str
    workspace_cwd: str
    pending: list[MonitorEvent] = field(default_factory=list)
    events: dict[str, MonitorEvent] = field(default_factory=dict)
    delivery_by_event: dict[str, str] = field(default_factory=dict)
    error_by_event: dict[str, str] = field(default_factory=dict)
    batches_completed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WakeBatch:
    thread_id: str
    workspace_cwd: str
    events: list[MonitorEvent]


@dataclass
class WakeDeliveryResult:
    status: str
    detail: str
    pid: int | None = None


@dataclass
class RetryWakeRequest:
    event_id: str
