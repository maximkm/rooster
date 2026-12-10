"""Wake event markers: the delivery and deduplication identity in agent history.

A marker names one event as ``[rooster:<monitor8>.<seq>]``: the first eight hex
digits of the monitor hash and the event sequence. That is unique within one
task's history (where markers are compared) and costs a handful of tokens,
unlike the full ``event:v1:<32 hex>:<seq>:<kind>`` id it is derived from.
Earlier spellings stay recognised so a retried pre-change event is never
delivered twice.
"""

from __future__ import annotations

import re

_EVENT_ID = re.compile(r"event:v1:([0-9a-f]{8})[0-9a-f]*:(\d+):[a-z_]+")
MARKER_PATTERN = re.compile(
    r"\[rooster:([^\]\s]+)\]|\[(?:rooster|codex-monitor)-event:([^\]\s]+)\]"
)


def event_ref(event_id: str) -> str:
    """Short, history-unique reference of a full event id."""
    match = _EVENT_ID.fullmatch(event_id)
    return f"{match.group(1)}.{match.group(2)}" if match else event_id


def event_marker(event_id: str) -> str:
    return f"[rooster:{event_ref(event_id)}]"


def marked_event_refs(text: str) -> set[str]:
    return {short or event_ref(full) for short, full in MARKER_PATTERN.findall(text)}


def contains_event(text: str, event_ids: set[str]) -> set[str]:
    """Event ids from `event_ids` whose marker (any spelling) occurs in text."""
    refs = marked_event_refs(text)
    return {event_id for event_id in event_ids if event_ref(event_id) in refs}
