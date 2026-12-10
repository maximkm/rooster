from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from rooster.models import DispatcherState, MonitorEvent
from rooster.service import retry_wake_event


@pytest.mark.parametrize("delivery", [None, "DELIVERED", "QUEUED"])
async def test_retry_rejects_invalid_event_before_signalling(delivery):
    state = DispatcherState("thread-boundary", "/tmp")
    if delivery:
        state.delivery_by_event["event"] = delivery
        state.events["event"] = MonitorEvent(
            "event",
            "monitor",
            "thread-boundary",
            "terminal",
            "SUCCEEDED",
            "done",
            {},
            None,
            "now",
        )
    handle = SimpleNamespace(query=AsyncMock(return_value=state), signal=AsyncMock())
    client = SimpleNamespace(get_workflow_handle=lambda _: handle)
    with pytest.raises(ValueError, match="retained|failed or unknown"):
        await retry_wake_event(client, state.thread_id, "event")
    handle.signal.assert_not_awaited()
