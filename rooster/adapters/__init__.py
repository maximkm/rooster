"""Observation adapters with a narrow canonical output contract."""

from __future__ import annotations

from ..models import OBSERVATION_DEGRADED, Observation, ObserveRequest
from ..redaction import redact_text
from ..settings import Settings
from .json_exec import (
    AdapterError,
    AdapterSecurityError,
    observe_json_adapter,
    preflight_json_adapter,
)
from .yql import observe_yql


def observe(request: ObserveRequest, settings: Settings) -> Observation:
    """Run one observation; the single dispatch shared by Temporal and `watch`.

    A security invariant becomes a DEGRADED observation (retrying cannot fix
    it); any other failure raises AdapterError for the caller's retry policy.
    """
    try:
        if request.spec.adapter_type == "yql":
            return observe_yql(request, settings)
        if request.spec.adapter_type == "json":
            return observe_json_adapter(request, settings)
        raise AdapterSecurityError(
            f"unknown adapter type {request.spec.adapter_type!r}"
        )
    except AdapterSecurityError as exc:
        return Observation(
            status=OBSERVATION_DEGRADED,
            summary=f"Monitor adapter security invariant failed: {redact_text(exc)}",
            evidence={"error_type": "AdapterSecurityError"},
            cursor=request.cursor,
        )
    except AdapterError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise AdapterError(redact_text(exc, limit=2000)) from exc


__all__ = [
    "AdapterError",
    "AdapterSecurityError",
    "observe",
    "observe_json_adapter",
    "observe_yql",
    "preflight_json_adapter",
]
