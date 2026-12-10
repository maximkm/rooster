from __future__ import annotations

import json
import socket
import struct
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from rooster.desktop_ipc import (
    DesktopIpcUnavailable,
    DesktopIpcUnknown,
    desktop_queue_contains_message,
    enqueue_desktop_wake,
)
from rooster.settings import Settings

ResponseFactory = Callable[[dict[str, Any]], dict[str, Any] | None]


@pytest.fixture
def socket_dir() -> Any:
    with tempfile.TemporaryDirectory(prefix="codex-monitor-ipc-", dir="/tmp") as name:
        yield Path(name)


def _receive_frame(connection: socket.socket) -> dict[str, Any]:
    header = connection.recv(4)
    assert len(header) == 4
    size = struct.unpack("<I", header)[0]
    payload = bytearray()
    while len(payload) < size:
        chunk = connection.recv(size - len(payload))
        assert chunk
        payload.extend(chunk)
    message = json.loads(payload)
    assert isinstance(message, dict)
    return message


def _send_frame(connection: socket.socket, message: dict[str, Any]) -> None:
    payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
    connection.sendall(struct.pack("<I", len(payload)) + payload)


def _success(
    request: dict[str, Any],
    *,
    result: dict[str, Any],
    handled_by: str | None = None,
) -> dict[str, Any]:
    response: dict[str, Any] = {
        "type": "response",
        "requestId": request["requestId"],
        "resultType": "success",
        "result": result,
    }
    if handled_by is not None:
        response["handledByClientId"] = handled_by
    return response


def _start_server(
    directory: Path, handlers: list[ResponseFactory]
) -> tuple[Path, list[dict[str, Any]], list[BaseException], threading.Thread]:
    directory.chmod(0o700)
    socket_path = directory / "ipc.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    socket_path.chmod(0o600)
    listener.listen(1)
    messages: list[dict[str, Any]] = []
    errors: list[BaseException] = []

    def serve() -> None:
        try:
            connection, _ = listener.accept()
            with connection:
                for handler in handlers:
                    request = _receive_frame(connection)
                    messages.append(request)
                    response = handler(request)
                    if response is None:
                        return
                    _send_frame(connection, response)
        except (AssertionError, KeyError, OSError, ValueError) as exc:
            errors.append(exc)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return socket_path, messages, errors, thread


def _initialize(request: dict[str, Any]) -> dict[str, Any]:
    assert request["method"] == "initialize"
    return _success(request, result={"clientId": "monitor-client"})


def _owner(request: dict[str, Any]) -> dict[str, Any]:
    assert request["method"] == "thread-owner-discovery"
    assert request["version"] == 1
    return _success(request, result={}, handled_by="desktop-owner")


def _write_global_state(
    file_path: Path, queues: dict[str, list[dict[str, Any]]] | None = None
) -> None:
    file_path.write_text(
        json.dumps({"queued-follow-ups": queues or {}}), encoding="utf-8"
    )


def test_enqueue_desktop_wake_uses_native_queue_and_preserves_existing_messages(
    socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = {
        "id": "existing-message",
        "text": "user queued this first",
        "context": {},
        "cwd": "/tmp",
        "createdAt": 1,
        "mentionedBrowserFamilies": [],
    }
    global_state = socket_dir / "global-state.json"
    _write_global_state(global_state, {"thread-fixture": [existing]})

    def set_queue(request: dict[str, Any]) -> dict[str, Any]:
        assert request["method"] == "thread-follower-set-queued-follow-ups-state"
        assert request["version"] == 1
        assert request["targetClientId"] == "desktop-owner"
        assert request["params"]["conversationId"] == "thread-fixture"
        messages = request["params"]["state"]["thread-fixture"]
        assert messages[0] == existing
        assert messages[1]["id"] == "monitor-message"
        assert messages[1]["text"] == "wake prompt"
        assert messages[1]["cwd"] == "/tmp/workspace"
        assert messages[1]["context"]["prompt"] == "wake prompt"
        assert messages[1]["context"]["turnTrigger"] == "codex_monitor_queue"
        assert messages[1]["context"]["fileAttachments"] == []
        return _success(
            request,
            result={
                "method": "thread-follower-set-queued-follow-ups-state",
                "result": {"ok": True},
            },
        )

    socket_path, messages, errors, thread = _start_server(
        socket_dir, [_initialize, _owner, set_queue]
    )
    monkeypatch.setenv("CODEX_MONITOR_DESKTOP_IPC_SOCKET", str(socket_path))
    monkeypatch.setenv("CODEX_MONITOR_CODEX_GLOBAL_STATE", str(global_state))

    delivery = enqueue_desktop_wake(
        "thread-fixture",
        "wake prompt",
        "/tmp/workspace",
        "monitor-message",
        Settings.from_env(),
    )

    thread.join(timeout=2)
    assert not thread.is_alive()
    assert not errors
    assert [message["method"] for message in messages] == [
        "initialize",
        "thread-owner-discovery",
        "thread-follower-set-queued-follow-ups-state",
    ]
    assert delivery.message_id == "monitor-message"
    assert delivery.owner_client_id == "desktop-owner"
    assert delivery.already_queued is False


def test_existing_desktop_queue_message_is_idempotent(
    socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_state = socket_dir / "global-state.json"
    _write_global_state(
        global_state,
        {"thread-fixture": [{"id": "monitor-message"}]},
    )
    socket_path, messages, errors, thread = _start_server(
        socket_dir, [_initialize, _owner]
    )
    monkeypatch.setenv("CODEX_MONITOR_DESKTOP_IPC_SOCKET", str(socket_path))
    monkeypatch.setenv("CODEX_MONITOR_CODEX_GLOBAL_STATE", str(global_state))

    delivery = enqueue_desktop_wake(
        "thread-fixture",
        "wake prompt",
        "/tmp/workspace",
        "monitor-message",
        Settings.from_env(),
    )

    thread.join(timeout=2)
    assert not thread.is_alive()
    assert not errors
    assert [message["method"] for message in messages] == [
        "initialize",
        "thread-owner-discovery",
    ]
    assert delivery.already_queued is True
    assert desktop_queue_contains_message(
        "thread-fixture", "monitor-message", Settings.from_env()
    )[0]


def test_missing_owner_is_safe_for_app_server_fallback(
    socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_owner(request: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "response",
            "requestId": request["requestId"],
            "resultType": "error",
            "error": "no-client-found",
        }

    socket_path, _, errors, thread = _start_server(socket_dir, [_initialize, no_owner])
    monkeypatch.setenv("CODEX_MONITOR_DESKTOP_IPC_SOCKET", str(socket_path))

    with pytest.raises(DesktopIpcUnavailable, match="no-client-found"):
        enqueue_desktop_wake(
            "thread-fixture",
            "wake prompt",
            "/tmp/workspace",
            "monitor-message",
            Settings.from_env(),
        )

    thread.join(timeout=2)
    assert not errors


def test_disconnect_after_queue_request_is_unknown_not_retryable(
    socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_state = socket_dir / "global-state.json"
    _write_global_state(global_state)

    def disconnect(request: dict[str, Any]) -> None:
        assert request["method"] == "thread-follower-set-queued-follow-ups-state"

    socket_path, _, errors, thread = _start_server(
        socket_dir, [_initialize, _owner, disconnect]
    )
    monkeypatch.setenv("CODEX_MONITOR_DESKTOP_IPC_SOCKET", str(socket_path))
    monkeypatch.setenv("CODEX_MONITOR_CODEX_GLOBAL_STATE", str(global_state))

    with pytest.raises(DesktopIpcUnknown, match="response was unavailable"):
        enqueue_desktop_wake(
            "thread-fixture",
            "wake prompt",
            "/tmp/workspace",
            "monitor-message",
            Settings.from_env(),
        )

    thread.join(timeout=2)
    assert not errors


def test_active_owner_with_unreadable_queue_never_falls_back_to_direct_turn(
    socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_state = socket_dir / "missing-global-state.json"
    socket_path, messages, errors, thread = _start_server(
        socket_dir, [_initialize, _owner]
    )
    monkeypatch.setenv("CODEX_MONITOR_DESKTOP_IPC_SOCKET", str(socket_path))
    monkeypatch.setenv("CODEX_MONITOR_CODEX_GLOBAL_STATE", str(missing_state))

    with pytest.raises(DesktopIpcUnknown, match="active Desktop owner exists"):
        enqueue_desktop_wake(
            "thread-fixture",
            "wake prompt",
            "/tmp/workspace",
            "monitor-message",
            Settings.from_env(),
        )

    thread.join(timeout=2)
    assert not thread.is_alive()
    assert not errors
    assert [message["method"] for message in messages] == [
        "initialize",
        "thread-owner-discovery",
    ]


def test_symlinked_socket_endpoint_is_rejected(
    socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    socket_dir.chmod(0o700)
    real_socket_path = socket_dir / "real.sock"
    linked_socket_path = socket_dir / "linked.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(real_socket_path))
        real_socket_path.chmod(0o600)
        linked_socket_path.symlink_to(real_socket_path)
        monkeypatch.setenv("CODEX_MONITOR_DESKTOP_IPC_SOCKET", str(linked_socket_path))

        with pytest.raises(DesktopIpcUnavailable, match="same-user Unix socket"):
            enqueue_desktop_wake(
                "thread-fixture",
                "wake prompt",
                "/tmp/workspace",
                "monitor-message",
                Settings.from_env(),
            )
    finally:
        listener.close()


def test_discovery_disconnect_is_unknown(socket_dir, monkeypatch):
    socket_path, _, errors, thread = _start_server(
        socket_dir, [_initialize, lambda _: None]
    )
    monkeypatch.setenv("CODEX_MONITOR_DESKTOP_IPC_SOCKET", str(socket_path))
    with pytest.raises(DesktopIpcUnknown):
        enqueue_desktop_wake(
            "thread-fixture", "wake", "/tmp", "message", Settings.from_env()
        )
    thread.join(timeout=2)
    assert not errors


def _error(request: dict[str, Any], message: str) -> dict[str, Any]:
    return {
        "type": "response",
        "requestId": request["requestId"],
        "resultType": "error",
        "error": message,
    }


def _steer_setup(socket_dir, monkeypatch, handlers):
    global_state = socket_dir / "global-state.json"
    _write_global_state(global_state)
    socket_path, messages, errors, thread = _start_server(
        socket_dir, [_initialize, _owner, *handlers]
    )
    monkeypatch.setenv("ROOSTER_DESKTOP_IPC_SOCKET", str(socket_path))
    monkeypatch.setenv("ROOSTER_CODEX_GLOBAL_STATE", str(global_state))
    return messages, errors, thread


def _deliver(steer: bool = True):
    return enqueue_desktop_wake(
        "thread-fixture",
        "wake prompt",
        "/tmp/workspace",
        "monitor-message",
        Settings.from_env(),
        steer=steer,
    )


def test_steer_injects_into_active_turn_like_desktop(socket_dir, monkeypatch):
    def steer(request):
        assert request["method"] == "thread-follower-steer-turn"
        assert request["version"] == 1
        assert request["targetClientId"] == "desktop-owner"
        params = request["params"]
        assert params["conversationId"] == "thread-fixture"
        assert params["input"] == [
            {"type": "text", "text": "wake prompt", "text_elements": []}
        ]
        assert params["clientUserMessageId"] == "monitor-message"
        # Desktop restores this queued-message shape if the turn ends first.
        assert params["restoreMessage"]["id"] == "monitor-message"
        assert params["restoreMessage"]["cwd"] == "/tmp/workspace"
        return _success(request, result={"method": request["method"], "result": {}})

    messages, errors, thread = _steer_setup(socket_dir, monkeypatch, [steer])
    delivery = _deliver()
    thread.join(timeout=2)
    assert not errors
    assert delivery.steered is True
    assert [m["method"] for m in messages][-1] == "thread-follower-steer-turn"


def test_idle_task_rejects_steer_and_falls_back_to_queue(socket_dir, monkeypatch):
    def steer(request):
        return _error(
            request,
            "Cannot steer conversation thread-fixture because its active turn already ended",
        )

    def set_queue(request):
        assert request["method"] == "thread-follower-set-queued-follow-ups-state"
        return _success(
            request, result={"method": request["method"], "result": {"ok": True}}
        )

    messages, errors, thread = _steer_setup(socket_dir, monkeypatch, [steer, set_queue])
    delivery = _deliver()
    thread.join(timeout=2)
    assert not errors
    assert delivery.steered is False and delivery.already_queued is False
    assert [m["method"] for m in messages][-2:] == [
        "thread-follower-steer-turn",
        "thread-follower-set-queued-follow-ups-state",
    ]


def test_unrecognised_steer_error_is_unknown_not_queued(socket_dir, monkeypatch):
    def steer(request):
        return _error(request, "thread-follower-steer-turn-timeout")

    messages, errors, thread = _steer_setup(socket_dir, monkeypatch, [steer])
    with pytest.raises(DesktopIpcUnknown, match="steer outcome is unknown"):
        _deliver()
    thread.join(timeout=2)
    assert [m["method"] for m in messages][-1] == "thread-follower-steer-turn"


def test_queue_mode_never_steers(socket_dir, monkeypatch):
    def set_queue(request):
        assert request["method"] == "thread-follower-set-queued-follow-ups-state"
        return _success(
            request, result={"method": request["method"], "result": {"ok": True}}
        )

    messages, errors, thread = _steer_setup(socket_dir, monkeypatch, [set_queue])
    delivery = _deliver(steer=False)
    thread.join(timeout=2)
    assert not errors and delivery.steered is False
