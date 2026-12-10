from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import RequestParams

from rooster.mcp_server import _current_thread_id

FIRST = "01a05803-6a06-7d43-9f0e-53c996bf11f1"
SECOND = "01a05803-6a06-7d43-9f0e-53c996bf11f2"
KEY = "x-codex-turn-metadata"


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    # Tests may themselves run inside Claude Code or Antigravity, which export session env vars.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("CODEX_MONITOR_DATA_DIR", str(tmp_path / "data"))
    app = FastMCP("context-test")

    @app.tool
    async def identity(target_thread_id: str | None = None) -> dict:
        await asyncio.sleep(0)
        return {"thread_id": _current_thread_id(target_thread_id)}

    return app


@pytest.mark.parametrize("serialize", [lambda value: value, json.dumps])
async def test_metadata_supplies_request_scoped_identity(server, serialize):
    async with Client(server) as client:
        results = await asyncio.gather(
            *[
                client.call_tool(
                    "identity", meta={KEY: serialize({"threadId": thread})}
                )
                for thread in (FIRST, SECOND)
            ]
        )
    assert [result.data["thread_id"] for result in results] == [FIRST, SECOND]


async def test_explicit_target_is_not_authority(server):
    async with Client(server) as client:
        with pytest.raises(ToolError, match="SETUP_REQUIRED"):
            await client.call_tool("identity", {"target_thread_id": FIRST})


async def test_cross_task_target_rejected(server):
    async with Client(server) as client:
        with pytest.raises(ToolError, match="cross-task"):
            await client.call_tool(
                "identity",
                {"target_thread_id": SECOND},
                meta={KEY: {"threadId": FIRST}},
            )


@pytest.mark.parametrize(
    "metadata", [{}, "invalid", [], {"threadId": "bad"}, {"threadId": 1}]
)
async def test_malformed_metadata_does_not_fall_back_to_env(
    server, monkeypatch, metadata
):
    monkeypatch.setenv("CODEX_THREAD_ID", FIRST)
    async with Client(server) as client:
        with pytest.raises(ToolError, match="context"):
            await client.call_tool("identity", meta={KEY: metadata})


async def test_conflicting_env_fails_closed(server, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", SECOND)
    async with Client(server) as client:
        with pytest.raises(ToolError, match="context"):
            await client.call_tool("identity", meta={KEY: {"threadId": FIRST}})


async def test_legacy_env_remains_supported(server, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", FIRST)
    async with Client(server) as client:
        result = await client.call_tool("identity")
    assert result.data == {"thread_id": FIRST}


async def test_context_error_reports_shape_without_values(server):
    async with Client(server) as client:
        with pytest.raises(ToolError) as error:
            await client.call_tool(
                "identity",
                meta={KEY: {"thread_id": "invalid secret", "private": "never-expose"}},
            )
    message = str(error.value)
    assert "thread_id=str" in message
    assert FIRST not in message
    assert "never-expose" not in message
    assert "private" not in message


def test_explicit_null_metadata_fails_closed(monkeypatch):
    # The SDK omits null extra values on the wire, so exercise receipt directly.
    monkeypatch.setenv("CODEX_THREAD_ID", FIRST)
    monkeypatch.setattr(
        "rooster.mcp_server.get_context",
        lambda: SimpleNamespace(
            request_context=SimpleNamespace(meta=RequestParams.Meta(**{KEY: None}))
        ),
    )
    with pytest.raises(ToolError, match="context"):
        _current_thread_id()


@pytest.mark.parametrize("serialize", [lambda value: value, json.dumps])
async def test_native_snake_case_identity_is_request_scoped(server, serialize):
    async with Client(server) as client:
        results = await asyncio.gather(
            *[
                client.call_tool(
                    "identity",
                    meta={
                        KEY: serialize(
                            {"thread_id": thread, "session_id": "distinct-host-session"}
                        )
                    },
                )
                for thread in (FIRST, SECOND)
            ]
        )
    assert [result.data["thread_id"] for result in results] == [FIRST, SECOND]


@pytest.mark.parametrize(
    "metadata",
    [
        {"thread_id": FIRST, "threadId": SECOND},
        {"thread_id": 1, "threadId": FIRST},
        {"thread_id": FIRST, "threadId": None},
        {"session_id": FIRST},
    ],
)
async def test_ambiguous_aliases_and_session_only_are_rejected(server, metadata):
    async with Client(server) as client:
        with pytest.raises(ToolError, match="context"):
            await client.call_tool("identity", meta={KEY: metadata})


async def test_native_identity_conflicting_env_fails_closed(server, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", SECOND)
    async with Client(server) as client:
        with pytest.raises(ToolError, match="context"):
            await client.call_tool("identity", meta={KEY: {"thread_id": FIRST}})


def test_runtime_snapshot_distinguishes_loaded_release_from_current(tmp_path):
    from rooster.mcp_server import _runtime_snapshot

    old = tmp_path / "releases" / "old" / "source" / "rooster"
    old.mkdir(parents=True)
    (old.parent.parent / "release.json").write_text("{}")
    current = tmp_path / "current"
    new = tmp_path / "releases" / "new"
    new.mkdir()
    current.symlink_to(new)
    result = _runtime_snapshot(
        SimpleNamespace(data_dir=tmp_path), module_file=old / "mcp_server.py"
    )
    assert result["loaded_release_id"] == "old"
    assert result["active_release_id"] == "new"
    assert result["reconnect_required"] is True


def test_transport_readiness_does_not_assume_no_owner(monkeypatch):
    from rooster import mcp_server
    from rooster.desktop_ipc import DesktopIpcProbe
    from rooster.settings import Settings

    monkeypatch.delenv("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", raising=False)
    monkeypatch.setattr(mcp_server, "_caller_thread_id", lambda: FIRST)
    monkeypatch.setattr(
        mcp_server,
        "run_capped_process",
        lambda *a, **kw: SimpleNamespace(stdout=b"codex-cli fixture"),
    )
    monkeypatch.setattr(
        mcp_server,
        "probe_desktop_ipc",
        lambda *_: DesktopIpcProbe("/tmp/socket", False, None, False, "unavailable"),
    )
    assert mcp_server._wake_transport_snapshot(Settings.from_env())["ready"] is False


CLAUDE_SESSION = "ab766f52-83c4-4881-9212-c6c5785493f5"


async def test_claude_code_session_env_supplies_identity(server, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", CLAUDE_SESSION)
    async with Client(server) as client:
        result = await client.call_tool("identity")
    assert result.data["thread_id"] == f"claude-{CLAUDE_SESSION}"


async def test_codex_identity_wins_over_claude_parent(server, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", CLAUDE_SESSION)
    async with Client(server) as client:
        result = await client.call_tool("identity", meta={KEY: {"thread_id": FIRST}})
    assert result.data["thread_id"] == FIRST


async def test_malformed_claude_session_fails_closed(server, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "not-a-uuid")
    async with Client(server) as client:
        with pytest.raises(ToolError, match="invalid Claude Code session"):
            await client.call_tool("identity")
