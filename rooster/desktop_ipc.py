"""Capability-gated delivery to Codex Desktop's thread owner (steer or queue).

Codex Desktop exposes a same-user IPC router used by its own windows to mutate
the persisted ``queued-follow-ups`` state owned by the thread writer.  The
Desktop UI then keeps the message queued while a turn is active or starts it
immediately when the task is idle.  This is a private, versioned contract, so
the transport is isolated here and fails closed on any protocol drift.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import struct
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .settings import Settings

MAX_FRAME_BYTES = 1024 * 1024
MAX_GLOBAL_STATE_BYTES = 16 * 1024 * 1024
MAX_QUEUED_MESSAGES_PER_THREAD = 100
SOCKET_TIMEOUT_SEC = 8.0
INITIAL_CLIENT_ID = "initializing-client"
OWNER_DISCOVERY_METHOD = "thread-owner-discovery"
OWNER_DISCOVERY_VERSION = 1
SET_QUEUE_METHOD = "thread-follower-set-queued-follow-ups-state"
SET_QUEUE_VERSION = 1
QUEUED_FOLLOW_UPS_KEY = "queued-follow-ups"
STEER_METHOD = "thread-follower-steer-turn"
STEER_VERSION = 1
# Owner rejections raised before a steer is accepted (Desktop 26.1023): no
# active turn, the owner is not streaming it, or the turn kind refuses input.
NOT_STEERABLE_ERRORS = (
    "because its active turn already ended",
    "is not being streamed",
    "activeTurnNotSteerable",
)


class DesktopIpcError(RuntimeError):
    """Base class for bounded Desktop transport failures."""


class DesktopIpcUnavailable(DesktopIpcError):
    """Transport failed; absence of a Desktop writer has not been established."""


class DesktopIpcNoOwner(DesktopIpcUnavailable):
    """The versioned router explicitly reported no-client-found for discovery."""


class DesktopIpcUnknown(DesktopIpcError):
    """A start request may have been accepted; retry only after marker lookup."""


class DesktopSteerRejected(DesktopIpcError):
    """The owner refused the steer before accepting it; queueing is safe."""


@dataclass(frozen=True)
class DesktopQueueDelivery:
    message_id: str
    owner_client_id: str
    already_queued: bool
    steered: bool = False


@dataclass(frozen=True)
class DesktopIpcProbe:
    socket_path: str
    socket_ready: bool
    owner_present: bool | None
    queue_state_ready: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _validate_socket_path(socket_path: Path) -> None:
    if not socket_path.is_absolute():
        raise DesktopIpcUnavailable("Desktop IPC socket path must be absolute")
    try:
        parent = socket_path.parent.stat(follow_symlinks=False)
        endpoint = socket_path.stat(follow_symlinks=False)
    except OSError as exc:
        raise DesktopIpcUnavailable(
            f"Desktop IPC socket is unavailable: {exc}"
        ) from exc
    current_uid = os.getuid()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != current_uid:
        raise DesktopIpcUnavailable(
            "Desktop IPC directory is not owned by the current user"
        )
    if parent.st_mode & 0o077:
        raise DesktopIpcUnavailable("Desktop IPC directory permissions are too broad")
    if not stat.S_ISSOCK(endpoint.st_mode) or endpoint.st_uid != current_uid:
        raise DesktopIpcUnavailable(
            "Desktop IPC endpoint is not a same-user Unix socket"
        )
    if endpoint.st_mode & 0o077:
        raise DesktopIpcUnavailable("Desktop IPC socket permissions are too broad")


def _frame(message: dict[str, Any]) -> bytes:
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if not payload or len(payload) > MAX_FRAME_BYTES:
        raise DesktopIpcUnavailable(
            "Desktop IPC request exceeds the bounded frame size"
        )
    return struct.pack("<I", len(payload)) + payload


def _extract_ok(result: object) -> bool:
    """Read only the bounded response envelopes used by Desktop IPC."""
    current = result
    for _ in range(4):
        if not isinstance(current, dict):
            return False
        if current.get("ok") is True:
            return True
        current = current.get("result")
    return False


def _validate_global_state_file(file_path: Path) -> None:
    if not file_path.is_absolute():
        raise DesktopIpcUnavailable("Codex global state path must be absolute")
    try:
        metadata = file_path.stat(follow_symlinks=False)
    except OSError as exc:
        raise DesktopIpcUnavailable(
            f"Codex global state is unavailable: {exc}"
        ) from exc
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
        raise DesktopIpcUnavailable(
            "Codex global state must be a same-user regular file, not a symlink"
        )
    if metadata.st_size > MAX_GLOBAL_STATE_BYTES:
        raise DesktopIpcUnavailable("Codex global state exceeds the read limit")


def _read_thread_queue(thread_id: str, settings: Settings) -> list[dict[str, Any]]:
    file_path = settings.codex_global_state_file
    _validate_global_state_file(file_path)
    try:
        with file_path.open("r", encoding="utf-8") as stream:
            state = json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        raise DesktopIpcUnavailable(
            f"Codex global state could not be parsed: {exc}"
        ) from exc
    if not isinstance(state, dict):
        raise DesktopIpcUnavailable("Codex global state must be a JSON object")
    queues = state.get(QUEUED_FOLLOW_UPS_KEY, {})
    if not isinstance(queues, dict):
        raise DesktopIpcUnavailable("Codex queued follow-ups state must be an object")
    messages = queues.get(thread_id, [])
    if not isinstance(messages, list) or any(
        not isinstance(message, dict) for message in messages
    ):
        raise DesktopIpcUnavailable("Codex task queue has an invalid shape")
    if len(messages) > MAX_QUEUED_MESSAGES_PER_THREAD:
        raise DesktopIpcUnavailable("Codex task queue exceeds the safety limit")
    return messages


def desktop_queue_contains_message(
    thread_id: str, message_id: str, settings: Settings
) -> tuple[bool | None, str]:
    """Check the persisted Desktop queue without starting or steering a turn."""
    try:
        messages = _read_thread_queue(thread_id, settings)
    except DesktopIpcUnavailable as exc:
        return None, str(exc)
    found = any(message.get("id") == message_id for message in messages)
    return found, "Desktop queued follow-ups state was read"


def _queue_message(prompt: str, cwd: str, message_id: str) -> dict[str, Any]:
    context = {
        "prompt": prompt,
        "turnTrigger": "codex_monitor_queue",
        "addedFiles": [],
        "fileAttachments": [],
        "pastedTextAttachments": [],
        "ideContext": None,
        "imageAttachments": [],
        "appshotContexts": [],
        "commentAttachments": [],
        "mcpAppModelContextAttachments": [],
        "selectedTextAttachments": [],
        "responseTextAnnotations": [],
        "pullRequestChecks": [],
        "pullRequestMergeConflict": None,
        "workspaceRoots": [cwd],
    }
    return {
        "id": message_id,
        "text": prompt,
        "context": context,
        "cwd": cwd,
        "createdAt": int(time.time() * 1000),
        "mentionedBrowserFamilies": [],
    }


class _DesktopIpcClient:
    def __init__(self, socket_path: Path) -> None:
        _validate_socket_path(socket_path)
        self.socket_path = socket_path
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(SOCKET_TIMEOUT_SEC)
        try:
            self.socket.connect(str(socket_path))
        except OSError as exc:
            self.socket.close()
            raise DesktopIpcUnavailable(
                f"could not connect to Desktop IPC socket: {exc}"
            ) from exc
        self.client_id = INITIAL_CLIENT_ID
        try:
            response = self._request(
                "initialize",
                0,
                {"clientType": "codex-monitor"},
                delivery_sensitive=False,
            )
            result = response.get("result")
            client_id = result.get("clientId") if isinstance(result, dict) else None
            if not isinstance(client_id, str) or not client_id:
                raise DesktopIpcUnavailable(
                    "Desktop IPC initialize response did not contain a client id"
                )
        except Exception:
            self.close()
            raise
        self.client_id = client_id

    def close(self) -> None:
        try:
            self.socket.close()
        except OSError:
            pass

    def __enter__(self) -> _DesktopIpcClient:  # noqa: PYI034 - Python 3.10 API
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _send(self, message: dict[str, Any], *, delivery_sensitive: bool) -> None:
        try:
            self.socket.sendall(_frame(message))
        except OSError as exc:
            error = f"Desktop IPC send failed: {exc}"
            if delivery_sensitive:
                raise DesktopIpcUnknown(error) from exc
            raise DesktopIpcUnavailable(error) from exc

    def _read_exact(self, size: int, *, delivery_sensitive: bool) -> bytes:
        chunks = bytearray()
        try:
            while len(chunks) < size:
                chunk = self.socket.recv(size - len(chunks))
                if not chunk:
                    raise ConnectionError("Desktop IPC connection closed")
                chunks.extend(chunk)
        except (OSError, ConnectionError) as exc:
            error = f"Desktop IPC response was unavailable: {exc}"
            if delivery_sensitive:
                raise DesktopIpcUnknown(error) from exc
            raise DesktopIpcUnavailable(error) from exc
        return bytes(chunks)

    def _receive(self, *, delivery_sensitive: bool) -> dict[str, Any]:
        header = self._read_exact(4, delivery_sensitive=delivery_sensitive)
        size = struct.unpack("<I", header)[0]
        if not 0 < size <= MAX_FRAME_BYTES:
            error = f"Desktop IPC returned an invalid frame length: {size}"
            if delivery_sensitive:
                raise DesktopIpcUnknown(error)
            raise DesktopIpcUnavailable(error)
        payload = self._read_exact(size, delivery_sensitive=delivery_sensitive)
        try:
            message = json.loads(payload)
        except json.JSONDecodeError as exc:
            error = "Desktop IPC returned invalid JSON"
            if delivery_sensitive:
                raise DesktopIpcUnknown(error) from exc
            raise DesktopIpcUnavailable(error) from exc
        if not isinstance(message, dict):
            error = "Desktop IPC returned a non-object message"
            if delivery_sensitive:
                raise DesktopIpcUnknown(error)
            raise DesktopIpcUnavailable(error)
        return message

    def _reject_discovery(self, message: dict[str, Any]) -> None:
        request_id = message.get("requestId")
        if not isinstance(request_id, str):
            return
        self._send(
            {
                "type": "client-discovery-response",
                "requestId": request_id,
                "response": {"canHandle": False},
            },
            delivery_sensitive=False,
        )

    def _request(
        self,
        method: str,
        version: int,
        params: dict[str, Any],
        *,
        delivery_sensitive: bool,
        target_client_id: str | None = None,
    ) -> dict[str, Any]:
        request_id = str(uuid.uuid4())
        request: dict[str, Any] = {
            "type": "request",
            "requestId": request_id,
            "sourceClientId": self.client_id,
            "version": version,
            "method": method,
            "params": params,
            "timeoutMs": int(SOCKET_TIMEOUT_SEC * 1000),
        }
        if target_client_id is not None:
            request["targetClientId"] = target_client_id
        self._send(request, delivery_sensitive=delivery_sensitive)
        while True:
            message = self._receive(delivery_sensitive=delivery_sensitive)
            if message.get("type") == "client-discovery-request":
                self._reject_discovery(message)
                continue
            if (
                message.get("type") != "response"
                or message.get("requestId") != request_id
            ):
                continue
            if message.get("resultType") != "success":
                error = str(message.get("error") or "Desktop IPC request failed")
                if method == OWNER_DISCOVERY_METHOD and error == "no-client-found":
                    raise DesktopIpcNoOwner(error)
                raise DesktopIpcUnavailable(f"{method}: {error}")
            return message

    def discover_owner(self, thread_id: str) -> str:
        try:
            response = self._request(
                OWNER_DISCOVERY_METHOD,
                OWNER_DISCOVERY_VERSION,
                {"hostId": "local", "conversationId": thread_id},
                delivery_sensitive=False,
            )
        except DesktopIpcNoOwner:
            raise
        except DesktopIpcUnavailable as exc:
            raise DesktopIpcUnknown(f"Desktop ownership is unknown: {exc}") from exc
        owner_client_id = response.get("handledByClientId")
        if not isinstance(owner_client_id, str) or not owner_client_id:
            raise DesktopIpcUnknown(
                "Desktop IPC did not identify an owner for the target task"
            )
        return owner_client_id

    def steer_turn(
        self,
        thread_id: str,
        prompt: str,
        cwd: str,
        message_id: str,
        owner_client_id: str,
    ) -> None:
        try:
            self._request(
                STEER_METHOD,
                STEER_VERSION,
                _steer_params(thread_id, prompt, cwd, message_id),
                delivery_sensitive=True,
                target_client_id=owner_client_id,
            )
        except DesktopIpcUnavailable as exc:
            if any(marker in str(exc) for marker in NOT_STEERABLE_ERRORS):
                raise DesktopSteerRejected(str(exc)) from exc
            # Any other owner error may follow partial acceptance; never fall
            # through to the queue blindly — retries reconcile by marker.
            raise DesktopIpcUnknown(f"Desktop steer outcome is unknown: {exc}") from exc

    def set_queued_follow_ups(
        self,
        thread_id: str,
        messages: list[dict[str, Any]],
        owner_client_id: str,
    ) -> None:
        try:
            response = self._request(
                SET_QUEUE_METHOD,
                SET_QUEUE_VERSION,
                {
                    "conversationId": thread_id,
                    "state": {thread_id: messages},
                },
                delivery_sensitive=True,
                target_client_id=owner_client_id,
            )
        except DesktopIpcUnavailable as exc:
            # An active owner is known at this point. Even an explicit queue
            # rejection must not fall through to direct turn/start, which can
            # race the owner's current turn and corrupt Desktop UI state.
            raise DesktopIpcUnknown(
                f"active Desktop owner could not persist the native queue: {exc}"
            ) from exc
        if not _extract_ok(response.get("result")):
            raise DesktopIpcUnknown(
                "Desktop IPC acknowledged queued follow-ups without ok=true"
            )


def _steer_params(
    thread_id: str, prompt: str, cwd: str, message_id: str
) -> dict[str, Any]:
    # Same payload as Desktop's own steer: the queued-message shape doubles as
    # `restoreMessage`, which Desktop puts back in the queue if the turn ends
    # before the input is consumed.
    return {
        "conversationId": thread_id,
        "input": [{"type": "text", "text": prompt, "text_elements": []}],
        "restoreMessage": _queue_message(prompt, cwd, message_id),
        "serviceTier": None,
        "attachments": [],
        "clientUserMessageId": message_id,
        "additionalContext": None,
        "toolOutput": None,
    }


def enqueue_desktop_wake(
    thread_id: str,
    prompt: str,
    cwd: str,
    message_id: str,
    settings: Settings,
    *,
    steer: bool = False,
) -> DesktopQueueDelivery:
    """Deliver a wake through the current writer: steer, else native queue.

    With `steer`, the wake is appended to the in-flight turn exactly like the
    Desktop "steer" action on a queued message; only an explicit owner
    rejection (no active turn) falls back to the queue, which then starts the
    message once the task is idle.
    """
    if not prompt.strip():
        raise DesktopIpcUnavailable("Desktop wake prompt must not be empty")
    workspace = Path(cwd)
    if not workspace.is_absolute():
        raise DesktopIpcUnavailable("Desktop queue cwd must be absolute")
    with _DesktopIpcClient(settings.desktop_ipc_socket) as client:
        owner_client_id = client.discover_owner(thread_id)
        try:
            messages = _read_thread_queue(thread_id, settings)
        except DesktopIpcUnavailable as exc:
            raise DesktopIpcUnknown(
                f"active Desktop owner exists but its queue state is unreadable: {exc}"
            ) from exc
        if any(message.get("id") == message_id for message in messages):
            return DesktopQueueDelivery(
                message_id=message_id,
                owner_client_id=owner_client_id,
                already_queued=True,
            )
        if steer:
            try:
                client.steer_turn(thread_id, prompt, cwd, message_id, owner_client_id)
            except DesktopSteerRejected:
                pass
            else:
                return DesktopQueueDelivery(
                    message_id=message_id,
                    owner_client_id=owner_client_id,
                    already_queued=False,
                    steered=True,
                )
        if len(messages) >= MAX_QUEUED_MESSAGES_PER_THREAD:
            raise DesktopIpcUnknown("active Desktop task queue is full")
        client.set_queued_follow_ups(
            thread_id,
            [*messages, _queue_message(prompt, cwd, message_id)],
            owner_client_id,
        )
        return DesktopQueueDelivery(
            message_id=message_id,
            owner_client_id=owner_client_id,
            already_queued=False,
        )


def probe_desktop_ipc(
    settings: Settings, thread_id: str | None = None
) -> DesktopIpcProbe:
    """Check the live private queue transport without mutating task state."""
    try:
        _read_thread_queue(thread_id or "__probe__", settings)
    except DesktopIpcUnavailable as exc:
        queue_state_ready = False
        queue_detail = str(exc)
    else:
        queue_state_ready = True
        queue_detail = "Codex queued follow-ups state is readable"
    try:
        with _DesktopIpcClient(settings.desktop_ipc_socket) as client:
            if thread_id is None:
                return DesktopIpcProbe(
                    socket_path=str(settings.desktop_ipc_socket),
                    socket_ready=True,
                    owner_present=None,
                    queue_state_ready=queue_state_ready,
                    detail=(
                        "Desktop IPC initialized; no task id was supplied for owner "
                        f"discovery; {queue_detail}"
                    ),
                )
            try:
                client.discover_owner(thread_id)
            except DesktopIpcNoOwner as exc:
                return DesktopIpcProbe(
                    socket_path=str(settings.desktop_ipc_socket),
                    socket_ready=True,
                    owner_present=False,
                    queue_state_ready=queue_state_ready,
                    detail=f"{exc}; {queue_detail}",
                )
            return DesktopIpcProbe(
                socket_path=str(settings.desktop_ipc_socket),
                socket_ready=True,
                owner_present=True,
                queue_state_ready=queue_state_ready,
                detail=(
                    "Desktop IPC found the current owner for the target task; "
                    f"{queue_detail}"
                ),
            )
    except DesktopIpcError as exc:
        return DesktopIpcProbe(
            socket_path=str(settings.desktop_ipc_socket),
            socket_ready=False,
            owner_present=None,
            queue_state_ready=queue_state_ready,
            detail=f"{exc}; {queue_detail}",
        )
