"""Temporal activities: all non-deterministic I/O lives here."""

from __future__ import annotations

import asyncio

from temporalio import activity
from temporalio.exceptions import ApplicationError

from .adapters import AdapterError, observe
from .models import (
    OBSERVATION_DEGRADED,
    Observation,
    ObserveRequest,
    WakeBatch,
    WakeDeliveryResult,
)
from .observability import METRICS
from .redaction import redact_text
from .settings import Settings
from .wake import deliver_wake_batch, notify_wake_failure


@activity.defn(name="observe_monitor")
async def observe_monitor_activity(request: ObserveRequest) -> Observation:
    settings = Settings.from_env()
    METRICS.increment("rooster_observations_total")
    try:
        observation = await asyncio.to_thread(observe, request, settings)
    except AdapterError as exc:
        METRICS.increment("rooster_observation_failures_total")
        raise ApplicationError(
            redact_text(exc, limit=2000),
            type="ObservationError",
        ) from exc
    if (
        observation.status == OBSERVATION_DEGRADED
        and observation.evidence.get("error_type") == "AdapterSecurityError"
    ):
        METRICS.increment("rooster_observation_security_failures_total")
    return observation


@activity.defn(name="deliver_wake")
async def deliver_wake_activity(batch: WakeBatch) -> WakeDeliveryResult:
    METRICS.increment("rooster_wake_attempts_total")
    result = await asyncio.to_thread(deliver_wake_batch, batch, Settings.from_env())
    METRICS.increment(f"rooster_wake_{result.status.lower()}_total")
    return result


@activity.defn(name="notify_wake_failure")
async def notify_wake_failure_activity(thread_id: str, event_ids: list[str]) -> None:
    await asyncio.to_thread(
        notify_wake_failure, thread_id, event_ids, Settings.from_env()
    )
