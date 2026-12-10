"""Canonical YQL lifecycle classification and trusted-proxy validation."""

from __future__ import annotations

import os
import re
from collections.abc import Collection
from enum import Enum

TERMINAL_YQL_STATES = frozenset({"completed", "failed", "aborted"})


class YqlState(str, Enum):
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


def classify_yql_state(raw_state: object) -> YqlState:
    """Map Query Tracker states to canonical monitor observation states."""
    normalized = str(raw_state or "").strip().lower()
    if normalized in {"pending", "running", "draft", "completing"}:
        return YqlState.PENDING
    if normalized == "completed":
        return YqlState.SUCCEEDED
    if normalized == "failed":
        return YqlState.FAILED
    if normalized == "aborted":
        return YqlState.CANCELLED
    return YqlState.UNKNOWN


def default_yql_proxy() -> str:
    """Return the configured default YTsaurus proxy, or empty string if unset."""
    return (os.environ.get("ROOSTER_YQL_DEFAULT_PROXY") or "").strip()


def allowed_yql_proxies() -> list[str]:
    """Read explicitly allowlisted YTsaurus proxies from environment."""
    raw = (
        os.environ.get("ROOSTER_YQL_ALLOWED_PROXIES")
        or os.environ.get("MCP_YT_ALLOWED_PROXIES")
        or ""
    )
    items = [item.strip() for item in raw.split(",") if item.strip()]
    default = default_yql_proxy()
    if default and default not in items:
        items.append(default)
    return items


def allowed_yql_proxy_suffixes() -> tuple[str, ...]:
    """Read optional trusted proxy domain suffixes from ROOSTER_YQL_ALLOWED_PROXY_SUFFIXES."""
    raw = os.environ.get("ROOSTER_YQL_ALLOWED_PROXY_SUFFIXES") or ""
    return tuple(
        item.strip().lower() for item in raw.split(",") if item.strip().startswith(".")
    )


def validate_yql_proxy(proxy: str, explicit_allowed: Collection[str] = ()) -> str:
    """Fail closed before passing a token-bearing YT CLI an arbitrary host."""
    if not isinstance(proxy, str) or not proxy or proxy != proxy.strip():
        raise ValueError("proxy must be a trusted hostname without edge whitespace")
    normalized = proxy.lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", normalized):
        raise ValueError(
            "proxy must not contain a scheme, port, path, or control characters"
        )
    allowed = {item.strip().lower() for item in explicit_allowed if item.strip()}
    suffixes = allowed_yql_proxy_suffixes()
    if normalized not in allowed and not any(
        normalized.endswith(suffix) for suffix in suffixes
    ):
        raise ValueError(
            "untrusted YT proxy; add it to ROOSTER_YQL_ALLOWED_PROXIES "
            "(or ROOSTER_YQL_ALLOWED_PROXY_SUFFIXES)"
        )
    return normalized
