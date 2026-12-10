"""Temporal control-plane operations used by MCP and CLI."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Any

from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.service import RPCError, RPCStatusCode

from . import DISPATCHER_WORKFLOW_NAME, MONITOR_WORKFLOW_NAME
from .ids import dispatcher_workflow_id
from .models import DispatcherState, MonitorSpec, MonitorState, RetryWakeRequest
from .settings import Settings
from .validation import MAX_ACTIVE_MONITORS, MAX_ACTIVE_MONITORS_PER_THREAD


async def connect_temporal(settings: Settings) -> Client:
    return await Client.connect(
        settings.temporal_target,
        namespace=settings.temporal_namespace,
        identity="rooster-control-plane",
    )


async def ensure_dispatcher(
    client: Client, spec: MonitorSpec, settings: Settings
) -> None:
    state = DispatcherState(thread_id=spec.thread_id, workspace_cwd=spec.workspace_cwd)
    await client.start_workflow(
        DISPATCHER_WORKFLOW_NAME,
        state,
        id=dispatcher_workflow_id(spec.thread_id),
        task_queue=settings.task_queue,
        # A dispatcher is logically a per-task singleton, but an operator may
        # terminate its current run from Temporal.  USE_EXISTING keeps the
        # running singleton while ALLOW_DUPLICATE lets the control plane
        # reconstruct it after any closed run.
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        static_summary="Rooster wake dispatcher",
        static_details=f"Serializes and deduplicates wake events for task {spec.thread_id}.",
    )


async def _workflow_exists(client: Client, workflow_id: str) -> bool:
    try:
        await client.get_workflow_handle(workflow_id).describe()
        return True
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return False
        raise


async def list_monitor_states(
    client: Client, *, max_items: int = 200, running_only: bool = False
) -> list[MonitorState]:
    states: list[MonitorState] = []
    query = f'WorkflowType = "{MONITOR_WORKFLOW_NAME}"'
    if running_only:
        query += ' AND ExecutionStatus = "Running"'
    async for info in client.list_workflows(query=query, limit=max_items):
        if info.id.startswith("monitor:v1:") is False:
            continue
        handle = client.get_workflow_handle(info.id, result_type=MonitorState)
        if info.status is None:
            continue
        try:
            if info.status.name in {"RUNNING", "PAUSED"}:
                state = await handle.query("status", result_type=MonitorState)
            else:
                state = await asyncio.wait_for(handle.result(), timeout=5)
        except Exception:
            continue
        states.append(state)
    return states


async def start_monitor(
    client: Client, spec: MonitorSpec, settings: Settings
) -> MonitorState:
    if await _workflow_exists(client, spec.monitor_id):
        return await get_monitor_state(client, spec.monitor_id)
    active = [
        state
        for state in await list_monitor_states(client, running_only=True)
        if state.lifecycle != "TERMINAL"
    ]
    if len(active) >= MAX_ACTIVE_MONITORS:
        raise ValueError(f"active monitor limit {MAX_ACTIVE_MONITORS} reached")
    active_for_thread = [
        state for state in active if state.spec.thread_id == spec.thread_id
    ]
    if len(active_for_thread) >= MAX_ACTIVE_MONITORS_PER_THREAD:
        raise ValueError(
            f"per-task active monitor limit {MAX_ACTIVE_MONITORS_PER_THREAD} reached"
        )
    await ensure_dispatcher(client, spec, settings)
    initial = MonitorState(spec=spec)
    handle = await client.start_workflow(
        MONITOR_WORKFLOW_NAME,
        initial,
        id=spec.monitor_id,
        task_queue=settings.task_queue,
        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        static_summary=f"Rooster: {spec.adapter_type}/{spec.adapter_name}",
        static_details=f"Subject {spec.subject_id}; target task {spec.thread_id}.",
    )
    for _ in range(20):
        try:
            return await handle.query("status", result_type=MonitorState)
        except Exception:
            await asyncio.sleep(0.1)
    raise RuntimeError("monitor workflow started but did not become queryable")


async def get_monitor_state(client: Client, monitor_id: str) -> MonitorState:
    handle = client.get_workflow_handle(monitor_id, result_type=MonitorState)
    description = await handle.describe()
    if description.status is None:
        raise RuntimeError("monitor execution status is unavailable")
    if description.status.name in {"RUNNING", "PAUSED"}:
        return await handle.query("status", result_type=MonitorState)
    return await asyncio.wait_for(handle.result(), timeout=5)


async def dispatcher_state(client: Client, thread_id: str) -> DispatcherState | None:
    handle = client.get_workflow_handle(dispatcher_workflow_id(thread_id))
    try:
        return await handle.query("status", result_type=DispatcherState)
    except Exception:
        return None


async def monitor_view(client: Client, state: MonitorState) -> dict[str, Any]:
    value = asdict(state)
    dispatcher = await dispatcher_state(client, state.spec.thread_id)
    delivery_by_event: dict[str, str] = {}
    error_by_event: dict[str, str] = {}
    if dispatcher is not None:
        for event in state.recent_events:
            if event.event_id in dispatcher.delivery_by_event:
                delivery_by_event[event.event_id] = dispatcher.delivery_by_event[
                    event.event_id
                ]
            if event.event_id in dispatcher.error_by_event:
                error_by_event[event.event_id] = dispatcher.error_by_event[
                    event.event_id
                ]
    value["delivery_by_event"] = delivery_by_event
    value["delivery_errors"] = error_by_event
    if state.recent_events:
        value["delivery"] = delivery_by_event.get(
            state.recent_events[-1].event_id, state.delivery
        )
    return value


async def signal_monitor(
    client: Client, monitor_id: str, signal_name: str
) -> MonitorState:
    if signal_name not in {"pause", "resume", "cancel"}:
        raise ValueError("unsupported monitor signal")
    handle = client.get_workflow_handle(monitor_id, result_type=MonitorState)
    await handle.signal(signal_name)
    for _ in range(20):
        try:
            return await handle.query("status", result_type=MonitorState)
        except Exception:
            await asyncio.sleep(0.1)
    return await get_monitor_state(client, monitor_id)


async def retry_wake_event(
    client: Client, thread_id: str, event_id: str
) -> DispatcherState:
    handle = client.get_workflow_handle(dispatcher_workflow_id(thread_id))
    state = await handle.query("status", result_type=DispatcherState)
    if event_id not in state.events:
        raise ValueError("event is not retained by this dispatcher")
    if state.delivery_by_event.get(event_id) not in {"FAILED", "UNKNOWN"}:
        raise ValueError("only failed or unknown deliveries can be retried")
    await handle.signal("retry", RetryWakeRequest(event_id=event_id))
    return await handle.query("status", result_type=DispatcherState)
