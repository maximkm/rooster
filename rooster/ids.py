"""Stable identifiers and safe validation helpers."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any

THREAD_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}")
SUBJECT_ID_PATTERN = re.compile(r"[^\x00-\x1f\x7f]{1,512}")
# Claude Code sessions share the dispatcher keyspace with Codex tasks; the
# prefix selects the wake transport and cannot collide with a Codex UUID.
CLAUDE_THREAD_PREFIX = "claude-"
ANTIGRAVITY_THREAD_PREFIX = "agy-"
MCP_EVENT_THREAD_PREFIX = "mcpevt-"
_SAFE_SUB_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{3,96}")


def validate_thread_id(thread_id: str) -> str:
    if not isinstance(thread_id, str) or not THREAD_ID_PATTERN.fullmatch(thread_id):
        raise ValueError("thread_id must be an 8-128 character Codex task identifier")
    return thread_id


def validate_claude_session_id(session_id: str) -> str:
    try:
        parsed = uuid.UUID(session_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("Claude Code session id must be a UUID") from exc
    if str(parsed) != session_id:
        raise ValueError("Claude Code session id must be a canonical lowercase UUID")
    return session_id


def claude_thread_id(session_id: str) -> str:
    return CLAUDE_THREAD_PREFIX + validate_claude_session_id(session_id)


def claude_session_id(thread_id: str) -> str | None:
    """Return the Claude Code session behind a thread id, or None for Codex."""
    if not thread_id.startswith(CLAUDE_THREAD_PREFIX):
        return None
    return validate_claude_session_id(thread_id[len(CLAUDE_THREAD_PREFIX) :])


ANTIGRAVITY_CONVERSATION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,123}")


def validate_antigravity_conversation_id(conversation_id: str) -> str:
    if not isinstance(
        conversation_id, str
    ) or not ANTIGRAVITY_CONVERSATION_PATTERN.fullmatch(conversation_id):
        raise ValueError(
            "Antigravity conversation id must be an 8-124 character identifier"
        )
    return conversation_id


def antigravity_thread_id(conversation_id: str) -> str:
    return ANTIGRAVITY_THREAD_PREFIX + validate_antigravity_conversation_id(
        conversation_id
    )


def antigravity_conversation_id(thread_id: str) -> str | None:
    """Return the Antigravity conversation id behind a thread id, or None."""
    if not thread_id.startswith(ANTIGRAVITY_THREAD_PREFIX):
        return None
    raw = thread_id[len(ANTIGRAVITY_THREAD_PREFIX) :]
    if not ANTIGRAVITY_CONVERSATION_PATTERN.fullmatch(raw):
        return None
    return raw


def mcp_event_thread_id(subscription_id: str) -> str:
    if not isinstance(subscription_id, str) or not _SAFE_SUB_ID_PATTERN.fullmatch(
        subscription_id
    ):
        raise ValueError("invalid MCP Events subscription id")
    return MCP_EVENT_THREAD_PREFIX + subscription_id


def mcp_event_subscription_id(thread_id: str) -> str | None:
    """Return the MCP Events subscription id behind a thread id, or None."""
    if not thread_id.startswith(MCP_EVENT_THREAD_PREFIX):
        return None
    raw = thread_id[len(MCP_EVENT_THREAD_PREFIX) :]
    if not _SAFE_SUB_ID_PATTERN.fullmatch(raw):
        return None
    return raw


def validate_subject_id(subject_id: str) -> str:
    if not isinstance(subject_id, str) or subject_id != subject_id.strip():
        raise ValueError("subject_id must be non-empty and have no edge whitespace")
    if not SUBJECT_ID_PATTERN.fullmatch(subject_id):
        raise ValueError("subject_id must be 1-512 printable characters")
    return subject_id


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def make_monitor_id(
    *,
    thread_id: str,
    adapter_type: str,
    adapter_name: str,
    subject_id: str,
    generation: int,
) -> str:
    canonical = canonical_json(
        {
            "thread_id": validate_thread_id(thread_id),
            "adapter_type": adapter_type,
            "adapter_name": adapter_name,
            "subject_id": validate_subject_id(subject_id),
            "generation": generation,
        }
    )
    return f"monitor:v1:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:32]}"


def dispatcher_workflow_id(thread_id: str) -> str:
    return f"wake:v1:{validate_thread_id(thread_id)}"


def event_id(monitor_id: str, sequence: int, kind: str) -> str:
    return f"event:v1:{monitor_id.rsplit(':', 1)[-1]}:{sequence}:{kind.lower()}"
