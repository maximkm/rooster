"""Deterministic boundary regressions; integration coverage lives in test_workflows."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from rooster import workflows
from rooster.models import (
    DispatcherState,
    MonitorEvent,
    MonitorSpec,
    MonitorState,
    Observation,
    RetryWakeRequest,
)


def state():
    now = datetime.now(timezone.utc)
    return MonitorState(
        spec=MonitorSpec(
            1,
            "monitor:v1:boundary",
            "thread-boundary",
            "/tmp",
            "json",
            "fixture",
            "subject",
            {},
            300,
            (now + timedelta(seconds=1)).isoformat(),
            1,
            now.isoformat(),
        )
    )


@pytest.fixture
def runtime(monkeypatch):
    clock = [datetime.now(timezone.utc)]
    events = []

    async def signal(_, event):
        events.append(event)

    monkeypatch.setattr(workflows.workflow, "now", lambda: clock[0])
    monkeypatch.setattr(workflows.workflow, "patched", lambda _: True)
    monkeypatch.setattr(
        workflows.workflow,
        "get_external_workflow_handle",
        lambda _: SimpleNamespace(signal=signal),
    )
    return clock, events


async def test_cancel_during_terminal_observation_does_not_wake(runtime, monkeypatch):
    instance = workflows.MonitorWorkflow()

    async def observe(*args, **kwargs):
        instance.cancel()
        return Observation("SUCCEEDED", "finished after cancel")

    monkeypatch.setattr(workflows.workflow, "execute_activity", observe)
    result = await instance.run(state())
    assert result.observation == "CANCELLED"
    assert runtime[1] == []


async def test_observation_after_deadline_emits_timeout(runtime, monkeypatch):
    instance = workflows.MonitorWorkflow()
    initial = state()

    async def observe(*args, **kwargs):
        runtime[0][0] += timedelta(seconds=3)
        return Observation("SUCCEEDED", "late")

    monkeypatch.setattr(workflows.workflow, "execute_activity", observe)
    result = await instance.run(initial)
    assert result.observation == "TIMED_OUT"
    assert [event.kind for event in runtime[1]] == ["timeout"]


async def test_poll_timer_is_capped_at_deadline(runtime, monkeypatch):
    instance = workflows.MonitorWorkflow()
    instance._state = state()
    remaining = (
        workflows._parse_deadline(instance._state.spec.deadline_at) - runtime[0][0]
    )

    async def wait(predicate, *, timeout):
        assert timeout <= remaining
        raise TimeoutError

    monkeypatch.setattr(workflows.workflow, "wait_condition", wait)
    await instance._wait_next(300)


def test_cancel_cannot_be_lost_at_continue_as_new(runtime, monkeypatch):
    instance = workflows.MonitorWorkflow()
    instance._state = state()
    instance._state.run_observation_count = 1000
    instance.cancel()
    monkeypatch.setattr(
        workflows.workflow,
        "continue_as_new",
        lambda _: pytest.fail("cancel must finish before checkpoint"),
    )
    instance._continue_if_needed()


async def test_explicit_degraded_updates_public_state(runtime, monkeypatch):
    instance = workflows.MonitorWorkflow()

    async def observe(*args, **kwargs):
        return Observation("DEGRADED", "hash mismatch")

    async def wait(_):
        assert instance.status().observation == "DEGRADED"
        instance.cancel()

    monkeypatch.setattr(workflows.workflow, "execute_activity", observe)
    monkeypatch.setattr(instance, "_wait_next", wait)
    await instance.run(state())
    assert [e.kind for e in runtime[1]] == ["degraded"]


@pytest.mark.parametrize("delivery", [None, "DELIVERED", "QUEUED"])
def test_stale_retry_does_not_poison_dispatcher(runtime, delivery):
    instance = workflows.WakeDispatcherWorkflow(
        DispatcherState("thread-boundary", "/tmp")
    )
    instance._state = DispatcherState("thread-boundary", "/tmp")
    event = MonitorEvent(
        "event:v1:x",
        "monitor:v1:x",
        "thread-boundary",
        "terminal",
        "SUCCEEDED",
        "done",
        {},
        None,
        "now",
    )
    if delivery:
        instance._state.events[event.event_id] = event
        instance._state.delivery_by_event[event.event_id] = delivery
    instance.retry(RetryWakeRequest(event.event_id))
    assert instance._state.pending == []
    new = MonitorEvent(
        "event:v1:y",
        "monitor:v1:y",
        "thread-boundary",
        "terminal",
        "SUCCEEDED",
        "done",
        {},
        None,
        "now",
    )
    instance.enqueue(new)
    assert instance._state.pending == [new]


async def test_pause_before_run_prevents_first_observation(runtime, monkeypatch):
    instance = workflows.MonitorWorkflow()
    instance.pause()

    async def wait(predicate, *, timeout):
        instance.cancel()

    async def observe(*args, **kwargs):
        pytest.fail("early pause must prevent observation")

    monkeypatch.setattr(workflows.workflow, "wait_condition", wait)
    monkeypatch.setattr(workflows.workflow, "execute_activity", observe)
    result = await instance.run(state())
    assert result.observation == "CANCELLED"


async def test_observation_retry_budget_is_bounded_by_remaining_deadline(
    runtime, monkeypatch
):
    instance = workflows.MonitorWorkflow()
    initial = state()

    async def observe(*args, **kwargs):
        budget = kwargs.get("schedule_to_close_timeout")
        assert budget is not None and budget <= timedelta(seconds=2)
        instance.cancel()
        return Observation("PENDING", "cancelled test")

    monkeypatch.setattr(workflows.workflow, "execute_activity", observe)
    await instance.run(initial)
