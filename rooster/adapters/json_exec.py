"""Allowlisted executable adapter using one bounded JSON document per invocation."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .. import ADAPTER_PROTOCOL
from ..models import (
    OBSERVATION_ANOMALY,
    OBSERVATION_CANCELLED,
    OBSERVATION_FAILED,
    OBSERVATION_PENDING,
    OBSERVATION_SUCCEEDED,
    Observation,
    ObserveRequest,
)
from ..process import run_capped_process
from ..redaction import redact_data, redact_text
from ..settings import Settings
from ..validation import MAX_ADAPTER_RUNTIME_SEC, bounded_evidence
from .registry import AdapterRegistry


class AdapterError(RuntimeError):
    """A transient or malformed adapter execution."""


class AdapterSecurityError(AdapterError):
    """An allowlist, path, or executable integrity invariant failed."""


OUTCOME_TO_OBSERVATION = {
    "succeeded": OBSERVATION_SUCCEEDED,
    "failed": OBSERVATION_FAILED,
    "cancelled": OBSERVATION_CANCELLED,
    "anomaly": OBSERVATION_ANOMALY,
}


def _adapter_env(entry_env_vars: tuple[str, ...]) -> dict[str, str]:
    allowed_base = ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR")
    result = {key: os.environ[key] for key in allowed_base if key in os.environ}
    for name in entry_env_vars:
        if name in os.environ:
            result[name] = os.environ[name]
    return result


def _invoke(
    request: ObserveRequest,
    *,
    phase: str,
    settings: Settings,
) -> Observation:
    registry = AdapterRegistry(settings.registry_file)
    try:
        entry = registry.get(request.spec.adapter_name)
        executable, workspace_cwd = entry.verify(Path(request.spec.workspace_cwd))
    except (OSError, ValueError) as exc:
        raise AdapterSecurityError(redact_text(exc)) from exc

    payload = {
        "protocol": ADAPTER_PROTOCOL,
        "phase": phase,
        "monitor_id": request.spec.monitor_id,
        "subject_id": request.spec.subject_id,
        "attempt": request.attempt,
        "config": request.spec.config,
        "cursor": request.cursor,
        "workspace_cwd": str(workspace_cwd),
    }
    settings.ensure_runtime_dirs()
    result = run_capped_process(
        [str(executable)],
        input_bytes=json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(
            "utf-8"
        ),
        cwd=settings.adapter_runtime_dir,
        env=_adapter_env(entry.env_vars),
        timeout_sec=MAX_ADAPTER_RUNTIME_SEC,
    )
    if result.timed_out:
        raise AdapterError(
            f"adapter {entry.name!r} exceeded {MAX_ADAPTER_RUNTIME_SEC}s"
        )
    if result.output_exceeded:
        raise AdapterError(f"adapter {entry.name!r} exceeded the 64 KiB output limit")
    if result.returncode != 0:
        detail = redact_text(
            result.stderr.decode("utf-8", errors="replace"), limit=2000
        )
        raise AdapterError(
            f"adapter {entry.name!r} exited {result.returncode}: {detail}"
        )
    try:
        decoded = result.stdout.decode("utf-8")
        response = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError(
            f"adapter {entry.name!r} returned invalid UTF-8 JSON"
        ) from exc
    if not isinstance(response, dict):
        raise AdapterError("adapter response must be one JSON object")

    allowed_keys = {
        "protocol",
        "status",
        "outcome",
        "summary",
        "evidence",
        "cursor",
        "source_url",
    }
    unknown = sorted(set(response) - allowed_keys)
    if unknown:
        raise AdapterError(f"adapter response contains unknown fields: {unknown}")
    if response.get("protocol") != ADAPTER_PROTOCOL:
        raise AdapterError(f"adapter response protocol must be {ADAPTER_PROTOCOL}")
    status = response.get("status")
    if status not in {"pending", "terminal"}:
        raise AdapterError("adapter status must be pending or terminal")
    summary = response.get("summary")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 2000:
        raise AdapterError(
            "adapter summary must be a non-empty string of at most 2000 chars"
        )
    cursor = response.get("cursor", {})
    evidence = response.get("evidence", {})
    if not isinstance(cursor, dict) or not isinstance(evidence, dict):
        raise AdapterError("adapter cursor and evidence must be JSON objects")
    if len(json.dumps(cursor, ensure_ascii=False).encode("utf-8")) > 8192:
        raise AdapterError("adapter cursor exceeds 8 KiB")

    observation = OBSERVATION_PENDING
    if status == "terminal":
        outcome = response.get("outcome")
        if outcome not in OUTCOME_TO_OBSERVATION:
            raise AdapterError("terminal adapter response has an invalid outcome")
        observation = OUTCOME_TO_OBSERVATION[outcome]
    elif response.get("outcome") is not None:
        raise AdapterError("pending adapter response must not include outcome")
    source_url = response.get("source_url")
    if source_url is not None and (
        not isinstance(source_url, str) or len(source_url) > 2000
    ):
        raise AdapterError("source_url must be a string of at most 2000 chars")
    return Observation(
        status=observation,
        summary=redact_text(summary.strip(), limit=2000),
        evidence=bounded_evidence(redact_data(evidence)),
        cursor=cursor,
        source_url=redact_text(source_url, limit=2000)
        if source_url is not None
        else None,
    )


def preflight_json_adapter(request: ObserveRequest, settings: Settings) -> Observation:
    return _invoke(request, phase="validate", settings=settings)


def observe_json_adapter(request: ObserveRequest, settings: Settings) -> Observation:
    return _invoke(request, phase="observe", settings=settings)
