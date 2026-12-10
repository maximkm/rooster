"""Durable Temporal owners for monitor lifecycle and per-task wake delivery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from . import DISPATCHER_WORKFLOW_NAME, MONITOR_WORKFLOW_NAME
from .ids import dispatcher_workflow_id, event_id
from .models import (
    DELIVERY_DELIVERED,
    DELIVERY_FAILED,
    DELIVERY_QUEUED,
    DELIVERY_UNKNOWN,
    LIFECYCLE_PAUSED,
    LIFECYCLE_RUNNING,
    LIFECYCLE_TERMINAL,
    OBSERVATION_CANCELLED,
    OBSERVATION_DEGRADED,
    OBSERVATION_TIMED_OUT,
    TERMINAL_OBSERVATIONS,
    DispatcherState,
    MonitorEvent,
    MonitorState,
    Observation,
    ObserveRequest,
    RetryWakeRequest,
    WakeBatch,
    WakeDeliveryResult,
)

OBSERVE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=5),
    maximum_attempts=3,
)
NO_ACTIVITY_RETRY = RetryPolicy(maximum_attempts=1)
WAKE_RETRY_DELAYS = (0, 10, 30, 90, 300)


def _parse_deadline(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc)


@workflow.defn(name=MONITOR_WORKFLOW_NAME)
class MonitorWorkflow:
    def __init__(self) -> None:
        self._state: MonitorState | None = None
        self._paused = False
        self._cancel_requested = False

    @workflow.run
    async def run(self, state: MonitorState) -> MonitorState:
        self._state = state
        if workflow.patched("monitor-early-pause-v1"):
            self._paused = self._paused or state.lifecycle == LIFECYCLE_PAUSED
        else:
            self._paused = state.lifecycle == LIFECYCLE_PAUSED
        deadline = _parse_deadline(state.spec.deadline_at)

        while True:
            if self._cancel_requested:
                state.lifecycle = LIFECYCLE_TERMINAL
                state.observation = OBSERVATION_CANCELLED
                state.delivery = "NOT_REQUIRED"
                state.last_error = "monitor cancelled by operator"
                return state
            if workflow.now() >= deadline:
                timeout_observation = Observation(
                    status=OBSERVATION_TIMED_OUT,
                    summary=f"Monitor deadline reached at {state.spec.deadline_at}.",
                    evidence={"deadline_at": state.spec.deadline_at},
                    cursor=state.cursor,
                )
                await self._terminal(timeout_observation, kind="timeout")
                return state
            if self._paused:
                state.lifecycle = LIFECYCLE_PAUSED
                remaining = max(timedelta(seconds=0), deadline - workflow.now())
                try:
                    await workflow.wait_condition(
                        lambda: not self._paused or self._cancel_requested,
                        timeout=remaining,
                    )
                except TimeoutError:
                    pass
                continue

            state.lifecycle = LIFECYCLE_RUNNING
            request = ObserveRequest(
                spec=state.spec,
                attempt=state.observation_count + 1,
                cursor=state.cursor,
            )
            try:
                observation = await workflow.execute_activity(
                    "observe_monitor",
                    request,
                    start_to_close_timeout=timedelta(seconds=20),
                    schedule_to_close_timeout=(
                        deadline - workflow.now()
                        if workflow.patched("monitor-boundaries-v1")
                        else None
                    ),
                    retry_policy=OBSERVE_RETRY,
                    result_type=Observation,
                )
            except ActivityError as exc:
                if workflow.patched("monitor-boundaries-v1") and (
                    self._cancel_requested or workflow.now() >= deadline
                ):
                    continue
                await self._observation_error(str(exc))
                await self._wait_next(self._degraded_interval())
                self._continue_if_needed()
                continue

            if workflow.patched("monitor-boundaries-v1") and (
                self._cancel_requested or workflow.now() >= deadline
            ):
                continue
            state.observation_count += 1
            state.run_observation_count += 1
            state.last_observation = observation
            state.cursor = observation.cursor
            state.last_error = None

            if observation.status == OBSERVATION_DEGRADED:
                state.observation = OBSERVATION_DEGRADED
                state.consecutive_errors += 1
                if not state.degraded_event_sent:
                    await self._emit_event(observation, kind="degraded")
                    state.degraded_event_sent = True
                await self._wait_next(self._degraded_interval())
                self._continue_if_needed()
                continue

            if state.degraded_event_sent:
                state.degradation_episode += 1
            state.consecutive_errors = 0
            state.degraded_event_sent = False
            state.observation = observation.status
            if observation.status in TERMINAL_OBSERVATIONS:
                await self._terminal(observation, kind="terminal")
                return state

            await self._wait_next(state.spec.poll_interval_sec)
            self._continue_if_needed()

    async def _observation_error(self, error: str) -> None:
        assert self._state is not None
        state = self._state
        state.observation_count += 1
        state.run_observation_count += 1
        state.consecutive_errors += 1
        state.last_error = error[:2000]
        if state.consecutive_errors >= 5 and not state.degraded_event_sent:
            observation = Observation(
                status=OBSERVATION_DEGRADED,
                summary=f"Monitor source failed {state.consecutive_errors} consecutive checks.",
                evidence={"last_error": state.last_error},
                cursor=state.cursor,
            )
            state.last_observation = observation
            state.observation = OBSERVATION_DEGRADED
            await self._emit_event(observation, kind="degraded")
            state.degraded_event_sent = True

    def _degraded_interval(self) -> int:
        assert self._state is not None
        exponent = min(4, max(0, self._state.consecutive_errors - 1))
        return min(300, self._state.spec.poll_interval_sec * (2**exponent))

    async def _wait_next(self, seconds: int) -> None:
        timeout = timedelta(seconds=seconds)
        if workflow.patched("monitor-boundaries-v1"):
            assert self._state is not None
            remaining = _parse_deadline(self._state.spec.deadline_at) - workflow.now()
            timeout = max(timedelta(0), min(timeout, remaining))
        try:
            await workflow.wait_condition(
                lambda: self._paused or self._cancel_requested,
                timeout=timeout,
            )
        except TimeoutError:
            pass

    def _continue_if_needed(self) -> None:
        assert self._state is not None
        if workflow.patched("monitor-boundaries-v1") and self._cancel_requested:
            return
        if self._state.run_observation_count >= 1000:
            self._state.run_observation_count = 0
            workflow.continue_as_new(self._state)

    async def _terminal(self, observation: Observation, *, kind: str) -> None:
        assert self._state is not None
        self._state.last_observation = observation
        self._state.observation = observation.status
        await self._emit_event(observation, kind=kind)
        self._state.lifecycle = LIFECYCLE_TERMINAL

    async def _emit_event(self, observation: Observation, *, kind: str) -> None:
        assert self._state is not None
        state = self._state
        state.event_sequence += 1
        event = MonitorEvent(
            event_id=event_id(state.spec.monitor_id, state.event_sequence, kind),
            monitor_id=state.spec.monitor_id,
            thread_id=state.spec.thread_id,
            kind=kind,
            observation=observation.status,
            summary=observation.summary,
            evidence=observation.evidence,
            source_url=observation.source_url,
            observed_at=workflow.now().isoformat(),
        )
        state.recent_events = (state.recent_events + [event])[-20:]
        state.delivery = DELIVERY_QUEUED
        dispatcher = workflow.get_external_workflow_handle(
            dispatcher_workflow_id(state.spec.thread_id)
        )
        await dispatcher.signal("enqueue", event)

    @workflow.signal(name="pause")
    def pause(self) -> None:
        self._paused = True
        if self._state is not None and self._state.lifecycle != LIFECYCLE_TERMINAL:
            self._state.lifecycle = LIFECYCLE_PAUSED

    @workflow.signal(name="resume")
    def resume(self) -> None:
        self._paused = False
        if self._state is not None and self._state.lifecycle != LIFECYCLE_TERMINAL:
            self._state.lifecycle = LIFECYCLE_RUNNING

    @workflow.signal(name="cancel")
    def cancel(self) -> None:
        self._cancel_requested = True

    @workflow.query(name="status")
    def status(self) -> MonitorState:
        if self._state is None:
            raise RuntimeError("workflow state is not initialized")
        return self._state


@workflow.defn(name=DISPATCHER_WORKFLOW_NAME)
class WakeDispatcherWorkflow:
    @workflow.init
    def __init__(self, state: DispatcherState) -> None:
        # A signal can arrive in the first activation before run() starts.
        self._state: DispatcherState | None = state

    @workflow.run
    async def run(self, state: DispatcherState) -> None:
        self._state = state
        while True:
            await workflow.wait_condition(lambda: bool(state.pending))
            await workflow.sleep(timedelta(seconds=3))
            batch_events = state.pending[:20]
            del state.pending[:20]
            batch = WakeBatch(
                thread_id=state.thread_id,
                workspace_cwd=state.workspace_cwd,
                events=batch_events,
            )
            for event in batch_events:
                state.delivery_by_event[event.event_id] = DELIVERY_QUEUED
                state.error_by_event.pop(event.event_id, None)

            final_result = WakeDeliveryResult(DELIVERY_FAILED, "wake was not attempted")
            for index, delay in enumerate(WAKE_RETRY_DELAYS):
                if delay:
                    await workflow.sleep(timedelta(seconds=delay))
                try:
                    result = await workflow.execute_activity(
                        "deliver_wake",
                        batch,
                        start_to_close_timeout=timedelta(seconds=45),
                        retry_policy=NO_ACTIVITY_RETRY,
                        result_type=WakeDeliveryResult,
                    )
                except ActivityError as exc:
                    result = WakeDeliveryResult(DELIVERY_UNKNOWN, str(exc)[:2000])
                final_result = result
                if result.status == DELIVERY_DELIVERED:
                    break
                if result.status == DELIVERY_FAILED and workflow.patched(
                    "dispatcher-fail-fast-v1"
                ):
                    break
                if (
                    result.status == DELIVERY_FAILED
                    and index == len(WAKE_RETRY_DELAYS) - 1
                ):
                    break

            if final_result.status != DELIVERY_DELIVERED:
                final_result = WakeDeliveryResult(DELIVERY_FAILED, final_result.detail)
                try:
                    await workflow.execute_activity(
                        "notify_wake_failure",
                        args=[
                            state.thread_id,
                            [event.event_id for event in batch_events],
                        ],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=NO_ACTIVITY_RETRY,
                    )
                except ActivityError:
                    pass
            for event in batch_events:
                state.delivery_by_event[event.event_id] = final_result.status
                if final_result.status == DELIVERY_FAILED:
                    state.error_by_event[event.event_id] = final_result.detail[:2000]
            state.batches_completed += 1
            self._prune()
            if state.batches_completed >= 1000:
                state.batches_completed = 0
                workflow.continue_as_new(state)

    def _prune(self) -> None:
        assert self._state is not None
        if len(self._state.events) <= 5000:
            return
        removable = [
            event_id_value
            for event_id_value, delivery in self._state.delivery_by_event.items()
            if delivery == DELIVERY_DELIVERED
        ]
        for event_id_value in removable[: len(self._state.events) - 5000]:
            self._state.events.pop(event_id_value, None)
            self._state.delivery_by_event.pop(event_id_value, None)
            self._state.error_by_event.pop(event_id_value, None)

    @workflow.signal(name="enqueue")
    def enqueue(self, event: MonitorEvent) -> None:
        if self._state is None:
            raise RuntimeError("dispatcher state is not initialized")
        current = self._state.delivery_by_event.get(event.event_id)
        if current in {DELIVERY_QUEUED, DELIVERY_DELIVERED, DELIVERY_UNKNOWN}:
            return
        self._state.events[event.event_id] = event
        self._state.delivery_by_event[event.event_id] = DELIVERY_QUEUED
        self._state.pending.append(event)

    @workflow.signal(name="retry")
    def retry(self, request: RetryWakeRequest) -> None:
        if self._state is None:
            raise RuntimeError("dispatcher state is not initialized")
        event = self._state.events.get(request.event_id)
        if event is None:
            return
        current = self._state.delivery_by_event.get(request.event_id)
        if current not in {DELIVERY_FAILED, DELIVERY_UNKNOWN}:
            # Signals cannot reject a caller: raising here poisons workflow replay.
            # The control plane validates, and racing retries are harmless no-ops.
            return
        self._state.delivery_by_event[request.event_id] = DELIVERY_QUEUED
        self._state.pending.append(event)

    @workflow.query(name="status")
    def status(self) -> DispatcherState:
        if self._state is None:
            raise RuntimeError("dispatcher state is not initialized")
        return self._state
