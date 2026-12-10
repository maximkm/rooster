from __future__ import annotations

import os
import shutil
from collections import deque
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from rooster import DISPATCHER_WORKFLOW_NAME, MONITOR_WORKFLOW_NAME
from rooster.models import (
    DELIVERY_DELIVERED,
    LIFECYCLE_TERMINAL,
    OBSERVATION_PENDING,
    OBSERVATION_SUCCEEDED,
    DispatcherState,
    MonitorEvent,
    MonitorSpec,
    MonitorState,
    Observation,
    ObserveRequest,
    WakeBatch,
    WakeDeliveryResult,
)
from rooster.service import ensure_dispatcher
from rooster.workflows import MonitorWorkflow, WakeDispatcherWorkflow

THREAD_ID = "019ff609-1838-7f90-a382-e6158c313054"
OBSERVATIONS: deque[Observation] = deque()
WAKE_BATCHES: list[WakeBatch] = []


@activity.defn(name="observe_monitor")
async def fake_observe(_: ObserveRequest) -> Observation:
    if not OBSERVATIONS:
        return Observation(status=OBSERVATION_PENDING, summary="still pending")
    return OBSERVATIONS.popleft()


@activity.defn(name="deliver_wake")
async def fake_wake(batch: WakeBatch) -> WakeDeliveryResult:
    WAKE_BATCHES.append(batch)
    return WakeDeliveryResult(DELIVERY_DELIVERED, "fixture delivered")


@activity.defn(name="notify_wake_failure")
async def fake_notify(_: str, __: list[str]) -> None:
    return None


def spec(monitor_id: str) -> MonitorSpec:
    return MonitorSpec(
        schema_version=1,
        monitor_id=monitor_id,
        thread_id=THREAD_ID,
        workspace_cwd="/tmp",
        adapter_type="json",
        adapter_name="fixture",
        subject_id="subject",
        config={},
        poll_interval_sec=5,
        deadline_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        generation=1,
        created_at=datetime.now(timezone.utc).isoformat(),
    )


@pytest.fixture(autouse=True)
def clear_fixtures() -> None:
    OBSERVATIONS.clear()
    WAKE_BATCHES.clear()


async def start_dispatcher(client: Client) -> None:
    await client.start_workflow(
        DISPATCHER_WORKFLOW_NAME,
        DispatcherState(thread_id=THREAD_ID, workspace_cwd="/tmp"),
        id=f"wake:v1:{THREAD_ID}",
        task_queue="test-queue",
        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


@pytest.mark.asyncio
async def test_ensure_dispatcher_restarts_after_operator_termination() -> None:
    async with (
        await workflow_environment() as env,
        Worker(
            env.client,
            task_queue="test-queue",
            workflows=[WakeDispatcherWorkflow],
            activities=[fake_wake, fake_notify],
        ),
    ):
        monitor_spec = spec("monitor:v1:dispatcher-restart")
        settings = SimpleNamespace(task_queue="test-queue")

        await ensure_dispatcher(env.client, monitor_spec, settings)
        handle = env.client.get_workflow_handle(f"wake:v1:{THREAD_ID}")
        first = await handle.describe()
        await handle.terminate("operator test termination")

        await ensure_dispatcher(env.client, monitor_spec, settings)
        restarted = await handle.describe()
        state = await handle.query("status", result_type=DispatcherState)

        assert restarted.status.name == "RUNNING"
        assert restarted.run_id != first.run_id
        assert state.thread_id == THREAD_ID


def event(index: int) -> MonitorEvent:
    return MonitorEvent(
        event_id=f"event:v1:load:{index}:terminal",
        monitor_id=f"monitor:v1:load:{index}",
        thread_id=THREAD_ID,
        kind="terminal",
        observation=OBSERVATION_SUCCEEDED,
        summary=f"event {index}",
        evidence={},
        source_url=None,
        observed_at="2026-08-15T00:00:00+00:00",
    )


@pytest.mark.asyncio
async def test_pending_checks_do_not_wake_until_terminal() -> None:
    OBSERVATIONS.extend(
        [
            Observation(status=OBSERVATION_PENDING, summary="pending 1"),
            Observation(status=OBSERVATION_PENDING, summary="pending 2"),
            Observation(status=OBSERVATION_SUCCEEDED, summary="done"),
        ]
    )
    async with await workflow_environment() as env:
        async with Worker(
            env.client,
            task_queue="test-queue",
            workflows=[MonitorWorkflow, WakeDispatcherWorkflow],
            activities=[fake_observe, fake_wake, fake_notify],
        ):
            await start_dispatcher(env.client)
            result = await env.client.execute_workflow(
                MONITOR_WORKFLOW_NAME,
                MonitorState(spec=spec("monitor:v1:pending-terminal")),
                id="monitor:v1:pending-terminal",
                task_queue="test-queue",
                result_type=MonitorState,
            )
            assert result.lifecycle == LIFECYCLE_TERMINAL
            assert result.observation == OBSERVATION_SUCCEEDED
            assert result.observation_count == 3
            await env.sleep(timedelta(seconds=4))
            assert len(WAKE_BATCHES) == 1
            assert len(WAKE_BATCHES[0].events) == 1


@pytest.mark.asyncio
async def test_continue_as_new_preserves_monitor_state() -> None:
    OBSERVATIONS.extend(
        [
            Observation(status=OBSERVATION_PENDING, summary="checkpoint"),
            Observation(status=OBSERVATION_SUCCEEDED, summary="done"),
        ]
    )
    initial = MonitorState(
        spec=spec("monitor:v1:continue"),
        run_observation_count=999,
        observation_count=10,
    )
    async with await workflow_environment() as env:
        async with Worker(
            env.client,
            task_queue="test-queue",
            workflows=[MonitorWorkflow, WakeDispatcherWorkflow],
            activities=[fake_observe, fake_wake, fake_notify],
        ):
            await start_dispatcher(env.client)
            result = await env.client.execute_workflow(
                MONITOR_WORKFLOW_NAME,
                initial,
                id="monitor:v1:continue",
                task_queue="test-queue",
                result_type=MonitorState,
            )
            assert result.observation_count == 12
            assert result.observation == OBSERVATION_SUCCEEDED


@pytest.mark.asyncio
async def test_operator_cancel_does_not_emit_wake() -> None:
    async with await workflow_environment() as env:
        async with Worker(
            env.client,
            task_queue="test-queue",
            workflows=[MonitorWorkflow, WakeDispatcherWorkflow],
            activities=[fake_observe, fake_wake, fake_notify],
        ):
            await start_dispatcher(env.client)
            handle = await env.client.start_workflow(
                MONITOR_WORKFLOW_NAME,
                MonitorState(spec=spec("monitor:v1:cancel")),
                id="monitor:v1:cancel",
                task_queue="test-queue",
                result_type=MonitorState,
            )
            await handle.signal("pause")
            await handle.signal("cancel")
            result = await handle.result()
            assert result.lifecycle == LIFECYCLE_TERMINAL
            await env.sleep(timedelta(seconds=4))
            assert not WAKE_BATCHES


@pytest.mark.asyncio
async def test_dispatcher_batches_100_terminal_events_without_loss() -> None:
    async with await workflow_environment() as env:
        async with Worker(
            env.client,
            task_queue="test-queue",
            workflows=[WakeDispatcherWorkflow],
            activities=[fake_wake, fake_notify],
        ):
            await start_dispatcher(env.client)
            handle = env.client.get_workflow_handle(f"wake:v1:{THREAD_ID}")
            for index in range(100):
                await handle.signal("enqueue", event(index))
            await env.sleep(timedelta(seconds=20))
            state = await handle.query("status", result_type=DispatcherState)

            delivered = [item for batch in WAKE_BATCHES for item in batch.events]
            assert state.batches_completed == 5
            assert len(WAKE_BATCHES) == 5
            assert all(len(batch.events) <= 20 for batch in WAKE_BATCHES)
            assert len(delivered) == 100
            assert len({item.event_id for item in delivered}) == 100


@pytest.mark.asyncio
async def test_dispatcher_deduplicates_repeated_signal() -> None:
    async with await workflow_environment() as env:
        async with Worker(
            env.client,
            task_queue="test-queue",
            workflows=[WakeDispatcherWorkflow],
            activities=[fake_wake, fake_notify],
        ):
            await start_dispatcher(env.client)
            handle = env.client.get_workflow_handle(f"wake:v1:{THREAD_ID}")
            duplicate = event(1)
            await handle.signal("enqueue", duplicate)
            await handle.signal("enqueue", duplicate)
            await env.sleep(timedelta(seconds=4))

            assert len(WAKE_BATCHES) == 1
            assert [item.event_id for item in WAKE_BATCHES[0].events] == [
                duplicate.event_id
            ]


async def workflow_environment():
    # Explicit fallback exercises a real isolated server without download or
    # touching the installed backend; timers use wall time in this mode.
    if (
        os.environ.get("ROOSTER_TEST_SERVER")
        or os.environ.get("CODEX_MONITOR_TEST_SERVER")
    ) == "local":
        return await WorkflowEnvironment.start_local(
            dev_server_existing_path=shutil.which("temporal")
        )
    return await WorkflowEnvironment.start_time_skipping()


@pytest.mark.parametrize("terminal", ["SUCCEEDED", "FAILED"])
async def test_degraded_recovery_then_terminal_delivery(terminal):
    OBSERVATIONS.extend(
        [
            Observation(status="DEGRADED", summary="temporary security failure"),
            Observation(status="PENDING", summary="recovered"),
            Observation(status=terminal, summary="finished"),
        ]
    )
    async with (
        await workflow_environment() as env,
        Worker(
            env.client,
            task_queue="test-queue",
            workflows=[MonitorWorkflow, WakeDispatcherWorkflow],
            activities=[fake_observe, fake_wake, fake_notify],
        ),
    ):
        await start_dispatcher(env.client)
        initial = spec("monitor:v1:recovery")
        initial.poll_interval_sec = 1
        result = await env.client.execute_workflow(
            MONITOR_WORKFLOW_NAME,
            MonitorState(spec=initial),
            id=initial.monitor_id,
            task_queue="test-queue",
            result_type=MonitorState,
        )
        await env.sleep(timedelta(seconds=4))
        assert result.observation == terminal
        assert result.degradation_episode == 1
        events = [e for batch in WAKE_BATCHES for e in batch.events]
        assert [e.kind for e in events] == ["degraded", "terminal"]
        assert len({e.event_id for e in events}) == 2


async def test_invalid_retry_does_not_block_subsequent_delivery():
    from rooster.models import RetryWakeRequest

    async with (
        await workflow_environment() as env,
        Worker(
            env.client,
            task_queue="test-queue",
            workflows=[WakeDispatcherWorkflow],
            activities=[fake_wake, fake_notify],
        ),
    ):
        await start_dispatcher(env.client)
        handle = env.client.get_workflow_handle(f"wake:v1:{THREAD_ID}")
        await handle.signal("retry", RetryWakeRequest("missing"))
        await handle.signal("enqueue", event(1))
        await handle.signal("retry", RetryWakeRequest(event(1).event_id))
        await env.sleep(timedelta(seconds=4))
        assert [e.event_id for b in WAKE_BATCHES for e in b.events] == [
            event(1).event_id
        ]


async def test_deadline_preempts_long_poll_interval():
    async with (
        await workflow_environment() as env,
        Worker(
            env.client,
            task_queue="test-queue",
            workflows=[MonitorWorkflow, WakeDispatcherWorkflow],
            activities=[fake_observe, fake_wake, fake_notify],
        ),
    ):
        await start_dispatcher(env.client)
        initial = spec("monitor:v1:deadline")
        initial.poll_interval_sec = 300
        initial.deadline_at = (
            (await env.get_current_time()) + timedelta(seconds=2)
        ).isoformat()
        handle = await env.client.start_workflow(
            MONITOR_WORKFLOW_NAME,
            MonitorState(spec=initial),
            id=initial.monitor_id,
            task_queue="test-queue",
            result_type=MonitorState,
        )
        await env.sleep(timedelta(seconds=3))
        result = await handle.query("status", result_type=MonitorState)
        assert result.observation == "TIMED_OUT"
        assert result.lifecycle == "TERMINAL"


@activity.defn(name="observe_monitor")
async def slow_observe(_: ObserveRequest) -> Observation:
    import asyncio

    await asyncio.sleep(60)
    return Observation("SUCCEEDED", "too late")


async def test_deadline_bounds_inflight_observation():
    async with (
        await workflow_environment() as env,
        Worker(
            env.client,
            task_queue="test-queue",
            workflows=[MonitorWorkflow, WakeDispatcherWorkflow],
            activities=[slow_observe, fake_wake, fake_notify],
        ),
    ):
        await start_dispatcher(env.client)
        initial = spec("monitor:v1:inflight-deadline")
        initial.deadline_at = (
            (await env.get_current_time()) + timedelta(seconds=2)
        ).isoformat()
        handle = await env.client.start_workflow(
            MONITOR_WORKFLOW_NAME,
            MonitorState(spec=initial),
            id=initial.monitor_id,
            task_queue="test-queue",
            result_type=MonitorState,
        )
        await env.sleep(timedelta(seconds=3))
        result = await handle.query("status", result_type=MonitorState)
        assert result.observation == "TIMED_OUT"
