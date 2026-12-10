"""Make adapter evidence useful to a woken agent instead of a raw JSON dump.

Adapters may return arbitrary nested JSON. Two projections keep it bounded and
readable: `compact_evidence` (stored, when the original exceeds the evidence
limit) keeps scalar leaves under dotted paths, and `render_evidence` (the wake
line) shows a few `key=value` pairs. Both drop content-addressed noise such as
SHA-256 digests, which is opaque to a model and expensive in tokens.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

# Content digests (sha256, md5, git object ids) carry no meaning for a model.
_DIGEST = re.compile(r"(?:sha\d*:)?[0-9a-fA-F]{32,}")
_MAX_VALUE_CHARS = 120
_MAX_LIST_SCALARS = 5


def _is_noise(value: object) -> bool:
    return isinstance(value, str) and (
        not value.strip() or _DIGEST.fullmatch(value) is not None
    )


def _leaves(
    value: Any, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], Any]]:
    """Scalar leaves in document order; lists of objects become a count."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, (*path, str(key)))
    elif isinstance(value, list):
        if all(not isinstance(item, (dict, list)) for item in value):
            kept = [item for item in value if not _is_noise(item)]
            if kept:
                shown = ", ".join(str(item) for item in kept[:_MAX_LIST_SCALARS])
                more = len(kept) - _MAX_LIST_SCALARS
                yield path, shown + (f", +{more}" if more > 0 else "")
        else:
            yield path, f"{len(value)} items"
    elif value is not None and not _is_noise(value):
        yield path, value


def _scalar(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= _MAX_VALUE_CHARS else text[: _MAX_VALUE_CHARS - 1] + "…"


def _set_path(target: dict[str, Any], path: tuple[str, ...], leaf: Any) -> None:
    for key in path[:-1]:
        nested = target.get(key)
        if not isinstance(nested, dict):
            nested = target[key] = {}
        target = nested
    target[path[-1] if path else "value"] = leaf


def compact_evidence(value: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Keep oversized evidence's scalar leaves (same nesting) within `max_bytes`."""
    original = len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
    result: dict[str, Any] = {"_compacted_from_bytes": original}
    for path, leaf in _leaves(value):
        candidate = json.loads(json.dumps(result))
        _set_path(candidate, path, _scalar(leaf) if isinstance(leaf, str) else leaf)
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) > max_bytes:
            break
        result = candidate
    return result


def render_evidence(value: dict[str, Any], limit: int) -> str:
    """One `k=v · k=v` line with the most specific unique key for each leaf."""
    if not value:
        return ""
    if value.get("truncated") is True and "preview" in value:
        # Pre-compaction storage kept a byte prefix that cannot be parsed back.
        size = value.get("original_bytes")
        detail = f"{size / 1024:.1f} KB" if isinstance(size, int) else "large"
        return f"evidence omitted ({detail}; see get_monitor)"
    leaves = [
        (path, leaf)
        for path, leaf in _leaves(value)
        if path != ("_compacted_from_bytes",)
    ]
    labels = [path[-1] if path else "value" for path, _ in leaves]
    for index, (path, _) in enumerate(leaves):
        # Disambiguate repeated leaf names with their nearest parent.
        if labels.count(labels[index]) > 1 and len(path) > 1:
            labels[index] = ".".join(path[-2:])
    parts: list[str] = []
    used = 0
    for label, (_, leaf) in zip(labels, leaves):
        part = f"{label}={_scalar(leaf)}"
        if used + len(part) + 3 > limit:
            if not parts:
                parts.append(part[: max(0, limit - 1)] + "…")
            else:
                parts.append("…")
            break
        parts.append(part)
        used += len(part) + 3
    return " · ".join(parts)
