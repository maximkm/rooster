"""Conservative redaction for operational errors and logs."""

from __future__ import annotations

import re
from typing import Any

REDACTION_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]+"),
    re.compile(r"""(?i)(["']?authorization["']?\s*[:=]\s*["']?)([^\s,;"']+)"""),
    re.compile(
        r"""(?i)(["']?(?:token|secret|password|api[_-]?key)["']?\s*[:=]\s*["']?)([^\s,;"']+)"""
    ),
)


def redact_text(value: object, *, limit: int = 4000) -> str:
    text = str(value)
    for pattern in REDACTION_PATTERNS:
        text = pattern.sub(r"\1[REDACTED]", text)
    if len(text) > limit:
        return f"{text[:limit]}…[truncated {len(text) - limit} chars]"
    return text


def redact_data(value: Any, *, depth: int = 0) -> Any:
    """Redact all strings crossing an untrusted adapter boundary."""
    if depth > 20:
        return "[TRUNCATED DEPTH]"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            redact_text(key, limit=200): redact_data(item, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_data(item, depth=depth + 1) for item in value]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return redact_text(value)
