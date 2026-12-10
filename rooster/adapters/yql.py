"""One bounded YQL Query Tracker observation through the trusted YT CLI."""

from __future__ import annotations

import json
import os
import re

from ..models import (
    OBSERVATION_CANCELLED,
    OBSERVATION_FAILED,
    OBSERVATION_PENDING,
    OBSERVATION_SUCCEEDED,
    Observation,
    ObserveRequest,
)
from ..process import run_capped_process
from ..redaction import redact_text
from ..settings import Settings
from ..validation import bounded_evidence
from ..yql_contract import (
    YqlState,
    allowed_yql_proxies,
    classify_yql_state,
    default_yql_proxy,
    validate_yql_proxy,
)

QUERY_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
YQL_TO_OBSERVATION = {
    YqlState.PENDING: OBSERVATION_PENDING,
    YqlState.SUCCEEDED: OBSERVATION_SUCCEEDED,
    YqlState.FAILED: OBSERVATION_FAILED,
    YqlState.CANCELLED: OBSERVATION_CANCELLED,
}


def _yql_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        env[key] = ""
    return env


def _error_summary(value: object) -> str:
    if isinstance(value, dict):
        message = value.get("message")
        if isinstance(message, str) and message.strip():
            return redact_text(message, limit=2000)
    return redact_text(value, limit=2000)


def observe_yql(request: ObserveRequest, settings: Settings) -> Observation:
    query_id = request.spec.subject_id
    if not QUERY_ID_PATTERN.fullmatch(query_id):
        raise ValueError("query_id contains unsupported characters")
    proxy = validate_yql_proxy(
        str(request.spec.config.get("proxy") or default_yql_proxy()),
        allowed_yql_proxies(),
    )
    settings.adapter_runtime_dir.mkdir(parents=True, exist_ok=True)
    result = run_capped_process(
        [
            settings.yt_bin,
            "get-query",
            query_id,
            "--proxy",
            proxy,
            "--attribute",
            "state",
            "--attribute",
            "start_time",
            "--attribute",
            "finish_time",
            "--attribute",
            "error",
            "--format",
            "<encode_utf8=%false>json",
        ],
        cwd=settings.adapter_runtime_dir,
        env=_yql_env(),
        timeout_sec=20,
    )
    if result.timed_out:
        raise RuntimeError("YT get-query timed out after 20s")
    if result.output_exceeded:
        raise RuntimeError("YT get-query exceeded the 64 KiB output limit")
    if result.returncode != 0:
        raise RuntimeError(
            f"YT get-query exited {result.returncode}: "
            f"{redact_text(result.stderr.decode('utf-8', errors='replace'), limit=2000)}"
        )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("YT get-query returned malformed JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("YT get-query returned a non-object payload")
    raw_state = str(data.get("state") or "unknown").strip().lower()
    classified = classify_yql_state(raw_state)
    if classified is YqlState.UNKNOWN:
        raise RuntimeError(f"YT get-query returned unknown state {raw_state!r}")
    status = YQL_TO_OBSERVATION[classified]
    summary = f"YQL query {query_id} is {raw_state}."
    evidence = {
        "query_id": query_id,
        "raw_state": raw_state,
        "start_time": data.get("start_time"),
        "finish_time": data.get("finish_time"),
    }
    if status == OBSERVATION_FAILED and data.get("error") is not None:
        evidence["error"] = _error_summary(data["error"])
        summary = f"YQL query {query_id} failed: {evidence['error']}"
    cluster = proxy.split(".", 1)[0]
    ui_template = (os.environ.get("ROOSTER_YQL_UI_URL_TEMPLATE") or "").strip()
    source_url: str | None = None
    if ui_template:
        try:
            source_url = ui_template.format(
                cluster=cluster, query_id=query_id, proxy=proxy
            )
        except (KeyError, ValueError, IndexError):
            source_url = None
    return Observation(
        status=status,
        summary=summary,
        evidence=bounded_evidence(evidence),
        cursor={},
        source_url=source_url,
        raw_state=raw_state,
    )
