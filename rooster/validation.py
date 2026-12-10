"""Deterministic input limits and secret-resistant configuration checks."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

MIN_POLL_INTERVAL_SEC = 5
MAX_POLL_INTERVAL_SEC = 3600
DEFAULT_POLL_INTERVAL_SEC = 30
DEFAULT_DEADLINE = timedelta(days=7)
MAX_DEADLINE = timedelta(days=30)
MAX_CONFIG_BYTES = 16 * 1024
MAX_EVIDENCE_BYTES = 8 * 1024
MAX_CAPTURE_BYTES = 64 * 1024
MAX_ACTIVE_MONITORS = 100
MAX_ACTIVE_MONITORS_PER_THREAD = 20
MAX_ADAPTER_RUNTIME_SEC = 20

SECRET_KEY_PATTERN = re.compile(
    r"(?:^|[_-])(token|secret|password|passwd|api[_-]?key|authorization|cookie)(?:$|[_-])",
    re.IGNORECASE,
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_poll_interval(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("poll_interval_sec must be an integer")
    if not MIN_POLL_INTERVAL_SEC <= value <= MAX_POLL_INTERVAL_SEC:
        raise ValueError(
            f"poll_interval_sec must be between {MIN_POLL_INTERVAL_SEC} and {MAX_POLL_INTERVAL_SEC}"
        )
    return value


def normalize_deadline(deadline_at: str | None, *, now: datetime | None = None) -> str:
    reference = now or utc_now()
    if deadline_at is None:
        value = reference + DEFAULT_DEADLINE
    else:
        try:
            value = datetime.fromisoformat(deadline_at.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise ValueError("deadline_at must be an RFC 3339 timestamp") from exc
        if value.tzinfo is None:
            raise ValueError("deadline_at must include a timezone")
        value = value.astimezone(timezone.utc)
    if value <= reference:
        raise ValueError("deadline_at must be in the future")
    if value > reference + MAX_DEADLINE:
        raise ValueError("deadline_at cannot be more than 30 days in the future")
    return value.isoformat().replace("+00:00", "Z")


def _walk_config(value: Any, location: str = "config") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{location} keys must be strings")
            if SECRET_KEY_PATTERN.search(key):
                raise ValueError(
                    f"{location}.{key} looks secret-bearing; use an allowlisted env reference"
                )
            _walk_config(item, f"{location}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _walk_config(item, f"{location}[{index}]")
    elif value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            parsed = urlsplit(value)
            if parsed.username is not None or parsed.password is not None:
                raise ValueError(f"{location} URL must not contain inline credentials")
    else:
        raise ValueError(f"{location} contains unsupported type {type(value).__name__}")


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValueError("config must be a JSON object")
    _walk_config(config)
    encoded = json.dumps(config, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(encoded) > MAX_CONFIG_BYTES:
        raise ValueError(f"config exceeds {MAX_CONFIG_BYTES} bytes")
    return config


def bounded_evidence(value: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"value": str(value)[:1000], "truncated": True}
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(encoded) <= MAX_EVIDENCE_BYTES:
        return value
    # A byte prefix of JSON is unparseable noise for the woken agent; keep the
    # scalar facts instead.
    from .evidence import compact_evidence

    return compact_evidence(value, MAX_EVIDENCE_BYTES)
