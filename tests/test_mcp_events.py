from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from rooster.mcp_events import (
    CALLBACK_ENDPOINT_ERROR_CODE,
    McpEventsError,
    McpEventsHandler,
    deliver_mcp_event_batch,
    resolve_and_validate_callback,
)
from rooster.models import (
    DELIVERY_DELIVERED,
    DELIVERY_FAILED,
    DELIVERY_UNKNOWN,
    MonitorEvent,
    WakeBatch,
)
from rooster.settings import Settings


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / "data"
    state = data / "state"
    return Settings(
        data_dir=data,
        state_dir=state,
        log_dir=tmp_path / "logs",
        registry_file=data / "adapters.toml",
        disabled_marker=data / "DISABLED",
        ensure_lock=state / "ensure.lock",
        worker_heartbeat=state / "worker-heartbeat.json",
        wake_process_dir=state / "wake-processes",
        adapter_runtime_dir=state / "adapter-runtime",
        temporal_target="127.0.0.1:7233",
        temporal_namespace="codex-monitor",
        task_queue="codex-monitor-v1",
        codex_bin="/usr/bin/true",
        yt_bin="/usr/bin/true",
    )


def _secret(seed: bytes) -> str:
    return "whsec_" + base64.b64encode(seed).decode("ascii")


def _verify_signature(
    *, webhook_id: str, timestamp: str, body: bytes, signature_header: str, secret: str
) -> bool:
    key = base64.b64decode(secret[len("whsec_") :])
    expected = "v1," + base64.b64encode(
        hmac.new(
            key,
            f"{webhook_id}.{timestamp}.".encode("utf-8") + body,
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    return expected in signature_header.split(" ")


def test_ssrf_blocks_private_and_http_callbacks_by_default() -> None:
    with pytest.raises(McpEventsError) as exc:
        resolve_and_validate_callback("http://example.com/hook")
    assert exc.value.code == CALLBACK_ENDPOINT_ERROR_CODE

    with pytest.raises(McpEventsError) as exc2:
        resolve_and_validate_callback("https://127.0.0.1/hook")
    assert exc2.value.code == CALLBACK_ENDPOINT_ERROR_CODE
    assert exc2.value.data == {"reason": "private_address_blocked"}

    with pytest.raises(McpEventsError) as exc3:
        resolve_and_validate_callback("https://[::ffff:127.0.0.1]/hook")
    assert exc3.value.code == CALLBACK_ENDPOINT_ERROR_CODE
    assert exc3.value.data == {"reason": "private_address_blocked"}


@pytest.mark.asyncio
async def test_mcp_events_full_lifecycle_and_signature_verification(
    tmp_path: Path,
) -> None:
    received: list[dict[str, Any]] = []
    response_mode = {"status": 200}

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            body = json.loads(raw)
            received.append(
                {
                    "headers": dict(self.headers),
                    "raw": raw,
                    "json": body,
                }
            )
            if body.get("type") == "verification":
                reply = json.dumps({"challenge": body["challenge"]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)
                return
            self.send_response(response_mode["status"])
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    server = HTTPServer(("127.0.0.1", 0), Receiver)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    started_specs = []
    cancelled_ids = []

    async def fake_start(spec, _settings):
        started_specs.append(spec)

    async def fake_cancel(monitor_id, _settings):
        cancelled_ids.append(monitor_id)

    settings = _settings(tmp_path)
    handler = McpEventsHandler(
        settings,
        workspace_cwd=tmp_path,
        allow_private_callbacks=True,
        start_monitor_fn=fake_start,
        cancel_monitor_fn=fake_cancel,
    )

    try:
        # 1. initialize & server/discover advertise events capability
        init_res = await handler.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert "events" in init_res["result"]["capabilities"]

        disc_res = await handler.handle_request({"jsonrpc": "2.0", "id": 2, "method": "server/discover"})
        assert "events" in disc_res["result"]["capabilities"]

        # 2. events/list returns Jira and other built-in events
        list_res = await handler.handle_request({"jsonrpc": "2.0", "id": 3, "method": "events/list"})
        names = {e["name"] for e in list_res["result"]["events"]}
        assert "rooster.jira.issue.updated" in names
        assert "rooster.github.pr.updated" in names
        assert "rooster.file.changed" in names

        # 3. events/subscribe verifies callback and stores subscription
        secret_v1 = _secret(b"a" * 32)
        callback_url = f"http://127.0.0.1:{port}/callback"
        sub_res = await handler.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "events/subscribe",
                "params": {
                    "name": "rooster.jira.issue.updated",
                    "arguments": {"issue_key": "PROJ-99", "ignore_authors": ["me"]},
                    "delivery": {
                        "mode": "webhook",
                        "url": callback_url,
                        "secret": secret_v1,
                    },
                },
            }
        )
        assert "result" in sub_res, sub_res
        sub_id = sub_res["result"]["id"]
        assert sub_id.startswith("sub_")
        assert len(started_specs) == 1
        assert len(received) == 1
        assert received[0]["json"]["type"] == "verification"
        assert _verify_signature(
            webhook_id=received[0]["headers"]["webhook-id"],
            timestamp=received[0]["headers"]["webhook-timestamp"],
            body=received[0]["raw"],
            signature_header=received[0]["headers"]["webhook-signature"],
            secret=secret_v1,
        )

        # 4. Refresh with rotated secret signs with both old and new secrets
        secret_v2 = _secret(b"b" * 32)
        refresh_res = await handler.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "events/subscribe",
                "params": {
                    "name": "rooster.jira.issue.updated",
                    "arguments": {"ignore_authors": ["me"], "issue_key": "PROJ-99"},
                    "delivery": {
                        "mode": "webhook",
                        "url": callback_url,
                        "secret": secret_v2,
                    },
                },
            }
        )
        assert refresh_res["result"]["id"] == sub_id
        # New secret triggers fresh callback verification under secret_v2
        assert len(received) == 2
        assert received[1]["json"]["type"] == "verification"
        assert _verify_signature(
            webhook_id=received[1]["headers"]["webhook-id"],
            timestamp=received[1]["headers"]["webhook-timestamp"],
            body=received[1]["raw"],
            signature_header=received[1]["headers"]["webhook-signature"],
            secret=secret_v2,
        )

        # 5. Deliver event batch and check dual-secret Standard Webhooks signature
        event = MonitorEvent(
            event_id="event:v1:abc12345:1:succeeded",
            monitor_id=started_specs[0].monitor_id,
            thread_id=started_specs[0].thread_id,
            kind="SUCCEEDED",
            observation="SUCCEEDED",
            summary="PROJ-99: new Jira comment by Bob",
            evidence={"issue_key": "PROJ-99", "author": "Bob"},
            source_url="https://jira.example.com/browse/PROJ-99",
            observed_at="2026-12-08T13:30:00Z",
        )
        batch = WakeBatch(
            thread_id=started_specs[0].thread_id,
            workspace_cwd=str(tmp_path),
            events=[event],
        )
        delivery = deliver_mcp_event_batch(
            batch, sub_id, settings, allow_private_callbacks=True
        )
        assert delivery.status == DELIVERY_DELIVERED
        assert len(received) == 3
        ev_req = received[2]
        assert ev_req["json"]["eventId"] == event.event_id
        assert ev_req["json"]["name"] == "rooster.jira.issue.updated"
        assert _verify_signature(
            webhook_id=ev_req["headers"]["webhook-id"],
            timestamp=ev_req["headers"]["webhook-timestamp"],
            body=ev_req["raw"],
            signature_header=ev_req["headers"]["webhook-signature"],
            secret=secret_v2,
        )
        assert _verify_signature(
            webhook_id=ev_req["headers"]["webhook-id"],
            timestamp=ev_req["headers"]["webhook-timestamp"],
            body=ev_req["raw"],
            signature_header=ev_req["headers"]["webhook-signature"],
            secret=secret_v1,
        )

        # 6. HTTP 410 is non-retryable FAILED; HTTP 500 is retryable UNKNOWN
        response_mode["status"] = 410
        assert (
            deliver_mcp_event_batch(
                batch, sub_id, settings, allow_private_callbacks=True
            ).status
            == DELIVERY_FAILED
        )
        response_mode["status"] = 500
        assert (
            deliver_mcp_event_batch(
                batch, sub_id, settings, allow_private_callbacks=True
            ).status
            == DELIVERY_UNKNOWN
        )

        # 7. events/unsubscribe deletes subscription and cancels monitor
        unsub = await handler.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "events/unsubscribe",
                "params": {
                    "name": "rooster.jira.issue.updated",
                    "arguments": {"issue_key": "PROJ-99", "ignore_authors": ["me"]},
                    "delivery": {"mode": "webhook", "url": callback_url},
                },
            }
        )
        assert unsub["result"] == {}
        assert cancelled_ids == [started_specs[0].monitor_id]
        # Delivery after unsubscribe fails closed
        assert (
            deliver_mcp_event_batch(
                batch, sub_id, settings, allow_private_callbacks=True
            ).status
            == DELIVERY_FAILED
        )
    finally:
        server.shutdown()
        server.server_close()
