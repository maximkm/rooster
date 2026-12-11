"""MCP Events protocol support (Streamable HTTP JSON-RPC + Standard Webhooks delivery).

Implements the OpenAI / MCP Events profile:
- Capability advertisement (`events: {}`) for `initialize` and MCP 2.0 `server/discover`
- `events/list`, `events/subscribe`, `events/unsubscribe`
- Callback URL SSRF validation and signed challenge verification (JSON-RPC `-32015`)
- Standard Webhooks HMAC-SHA256 signing with rotation window support
- Persistent file-locked subscription storage paired with Temporal `MonitorWorkflow`
  and `WakeDispatcherWorkflow` (`mcpevt-<hash>` thread keyspace)

Note: Local stdio Codex CLI/Desktop does not currently support MCP Events; this
transport targets Streamable HTTP MCP Events clients while preserving local wake
transports.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import socket
import ssl
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import APP_NAME, __version__
from .ids import canonical_json, make_monitor_id, mcp_event_thread_id
from .models import (
    DELIVERY_DELIVERED,
    DELIVERY_FAILED,
    DELIVERY_UNKNOWN,
    MonitorEvent,
    MonitorSpec,
    WakeBatch,
    WakeDeliveryResult,
)
from .presets import (
    build_endpoint_ready_config,
    build_file_change_config,
    build_git_ref_config,
    build_github_actions_config,
    build_github_pr_config,
    build_http_json_config,
    build_jira_issue_config,
    build_k8s_job_config,
    build_log_regex_config,
    build_process_exit_config,
)
from .redaction import redact_text
from .settings import Settings
from .validation import normalize_poll_interval, utc_now, validate_config
from .yql_contract import (
    allowed_yql_proxies,
    default_yql_proxy,
    validate_yql_proxy,
)

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_2_0_PROTOCOL_VERSION = "2026-07-28"
CALLBACK_ENDPOINT_ERROR_CODE = -32015
INVALID_PARAMS_ERROR_CODE = -32602
METHOD_NOT_FOUND_ERROR_CODE = -32601
UNAUTHORIZED_ERROR_CODE = -32001

DEFAULT_SUBSCRIPTION_TTL_MS = 24 * 60 * 60 * 1000
MIN_SUBSCRIPTION_TTL_MS = 5 * 60 * 1000
MAX_SUBSCRIPTION_TTL_MS = 30 * 24 * 60 * 60 * 1000
SECRET_ROTATION_WINDOW_SEC = 300
VERIFICATION_CACHE_TTL_SEC = 900
WEBHOOK_TIMEOUT_SEC = 10
MAX_HTTP_REQUEST_BYTES = 256 * 1024


class McpEventsError(Exception):
    """Structured JSON-RPC error for MCP Events handlers."""

    def __init__(
        self, code: int, message: str, data: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass
class EventSubscription:
    subscription_id: str
    principal: str
    event_name: str
    arguments: dict[str, Any]
    callback_url: str
    secret: str
    refresh_before: str | None
    monitor_id: str
    thread_id: str
    created_at: str
    updated_at: str
    previous_secret: str | None = None
    secret_rotated_at: float | None = None
    cursor: str | None = None
    generation: int = 1

    def is_expired(self, *, now: datetime | None = None) -> bool:
        if self.refresh_before is None:
            return False
        ref = now or utc_now()
        exp = datetime.fromisoformat(self.refresh_before.replace("Z", "+00:00"))
        return ref >= exp

    def active_secrets(self, *, now_ts: float | None = None) -> list[str]:
        keys = [self.secret]
        if (
            self.previous_secret
            and self.previous_secret != self.secret
            and self.secret_rotated_at is not None
        ):
            current_ts = time.time() if now_ts is None else now_ts
            if current_ts - self.secret_rotated_at <= SECRET_ROTATION_WINDOW_SEC:
                keys.append(self.previous_secret)
        return keys


# Event catalog ---------------------------------------------------------------

_BASE_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "monitor_id": {"type": "string"},
        "kind": {"type": "string"},
        "observation": {"type": "string"},
        "summary": {"type": "string"},
        "evidence": {"type": "object"},
        "source_url": {"type": ["string", "null"]},
    },
    "required": ["monitor_id", "kind", "observation", "summary", "evidence"],
    "additionalProperties": False,
}


def event_catalog() -> list[dict[str, Any]]:
    """Return MCP `events/list` definitions for all built-in Rooster sources."""
    return [
        {
            "name": "rooster.jira.issue.updated",
            "description": (
                "Fires when a Jira issue receives a matching new comment, reaches a "
                "target/failure/cancel status, or changes status or assignee."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "issue_key": {
                        "type": "string",
                        "description": "Jira issue key (e.g. PROJ-1234).",
                    },
                    "base_url": {"type": "string"},
                    "watch_comments": {"type": "boolean", "default": True},
                    "watch_status": {"type": "boolean", "default": True},
                    "watch_assignee": {"type": "boolean", "default": False},
                    "target_statuses": {"type": "array", "items": {"type": "string"}},
                    "failure_statuses": {"type": "array", "items": {"type": "string"}},
                    "cancel_statuses": {"type": "array", "items": {"type": "string"}},
                    "any_status_change": {"type": "boolean", "default": False},
                    "ignore_authors": {"type": "array", "items": {"type": "string"}},
                    "authors": {"type": "array", "items": {"type": "string"}},
                    "comment_pattern": {"type": "string"},
                    "poll_interval_sec": {"type": "integer", "default": 60},
                },
                "required": ["issue_key"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.github.pr.updated",
            "description": (
                "Fires when a GitHub PR receives a new review or comment, finishes CI "
                "checks, or is merged/closed."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "GitHub repository in owner/name format.",
                    },
                    "pr_number": {"type": "integer", "minimum": 1},
                    "watch_merge_or_close": {"type": "boolean", "default": True},
                    "watch_reviews": {"type": "boolean", "default": True},
                    "watch_comments": {"type": "boolean", "default": True},
                    "watch_checks": {"type": "boolean", "default": False},
                    "ignore_authors": {"type": "array", "items": {"type": "string"}},
                    "poll_interval_sec": {"type": "integer", "default": 60},
                },
                "required": ["repo", "pr_number"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.http.status.changed",
            "description": (
                "Fires when a read-only HTTP JSON endpoint transitions to a terminal "
                "status value."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "subject_id": {"type": "string"},
                    "url": {"type": "string"},
                    "status_path": {"type": "string", "default": "status"},
                    "pending_values": {"type": "array", "items": {"type": "string"}},
                    "success_values": {"type": "array", "items": {"type": "string"}},
                    "failed_values": {"type": "array", "items": {"type": "string"}},
                    "cancelled_values": {"type": "array", "items": {"type": "string"}},
                    "anomaly_values": {"type": "array", "items": {"type": "string"}},
                    "case_insensitive": {"type": "boolean", "default": True},
                    "poll_interval_sec": {"type": "integer", "default": 30},
                },
                "required": ["subject_id", "url"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.log.pattern.matched",
            "description": (
                "Fires when a local UTF-8 log matches an explicit success, failure, "
                "cancellation, or anomaly regex."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "subject_id": {"type": "string"},
                    "file": {"type": "string"},
                    "success_patterns": {"type": "array", "items": {"type": "string"}},
                    "failure_patterns": {"type": "array", "items": {"type": "string"}},
                    "cancel_patterns": {"type": "array", "items": {"type": "string"}},
                    "anomaly_patterns": {"type": "array", "items": {"type": "string"}},
                    "poll_interval_sec": {"type": "integer", "default": 30},
                },
                "required": ["subject_id", "file"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.file.changed",
            "description": (
                "Fires when a local file or directory appears, disappears, grows to "
                "min_bytes, or is modified."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "subject_id": {"type": "string"},
                    "path": {"type": "string"},
                    "mode": {
                        "type": "string",
                        "enum": ["exists", "missing", "modified", "size_at_least"],
                        "default": "exists",
                    },
                    "min_bytes": {"type": "integer", "minimum": 0},
                    "hash_content": {"type": "boolean", "default": True},
                    "poll_interval_sec": {"type": "integer", "default": 30},
                },
                "required": ["subject_id", "path"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.github.actions.finished",
            "description": (
                "Fires when a GitHub Actions workflow run completes, fails, or is cancelled."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "run_id": {"type": "integer", "minimum": 1},
                    "branch": {"type": "string"},
                    "workflow": {"type": "string"},
                    "poll_interval_sec": {"type": "integer", "default": 30},
                },
                "required": ["repo"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.endpoint.ready",
            "description": (
                "Fires when a TCP port or HTTP(S) readiness endpoint becomes available."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "subject_id": {"type": "string"},
                    "target": {"type": "string"},
                    "expected_status": {"type": "array", "items": {"type": "integer"}},
                    "body_regex": {"type": "string"},
                    "poll_interval_sec": {"type": "integer", "default": 15},
                },
                "required": ["subject_id", "target"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.process.exited",
            "description": (
                "Fires when a local OS PID exits (with PID-reuse protection)."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "subject_id": {"type": "string"},
                    "pid": {"type": "integer", "minimum": 1},
                    "exit_code_file": {"type": "string"},
                    "log_file": {"type": "string"},
                    "poll_interval_sec": {"type": "integer", "default": 15},
                },
                "required": ["subject_id", "pid"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.git.ref.updated",
            "description": (
                "Fires when a Git remote branch or tag receives a new commit, appears, or matches a SHA."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "remote": {"type": "string", "default": "origin"},
                    "mode": {
                        "type": "string",
                        "enum": ["changed", "exists", "matches"],
                        "default": "changed",
                    },
                    "expected_sha": {"type": "string"},
                    "poll_interval_sec": {"type": "integer", "default": 30},
                },
                "required": ["ref"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.k8s.resource.ready",
            "description": (
                "Fires when a Kubernetes Job or Pod finishes, becomes Ready, fails, or hits CrashLoopBackOff."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "kind": {"type": "string", "enum": ["job", "pod"], "default": "job"},
                    "namespace": {"type": "string", "default": "default"},
                    "context": {"type": "string"},
                    "wait_ready": {"type": "boolean", "default": False},
                    "poll_interval_sec": {"type": "integer", "default": 30},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
        {
            "name": "rooster.yql.query.finished",
            "description": (
                "Fires when an existing YQL Query Tracker query completes, fails, "
                "aborts, times out, or degrades."
            ),
            "delivery": ["webhook"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query_id": {"type": "string"},
                    "proxy": {
                        "type": "string",
                        "description": "Allowlisted YTsaurus proxy hostname (default: $ROOSTER_YQL_DEFAULT_PROXY).",
                    },
                    "poll_interval_sec": {"type": "integer", "default": 30},
                },
                "required": ["query_id"],
                "additionalProperties": False,
            },
            "payloadSchema": _BASE_PAYLOAD_SCHEMA,
        },
    ]


_EVENT_NAMES = {entry["name"] for entry in event_catalog()}


# Standard Webhooks & SSRF protection -----------------------------------------


def decode_webhook_secret(secret: str) -> bytes:
    """Validate a `whsec_<base64>` secret decoding to 24-64 bytes."""
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise McpEventsError(
            INVALID_PARAMS_ERROR_CODE,
            "delivery.secret must start with 'whsec_'",
        )
    encoded = secret[len("whsec_") :]
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise McpEventsError(
            INVALID_PARAMS_ERROR_CODE,
            "delivery.secret must contain valid base64 after 'whsec_'",
        ) from exc
    if not 24 <= len(raw) <= 64:
        raise McpEventsError(
            INVALID_PARAMS_ERROR_CODE,
            "delivery.secret must decode to 24-64 bytes",
        )
    return raw


def sign_standard_webhook(
    *,
    webhook_id: str,
    timestamp: int,
    body: bytes,
    secrets_list: list[str],
) -> str:
    """Build a Standard Webhooks `webhook-signature` header value (`v1,...`)."""
    signed_payload = f"{webhook_id}.{timestamp}.".encode("utf-8") + body
    parts = []
    for secret in secrets_list:
        key = decode_webhook_secret(secret)
        digest = hmac.new(key, signed_payload, hashlib.sha256).digest()
        parts.append("v1," + base64.b64encode(digest).decode("ascii"))
    return " ".join(parts)


def _is_non_public_ip(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def resolve_and_validate_callback(
    url: str, *, allow_private_callbacks: bool = False
) -> tuple[str, str, int, str, list[str]]:
    """Validate callback URL and resolve safe destination IPs.

    Returns `(scheme, hostname, port, target_path, resolved_ips)`.
    """
    if not isinstance(url, str) or not url.strip():
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            "callback URL must be a non-empty string",
            {"reason": "invalid_url"},
        )
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme != "https" and not (allow_private_callbacks and scheme == "http"):
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            "callback URL must use HTTPS",
            {"reason": "https_required"},
        )
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            "callback URL must include a hostname without embedded credentials",
            {"reason": "invalid_url"},
        )
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            f"callback URL has an invalid port: {exc}",
            {"reason": "invalid_url"},
        ) from exc
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"

    try:
        infos = socket.getaddrinfo(
            parsed.hostname, port, type=socket.SOCK_STREAM
        )
    except OSError as exc:
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            f"callback hostname resolution failed: {redact_text(exc)}",
            {"reason": "dns_error"},
        ) from exc
    if not infos:
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            "callback hostname resolved to no addresses",
            {"reason": "dns_error"},
        )
    resolved_ips: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_str = sockaddr[0]
        if not allow_private_callbacks and _is_non_public_ip(ip_str):
            raise McpEventsError(
                CALLBACK_ENDPOINT_ERROR_CODE,
                "callback URL resolved to a non-public address",
                {"reason": "private_address_blocked"},
            )
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)
    return scheme, parsed.hostname, port, target, resolved_ips


def _post_pinned_webhook(
    *,
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout_sec: float = WEBHOOK_TIMEOUT_SEC,
    allow_private_callbacks: bool = False,
) -> tuple[int, bytes]:
    """POST directly to validated resolved IPs without following redirects."""
    scheme, hostname, port, target, resolved_ips = resolve_and_validate_callback(
        url, allow_private_callbacks=allow_private_callbacks
    )
    host_for_header = f"[{hostname}]" if ":" in hostname else hostname
    host_header = (
        host_for_header
        if ((scheme == "https" and port == 443) or (scheme == "http" and port == 80))
        else f"{host_for_header}:{port}"
    )
    request_headers = {"Host": host_header, **headers}

    last_exc: Exception | None = None
    for resolved_ip in resolved_ips:
        conn: http.client.HTTPConnection | None = None
        try:
            if scheme == "https":
                context = ssl.create_default_context()
                raw_sock = socket.create_connection((resolved_ip, port), timeout=timeout_sec)
                try:
                    tls_sock = context.wrap_socket(raw_sock, server_hostname=hostname)
                except Exception:
                    raw_sock.close()
                    raise
                conn = http.client.HTTPSConnection(hostname, port, timeout=timeout_sec)
                conn.sock = tls_sock
            else:
                conn = http.client.HTTPConnection(resolved_ip, port, timeout=timeout_sec)
            conn.request("POST", target, body=body, headers=request_headers)
            response = conn.getresponse()
            data = response.read(64 * 1024)
            return response.status, data
        except (OSError, http.client.HTTPException) as exc:
            last_exc = exc
        finally:
            if conn is not None:
                conn.close()
    assert last_exc is not None
    raise last_exc


# Subscription store ----------------------------------------------------------


class SubscriptionStore:
    """File-locked durable store for MCP Events subscriptions."""

    def __init__(self, state_dir: Path) -> None:
        self.root = state_dir
        self.file_path = state_dir / "subscriptions.json"
        self.lock_path = state_dir / "subscriptions.lock"
        self._cache_lock = threading.Lock()
        self._verification_cache: dict[tuple[str, str, str], float] = {}

    def _ensure_dir(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)

    def _locked_load_doc(self, fd: int) -> dict[str, Any]:
        if not self.file_path.exists():
            return {"schema_version": 1, "subscriptions": {}, "generations": {}}
        raw = json.loads(self.file_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("subscriptions"), dict):
            raise RuntimeError(f"corrupt subscription store: {self.file_path}")
        if not isinstance(raw.get("generations"), dict):
            raw["generations"] = {}
        return raw

    def _locked_load(self, fd: int) -> dict[str, dict[str, Any]]:
        return self._locked_load_doc(fd)["subscriptions"]

    def _locked_save(
        self,
        subs: dict[str, dict[str, Any]],
        generations: dict[str, int] | None = None,
    ) -> None:
        self._ensure_dir()
        fd, tmp_name = tempfile.mkstemp(
            prefix=".subscriptions.", suffix=".tmp", dir=self.root
        )
        os.chmod(tmp_name, 0o600)
        try:
            payload: dict[str, Any] = {
                "schema_version": 1,
                "subscriptions": subs,
            }
            if generations is not None:
                payload["generations"] = generations
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    payload,
                    stream,
                    ensure_ascii=False,
                    sort_keys=True,
                    indent=2,
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, self.file_path)
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def _with_lock(self, fn):
        self._ensure_dir()
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return fn(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def get(self, subscription_id: str) -> EventSubscription | None:
        def op(fd: int) -> EventSubscription | None:
            data = self._locked_load(fd).get(subscription_id)
            return EventSubscription(**data) if isinstance(data, dict) else None

        return self._with_lock(op)

    def list_all(self) -> list[EventSubscription]:
        def op(fd: int) -> list[EventSubscription]:
            return [
                EventSubscription(**item)
                for item in self._locked_load(fd).values()
                if isinstance(item, dict)
            ]

        return self._with_lock(op)

    def upsert(self, sub: EventSubscription) -> EventSubscription:
        def op(fd: int) -> EventSubscription:
            doc = self._locked_load_doc(fd)
            doc["subscriptions"][sub.subscription_id] = asdict(sub)
            prev_gen = doc["generations"].get(sub.subscription_id, 0)
            if not isinstance(prev_gen, int) or sub.generation > prev_gen:
                doc["generations"][sub.subscription_id] = sub.generation
            self._locked_save(doc["subscriptions"], doc["generations"])
            return sub

        return self._with_lock(op)

    def delete(self, subscription_id: str) -> EventSubscription | None:
        def op(fd: int) -> EventSubscription | None:
            doc = self._locked_load_doc(fd)
            removed = doc["subscriptions"].pop(subscription_id, None)
            if removed is not None:
                prev_gen = doc["generations"].get(subscription_id, 0)
                removed_gen = removed.get("generation", 1)
                if isinstance(removed_gen, int) and (
                    not isinstance(prev_gen, int) or removed_gen > prev_gen
                ):
                    doc["generations"][subscription_id] = removed_gen
                self._locked_save(doc["subscriptions"], doc["generations"])
                return EventSubscription(**removed)
            return None

        return self._with_lock(op)

    def next_generation(self, subscription_id: str) -> int:
        def op(fd: int) -> int:
            doc = self._locked_load_doc(fd)
            prev_gen = doc["generations"].get(subscription_id, 0)
            if not isinstance(prev_gen, int) or prev_gen < 0:
                prev_gen = 0
            return prev_gen + 1

        return self._with_lock(op)

    def _secret_key(self, secret: str) -> str:
        return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:24]

    def is_callback_verified(
        self, principal: str, callback_url: str, secret: str
    ) -> bool:
        key = (principal, callback_url, self._secret_key(secret))
        with self._cache_lock:
            expires = self._verification_cache.get(key)
            if expires is None:
                return False
            if time.monotonic() > expires:
                self._verification_cache.pop(key, None)
                return False
            return True

    def mark_callback_verified(
        self, principal: str, callback_url: str, secret: str
    ) -> None:
        key = (principal, callback_url, self._secret_key(secret))
        with self._cache_lock:
            self._verification_cache[key] = (
                time.monotonic() + VERIFICATION_CACHE_TTL_SEC
            )


def make_subscription_id(
    *,
    principal: str,
    callback_url: str,
    event_name: str,
    arguments: dict[str, Any],
) -> str:
    """Derive a deterministic subscription ID from canonical identity."""
    canonical = canonical_json(
        {
            "principal": principal,
            "callback_url": callback_url,
            "event_name": event_name,
            "arguments": arguments,
        }
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"sub_{digest}"


def build_monitor_spec_for_event(
    *,
    event_name: str,
    arguments: dict[str, Any],
    subscription_id: str,
    workspace_cwd: Path,
    deadline_at: str,
    generation: int = 1,
) -> MonitorSpec:
    """Compile an MCP Event subscription into a canonical Temporal MonitorSpec."""
    thread_id = mcp_event_thread_id(subscription_id)
    default_interval = (
        60
        if event_name in {"rooster.jira.issue.updated", "rooster.github.pr.updated"}
        else 30
    )
    raw_interval = arguments.get("poll_interval_sec", default_interval)
    if isinstance(raw_interval, bool) or not isinstance(raw_interval, int):
        raise McpEventsError(
            INVALID_PARAMS_ERROR_CODE, "poll_interval_sec must be an integer"
        )
    poll_interval = normalize_poll_interval(raw_interval)

    if event_name == "rooster.jira.issue.updated":
        issue_key = arguments.get("issue_key")
        if not isinstance(issue_key, str):
            raise McpEventsError(INVALID_PARAMS_ERROR_CODE, "issue_key is required")
        config = build_jira_issue_config(
            issue_key=issue_key,
            base_url=arguments.get("base_url"),
            watch_comments=arguments.get("watch_comments", True),
            watch_status=arguments.get("watch_status", True),
            watch_assignee=arguments.get("watch_assignee", False),
            target_statuses=arguments.get("target_statuses"),
            failure_statuses=arguments.get("failure_statuses"),
            cancel_statuses=arguments.get("cancel_statuses"),
            any_status_change=arguments.get("any_status_change", False),
            ignore_authors=arguments.get("ignore_authors"),
            authors=arguments.get("authors"),
            comment_pattern=arguments.get("comment_pattern"),
        )
        adapter_type, adapter_name, subject_id = "json", "jira-issue", issue_key.strip()
    elif event_name == "rooster.github.pr.updated":
        repo = arguments.get("repo")
        pr_number = arguments.get("pr_number")
        if not isinstance(repo, str) or not isinstance(pr_number, int):
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE, "repo and integer pr_number are required"
            )
        config = build_github_pr_config(
            repo=repo,
            pr_number=pr_number,
            watch_merge_or_close=arguments.get("watch_merge_or_close", True),
            watch_reviews=arguments.get("watch_reviews", True),
            watch_comments=arguments.get("watch_comments", True),
            watch_checks=arguments.get("watch_checks", False),
            ignore_authors=arguments.get("ignore_authors"),
        )
        adapter_type, adapter_name, subject_id = (
            "json",
            "github-pr",
            f"{repo.strip()}#{pr_number}",
        )
    elif event_name == "rooster.http.status.changed":
        raw_subject = arguments.get("subject_id")
        url = arguments.get("url")
        if not isinstance(raw_subject, str) or not raw_subject.strip() or not isinstance(url, str):
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE, "subject_id and url are required"
            )
        subject_id = raw_subject.strip()
        config = build_http_json_config(
            subject_id=subject_id,
            url=url,
            status_path=arguments.get("status_path", "status"),
            pending_values=arguments.get("pending_values"),
            success_values=arguments.get("success_values"),
            failed_values=arguments.get("failed_values"),
            cancelled_values=arguments.get("cancelled_values"),
            anomaly_values=arguments.get("anomaly_values"),
            case_insensitive=arguments.get("case_insensitive", True),
        )
        adapter_type, adapter_name = "json", "http-json"
    elif event_name == "rooster.log.pattern.matched":
        resolved_ws = workspace_cwd.resolve()
        if resolved_ws in {Path("/"), Path.home().resolve()}:
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE,
                "rooster.log.pattern.matched requires a scoped --workspace directory "
                "(cannot serve from / or $HOME)",
            )
        raw_subject = arguments.get("subject_id")
        file_path = arguments.get("file")
        if not isinstance(raw_subject, str) or not raw_subject.strip() or not isinstance(file_path, str):
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE, "subject_id and file are required"
            )
        subject_id = raw_subject.strip()
        config = build_log_regex_config(
            subject_id=subject_id,
            file=file_path,
            success_patterns=arguments.get("success_patterns"),
            failure_patterns=arguments.get("failure_patterns"),
            cancel_patterns=arguments.get("cancel_patterns"),
            anomaly_patterns=arguments.get("anomaly_patterns"),
        )
        adapter_type, adapter_name = "json", "log-regex"
    elif event_name == "rooster.file.changed":
        resolved_ws = workspace_cwd.resolve()
        if resolved_ws in {Path("/"), Path.home().resolve()}:
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE,
                "rooster.file.changed requires a scoped --workspace directory "
                "(cannot serve from / or $HOME)",
            )
        raw_subject = arguments.get("subject_id")
        path = arguments.get("path")
        if not isinstance(raw_subject, str) or not raw_subject.strip() or not isinstance(path, str):
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE, "subject_id and path are required"
            )
        subject_id = raw_subject.strip()
        config = build_file_change_config(
            subject_id=subject_id,
            path=path,
            mode=arguments.get("mode", "exists"),
            min_bytes=arguments.get("min_bytes"),
            hash_content=arguments.get("hash_content", True),
        )
        adapter_type, adapter_name = "json", "file-change"
    elif event_name == "rooster.github.actions.finished":
        repo = arguments.get("repo")
        if not isinstance(repo, str):
            raise McpEventsError(INVALID_PARAMS_ERROR_CODE, "repo is required")
        config = build_github_actions_config(
            repo=repo,
            run_id=arguments.get("run_id"),
            branch=arguments.get("branch"),
            workflow=arguments.get("workflow"),
        )
        run_id = arguments.get("run_id")
        subject_id = (
            f"{repo.strip()}#run-{run_id}"
            if run_id is not None
            else f"{repo.strip()}:{arguments.get('workflow') or arguments.get('branch')}"
        )
        adapter_type, adapter_name = "json", "github-actions"
    elif event_name == "rooster.endpoint.ready":
        raw_subject = arguments.get("subject_id")
        target = arguments.get("target")
        if not isinstance(raw_subject, str) or not raw_subject.strip() or not isinstance(target, str):
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE, "subject_id and target are required"
            )
        subject_id = raw_subject.strip()
        config = build_endpoint_ready_config(
            subject_id=subject_id,
            target=target,
            expected_status=arguments.get("expected_status"),
            body_regex=arguments.get("body_regex"),
        )
        adapter_type, adapter_name = "json", "endpoint-ready"
    elif event_name == "rooster.process.exited":
        resolved_ws = workspace_cwd.resolve()
        if resolved_ws in {Path("/"), Path.home().resolve()}:
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE,
                "rooster.process.exited requires a scoped --workspace directory "
                "(cannot serve from / or $HOME)",
            )
        raw_subject = arguments.get("subject_id")
        pid = arguments.get("pid")
        if not isinstance(raw_subject, str) or not raw_subject.strip() or isinstance(pid, bool) or not isinstance(pid, int):
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE, "subject_id and integer pid are required"
            )
        subject_id = raw_subject.strip()
        config = build_process_exit_config(
            subject_id=subject_id,
            pid=pid,
            exit_code_file=arguments.get("exit_code_file"),
            log_file=arguments.get("log_file"),
        )
        adapter_type, adapter_name = "json", "process-exit"
    elif event_name == "rooster.git.ref.updated":
        ref = arguments.get("ref")
        if not isinstance(ref, str):
            raise McpEventsError(INVALID_PARAMS_ERROR_CODE, "ref is required")
        remote = arguments.get("remote", "origin")
        config = build_git_ref_config(
            ref=ref,
            remote=remote,
            mode=arguments.get("mode", "changed"),
            expected_sha=arguments.get("expected_sha"),
        )
        subject_id = f"{str(remote).strip()}:{ref.strip()}"[:120]
        adapter_type, adapter_name = "json", "git-ref"
    elif event_name == "rooster.k8s.resource.ready":
        name = arguments.get("name")
        if not isinstance(name, str):
            raise McpEventsError(INVALID_PARAMS_ERROR_CODE, "name is required")
        kind = arguments.get("kind", "job")
        namespace = arguments.get("namespace", "default")
        config = build_k8s_job_config(
            name=name,
            kind=kind,
            namespace=namespace,
            context=arguments.get("context"),
            wait_ready=arguments.get("wait_ready", False),
        )
        subject_id = f"{str(namespace).strip()}/{str(kind).lower()}/{name.strip()}"[:120]
        adapter_type, adapter_name = "json", "k8s-job"
    elif event_name == "rooster.yql.query.finished":
        query_id = arguments.get("query_id")
        if not isinstance(query_id, str) or not query_id.strip():
            raise McpEventsError(INVALID_PARAMS_ERROR_CODE, "query_id is required")
        proxy = validate_yql_proxy(
            arguments.get("proxy") or default_yql_proxy(), allowed_yql_proxies()
        )
        adapter_type, adapter_name, subject_id, config = (
            "yql",
            "yql",
            query_id.strip(),
            {"proxy": proxy},
        )
    else:
        raise McpEventsError(
            INVALID_PARAMS_ERROR_CODE, f"unknown event name: {event_name!r}"
        )

    monitor_id = make_monitor_id(
        thread_id=thread_id,
        adapter_type=adapter_type,
        adapter_name=adapter_name,
        subject_id=subject_id,
        generation=generation,
    )
    return MonitorSpec(
        schema_version=1,
        monitor_id=monitor_id,
        thread_id=thread_id,
        workspace_cwd=str(workspace_cwd.resolve()),
        adapter_type=adapter_type,
        adapter_name=adapter_name,
        subject_id=subject_id,
        config=validate_config(config),
        poll_interval_sec=poll_interval,
        deadline_at=deadline_at,
        generation=generation,
        created_at=utc_now().isoformat().replace("+00:00", "Z"),
    )


# Callback verification & delivery --------------------------------------------


def verify_callback_endpoint(
    *,
    callback_url: str,
    secret: str,
    subscription_id: str,
    allow_private_callbacks: bool = False,
    timeout_sec: float = WEBHOOK_TIMEOUT_SEC,
) -> None:
    """Send a signed Standard Webhooks verification challenge and require echo."""
    challenge = secrets.token_urlsafe(24)
    webhook_id = f"msg_verification_{secrets.token_hex(12)}"
    timestamp = int(time.time())
    body = json.dumps(
        {"type": "verification", "challenge": challenge},
        separators=(",", ":"),
    ).encode("utf-8")
    signature = sign_standard_webhook(
        webhook_id=webhook_id,
        timestamp=timestamp,
        body=body,
        secrets_list=[secret],
    )
    headers = {
        "Content-Type": "application/json",
        "webhook-id": webhook_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": signature,
        "X-MCP-Subscription-Id": subscription_id,
    }
    try:
        status, response_body = _post_pinned_webhook(
            url=callback_url,
            body=body,
            headers=headers,
            timeout_sec=timeout_sec,
            allow_private_callbacks=allow_private_callbacks,
        )
    except McpEventsError:
        raise
    except TimeoutError as exc:
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            "callback verification timed out",
            {"reason": "timeout"},
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            f"callback verification failed: {redact_text(exc)}",
            {"reason": "connection_error"},
        ) from exc
    if not 200 <= status < 300:
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            f"callback verification returned HTTP {status}",
            {"reason": "non_2xx_response", "status": status},
        )
    try:
        parsed = json.loads(response_body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            "callback verification response is not valid JSON",
            {"reason": "challenge_failed"},
        ) from exc
    returned = parsed.get("challenge") if isinstance(parsed, dict) else None
    if not isinstance(returned, str) or not hmac.compare_digest(returned, challenge):
        raise McpEventsError(
            CALLBACK_ENDPOINT_ERROR_CODE,
            "callback verification challenge mismatch",
            {"reason": "challenge_failed"},
        )


def _event_payload(sub: EventSubscription, event: MonitorEvent) -> dict[str, Any]:
    return {
        "eventId": event.event_id,
        "name": sub.event_name,
        "timestamp": event.observed_at,
        "data": {
            "monitor_id": event.monitor_id,
            "kind": event.kind,
            "observation": event.observation,
            "summary": event.summary,
            "evidence": event.evidence,
            "source_url": event.source_url,
        },
        "cursor": None,
    }


def deliver_mcp_event_batch(
    batch: WakeBatch,
    subscription_id: str,
    settings: Settings,
    *,
    allow_private_callbacks: bool | None = None,
) -> WakeDeliveryResult:
    """Deliver a Temporal wake batch to a subscribed MCP Events webhook."""
    store = SubscriptionStore(settings.mcp_events_dir)
    sub = store.get(subscription_id)
    if sub is None:
        return WakeDeliveryResult(
            DELIVERY_FAILED,
            f"MCP Events subscription {subscription_id} no longer exists",
        )
    if sub.is_expired():
        return WakeDeliveryResult(
            DELIVERY_FAILED,
            f"MCP Events subscription {subscription_id} expired at {sub.refresh_before}",
        )
    allow_private = (
        settings.mcp_events_allow_private_callbacks
        if allow_private_callbacks is None
        else allow_private_callbacks
    )
    active_keys = sub.active_secrets()
    for event in batch.events:
        body = json.dumps(
            _event_payload(sub, event),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        timestamp = int(time.time())
        try:
            signature = sign_standard_webhook(
                webhook_id=event.event_id,
                timestamp=timestamp,
                body=body,
                secrets_list=active_keys,
            )
            status, _ = _post_pinned_webhook(
                url=sub.callback_url,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "webhook-id": event.event_id,
                    "webhook-timestamp": str(timestamp),
                    "webhook-signature": signature,
                    "X-MCP-Subscription-Id": sub.subscription_id,
                },
                allow_private_callbacks=allow_private,
            )
        except McpEventsError as exc:
            reason = (exc.data or {}).get("reason")
            if reason == "dns_error":
                return WakeDeliveryResult(
                    DELIVERY_UNKNOWN,
                    f"MCP Events callback DNS error (retryable): {exc.message}",
                )
            return WakeDeliveryResult(
                DELIVERY_FAILED, f"MCP Events callback rejected: {exc.message}"
            )
        except (OSError, TimeoutError, http.client.HTTPException) as exc:
            return WakeDeliveryResult(
                DELIVERY_UNKNOWN,
                f"MCP Events webhook transport error (will retry with same eventId): {redact_text(exc)}",
            )
        if status in {410, 413}:
            return WakeDeliveryResult(
                DELIVERY_FAILED,
                f"MCP Events callback returned non-retryable HTTP {status}",
            )
        if not 200 <= status < 300:
            return WakeDeliveryResult(
                DELIVERY_UNKNOWN,
                f"MCP Events callback returned HTTP {status} (retryable)",
            )
    return WakeDeliveryResult(
        DELIVERY_DELIVERED,
        f"MCP Events callback accepted {len(batch.events)} event(s) for {sub.subscription_id} "
        "(HTTP 2xx; client turn execution is asynchronous)",
    )


# JSON-RPC dispatcher & HTTP server -------------------------------------------


class McpEventsHandler:
    """Stateless JSON-RPC handler for MCP Events over Streamable HTTP."""

    def __init__(
        self,
        settings: Settings,
        *,
        workspace_cwd: Path | None = None,
        allow_private_callbacks: bool | None = None,
        start_monitor_fn=None,
        cancel_monitor_fn=None,
    ) -> None:
        self.settings = settings
        self.store = SubscriptionStore(settings.mcp_events_dir)
        self.workspace_cwd = (workspace_cwd or Path.cwd()).resolve()
        self.allow_private_callbacks = (
            settings.mcp_events_allow_private_callbacks
            if allow_private_callbacks is None
            else allow_private_callbacks
        )
        self._start_monitor_fn = start_monitor_fn
        self._cancel_monitor_fn = cancel_monitor_fn

    def _compute_expiration(self, ttl_ms: Any) -> tuple[str | None, str]:
        now = utc_now()
        if ttl_ms is None:
            # Explicit null requests no expiration; Temporal monitor still needs a bounded deadline.
            return None, (now + timedelta(days=30)).isoformat().replace("+00:00", "Z")
        if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or ttl_ms <= 0:
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE, "ttlMs must be a positive integer or null"
            )
        bounded = max(MIN_SUBSCRIPTION_TTL_MS, min(ttl_ms, MAX_SUBSCRIPTION_TTL_MS))
        expires_at = (now + timedelta(milliseconds=bounded)).isoformat().replace(
            "+00:00", "Z"
        )
        return expires_at, expires_at

    async def handle_request(
        self, payload: dict[str, Any], *, principal: str = "default"
    ) -> dict[str, Any]:
        req_id = payload.get("id")
        method = payload.get("method")
        if "params" in payload and payload["params"] is not None:
            params = payload["params"]
        else:
            params = {}
        if not isinstance(params, dict):
            return _jsonrpc_error(
                req_id, INVALID_PARAMS_ERROR_CODE, "params must be an object"
            )
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"events": {}},
                    "serverInfo": {"name": APP_NAME, "version": __version__},
                }
            elif method == "server/discover":
                result = {
                    "resultType": "complete",
                    "supportedVersions": [MCP_2_0_PROTOCOL_VERSION],
                    "capabilities": {"events": {}},
                }
            elif method == "ping":
                result = {}
            elif method == "events/list":
                result = {"events": event_catalog()}
            elif method == "events/subscribe":
                result = await self._subscribe(params, principal=principal)
            elif method == "events/unsubscribe":
                result = await self._unsubscribe(params, principal=principal)
            else:
                return _jsonrpc_error(
                    req_id, METHOD_NOT_FOUND_ERROR_CODE, f"unknown method: {method}"
                )
        except McpEventsError as exc:
            return _jsonrpc_error(req_id, exc.code, exc.message, exc.data)
        except ValueError as exc:
            return _jsonrpc_error(req_id, INVALID_PARAMS_ERROR_CODE, str(exc))
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    async def _subscribe(
        self, params: dict[str, Any], *, principal: str
    ) -> dict[str, Any]:
        event_name = params.get("name")
        if not isinstance(event_name, str) or event_name not in _EVENT_NAMES:
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE, f"unsupported event name: {event_name!r}"
            )
        if "arguments" in params and params["arguments"] is not None:
            arguments = params["arguments"]
        else:
            arguments = {}
        if not isinstance(arguments, dict):
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE, "arguments must be a JSON object"
            )
        delivery = params.get("delivery")
        if not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE,
                "delivery.mode must be 'webhook'",
            )
        callback_url = delivery.get("url")
        secret = delivery.get("secret")
        if not isinstance(callback_url, str) or not isinstance(secret, str):
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE,
                "delivery.url and delivery.secret are required",
            )
        decode_webhook_secret(secret)
        resolve_and_validate_callback(
            callback_url, allow_private_callbacks=self.allow_private_callbacks
        )

        if "ttlMs" in params:
            refresh_before, monitor_deadline = self._compute_expiration(params["ttlMs"])
        else:
            refresh_before, monitor_deadline = self._compute_expiration(
                DEFAULT_SUBSCRIPTION_TTL_MS
            )

        sub_id = make_subscription_id(
            principal=principal,
            callback_url=callback_url.strip(),
            event_name=event_name,
            arguments=arguments,
        )
        existing = self.store.get(sub_id)
        generation = (
            existing.generation
            if existing is not None
            else self.store.next_generation(sub_id)
        )
        spec = build_monitor_spec_for_event(
            event_name=event_name,
            arguments=arguments,
            subscription_id=sub_id,
            workspace_cwd=self.workspace_cwd,
            deadline_at=monitor_deadline,
            generation=generation,
        )

        if not self.store.is_callback_verified(principal, callback_url.strip(), secret):
            await asyncio.to_thread(
                verify_callback_endpoint,
                callback_url=callback_url.strip(),
                secret=secret,
                subscription_id=sub_id,
                allow_private_callbacks=self.allow_private_callbacks,
            )
            self.store.mark_callback_verified(principal, callback_url.strip(), secret)

        now_iso = utc_now().isoformat().replace("+00:00", "Z")
        previous_secret = existing.previous_secret if existing else None
        secret_rotated_at = existing.secret_rotated_at if existing else None
        if existing is not None and existing.secret != secret:
            previous_secret = existing.secret
            secret_rotated_at = time.time()

        sub = EventSubscription(
            subscription_id=sub_id,
            principal=principal,
            event_name=event_name,
            arguments=arguments,
            callback_url=callback_url.strip(),
            secret=secret,
            refresh_before=refresh_before,
            monitor_id=spec.monitor_id,
            thread_id=spec.thread_id,
            created_at=existing.created_at if existing else now_iso,
            updated_at=now_iso,
            previous_secret=previous_secret,
            secret_rotated_at=secret_rotated_at,
            cursor=None,
            generation=generation,
        )
        self.store.upsert(sub)
        try:
            if self._start_monitor_fn is not None:
                await self._start_monitor_fn(spec, self.settings)
            else:
                from .adapters.json_exec import preflight_json_adapter
                from .models import ObserveRequest
                from .service import connect_temporal, start_monitor

                if spec.adapter_type == "json":
                    await asyncio.to_thread(
                        preflight_json_adapter,
                        ObserveRequest(spec=spec, attempt=0, cursor={}),
                        self.settings,
                    )
                client = await connect_temporal(self.settings)
                await start_monitor(client, spec, self.settings)
        except Exception:
            if existing is None:
                self.store.delete(sub_id)
            else:
                self.store.upsert(existing)
            raise

        return {
            "id": sub.subscription_id,
            "refreshBefore": sub.refresh_before,
            "cursor": None,
            "truncated": False,
        }

    async def _unsubscribe(
        self, params: dict[str, Any], *, principal: str
    ) -> dict[str, Any]:
        event_name = params.get("name")
        arguments = params.get("arguments") or {}
        delivery = params.get("delivery") or {}
        callback_url = delivery.get("url") if isinstance(delivery, dict) else None
        if (
            not isinstance(event_name, str)
            or not isinstance(arguments, dict)
            or not isinstance(callback_url, str)
        ):
            raise McpEventsError(
                INVALID_PARAMS_ERROR_CODE,
                "name, arguments, and delivery.url are required for events/unsubscribe",
            )
        sub_id = make_subscription_id(
            principal=principal,
            callback_url=callback_url.strip(),
            event_name=event_name,
            arguments=arguments,
        )
        removed = self.store.delete(sub_id)
        if removed is not None:
            try:
                if self._cancel_monitor_fn is not None:
                    await self._cancel_monitor_fn(removed.monitor_id, self.settings)
                else:
                    from .service import connect_temporal, signal_monitor

                    client = await connect_temporal(self.settings)
                    await signal_monitor(client, removed.monitor_id, "cancel")
            except Exception:
                # Unsubscribe is idempotent; subscription is already deleted so
                # no further webhook deliveries can occur even if monitor closed.
                pass
        return {}


def _jsonrpc_error(
    req_id: Any, code: int, message: str, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def serve_mcp_events_http(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    auth_token: str | None = None,
    allow_private_callbacks: bool = False,
    workspace_cwd: Path | None = None,
) -> None:
    """Run the Streamable HTTP MCP Events server."""
    expected_token = (auth_token or os.environ.get("ROOSTER_EVENTS_AUTH_TOKEN") or "").strip()
    if host not in {"127.0.0.1", "localhost", "::1"} and not expected_token:
        raise RuntimeError(
            "refusing to bind MCP Events server to non-loopback address without "
            "ROOSTER_EVENTS_AUTH_TOKEN"
        )
    handler_core = McpEventsHandler(
        settings,
        workspace_cwd=workspace_cwd,
        allow_private_callbacks=allow_private_callbacks,
    )

    class _RequestHandler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.request.settimeout(10)

        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_POST(self) -> None:
            if self.path not in {"/", "/mcp"}:
                self._send_json(404, {"error": "not found"})
                return
            principal = "default"
            if expected_token:
                auth_header = self.headers.get("Authorization", "")
                if not auth_header.startswith("Bearer ") or not hmac.compare_digest(
                    auth_header[len("Bearer ") :], expected_token
                ):
                    self._send_json(
                        401,
                        _jsonrpc_error(None, UNAUTHORIZED_ERROR_CODE, "unauthorized"),
                    )
                    return
                principal = hashlib.sha256(expected_token.encode("utf-8")).hexdigest()[:16]
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(
                    400,
                    _jsonrpc_error(
                        None, INVALID_PARAMS_ERROR_CODE, "invalid Content-Length header"
                    ),
                )
                return
            if length <= 0 or length > MAX_HTTP_REQUEST_BYTES:
                self._send_json(
                    400,
                    _jsonrpc_error(
                        None, INVALID_PARAMS_ERROR_CODE, "invalid request body size"
                    ),
                )
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(
                    400,
                    _jsonrpc_error(None, -32700, "invalid JSON"),
                )
                return
            if not isinstance(payload, dict):
                self._send_json(
                    400,
                    _jsonrpc_error(None, -32600, "JSON-RPC payload must be an object"),
                )
                return
            if "id" not in payload:
                # JSON-RPC notification (e.g. notifications/initialized)
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            response = asyncio.run(
                handler_core.handle_request(payload, principal=principal)
            )
            self._send_json(200, response)

    server = ThreadingHTTPServer((host, port), _RequestHandler)
    try:
        server.serve_forever()
    finally:
        server.server_close()
