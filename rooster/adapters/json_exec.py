"""Allowlisted executable adapter using one bounded JSON document per invocation."""

from __future__ import annotations

import json
import os
import sys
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


BUILTIN_WATCH_TEMPLATES: dict[str, tuple[str, tuple[str, ...]]] = {
    "http-json": ("http_json.py", ("ROOSTER_HTTP_ALLOW_PRIVATE",)),
    "log-regex": ("log_regex.py", ()),
    "jira-issue": (
        "jira_issue.py",
        (
            "JIRA_URL",
            "JIRA_PERSONAL_TOKEN",
            "JIRA_PERSONAL_TOKEN_COMMAND",
            "ROOSTER_JIRA_ALLOWED_HOSTS",
            "REQUESTS_CA_BUNDLE",
            "SSL_CERT_FILE",
        ),
    ),
    "file-change": ("file_change.py", ()),
    "github-pr": (
        "github_pr.py",
        ("GH_BIN", "GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR"),
    ),
    "github-actions": (
        "github_actions.py",
        ("GH_BIN", "GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR"),
    ),
    "process-exit": ("process_exit.py", ()),
    "endpoint-ready": ("endpoint_ready.py", ("ROOSTER_HTTP_ALLOW_PRIVATE",)),
    "git-ref": ("git_ref.py", ("GIT_BIN", "SSH_AUTH_SOCK")),
    "k8s-job": ("k8s_job.py", ("KUBECTL_BIN", "KUBECONFIG")),
}


def _resolve_builtin_watch_adapter(
    adapter_name: str, workspace_cwd: Path
) -> tuple[list[str], Path, tuple[str, ...]] | None:
    meta = BUILTIN_WATCH_TEMPLATES.get(adapter_name)
    if meta is None:
        return None
    filename, env_vars = meta
    from ..install import source_project_dir

    candidates = (
        source_project_dir() / "templates" / filename,
        Path(__file__).resolve().parents[1] / "_templates" / filename,
    )
    candidate = next((p.resolve() for p in candidates if p.is_file()), None)
    if candidate is None:
        return None
    resolved_cwd = workspace_cwd.resolve(strict=True)
    if not resolved_cwd.is_dir():
        raise ValueError(f"workspace_cwd is not an existing directory: {workspace_cwd}")
    return [sys.executable, str(candidate)], resolved_cwd, env_vars


def _invoke(
    request: ObserveRequest,
    *,
    phase: str,
    settings: Settings,
    allow_builtin_fallback: bool = False,
) -> Observation:
    registry = AdapterRegistry(settings.registry_file)
    argv: list[str]
    env_vars: tuple[str, ...]
    adapter_label = request.spec.adapter_name
    entry = None
    if settings.registry_file.exists():
        try:
            entries = registry.read()
        except (OSError, ValueError) as exc:
            raise AdapterSecurityError(redact_text(exc)) from exc
        entry = entries.get(request.spec.adapter_name)

    if entry is not None:
        # Registered adapter: integrity (sha256) and workspace root checks are
        # strictly fail-closed and NEVER fall back.
        try:
            executable, workspace_cwd = entry.verify(Path(request.spec.workspace_cwd))
        except (OSError, ValueError) as exc:
            raise AdapterSecurityError(redact_text(exc)) from exc
        argv = [str(executable)]
        env_vars = entry.env_vars
        adapter_label = entry.name
    elif allow_builtin_fallback:
        try:
            fallback = _resolve_builtin_watch_adapter(
                request.spec.adapter_name, Path(request.spec.workspace_cwd)
            )
        except (OSError, ValueError) as fb_exc:
            raise AdapterSecurityError(redact_text(fb_exc)) from fb_exc
        if fallback is None:
            raise AdapterSecurityError(
                f"adapter {request.spec.adapter_name!r} is not registered"
            )
        argv, workspace_cwd, env_vars = fallback
    else:
        if not settings.registry_file.exists():
            raise AdapterSecurityError(
                f"adapter registry is missing: {settings.registry_file}"
            )
        raise AdapterSecurityError(
            f"adapter {request.spec.adapter_name!r} is not registered"
        )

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
        argv,
        input_bytes=json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(
            "utf-8"
        ),
        cwd=settings.adapter_runtime_dir,
        env=_adapter_env(env_vars),
        timeout_sec=MAX_ADAPTER_RUNTIME_SEC,
    )
    if result.timed_out:
        raise AdapterError(
            f"adapter {adapter_label!r} exceeded {MAX_ADAPTER_RUNTIME_SEC}s"
        )
    if result.output_exceeded:
        raise AdapterError(
            f"adapter {adapter_label!r} exceeded the 64 KiB output limit"
        )
    if result.returncode != 0:
        detail = redact_text(
            result.stderr.decode("utf-8", errors="replace"), limit=2000
        )
        raise AdapterError(
            f"adapter {adapter_label!r} exited {result.returncode}: {detail}"
        )
    try:
        decoded = result.stdout.decode("utf-8")
        response = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError(
            f"adapter {adapter_label!r} returned invalid UTF-8 JSON"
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


def preflight_json_adapter(
    request: ObserveRequest,
    settings: Settings,
    *,
    allow_builtin_fallback: bool = False,
) -> Observation:
    return _invoke(
        request,
        phase="validate",
        settings=settings,
        allow_builtin_fallback=allow_builtin_fallback,
    )


def observe_json_adapter(
    request: ObserveRequest,
    settings: Settings,
    *,
    allow_builtin_fallback: bool = False,
) -> Observation:
    return _invoke(
        request,
        phase="observe",
        settings=settings,
        allow_builtin_fallback=allow_builtin_fallback,
    )
