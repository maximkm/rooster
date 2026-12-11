#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): watch a Kubernetes Job or Pod via `kubectl`."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

MAX_OUTPUT_BYTES = 1024 * 1024
MAX_LABEL_CHARS = 160
K8S_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
KINDS = {"job", "pod"}
ANOMALY_REASONS = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError"}


def fail(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def read_request() -> dict:
    try:
        request = json.load(sys.stdin)
    except json.JSONDecodeError:
        fail("stdin must contain one JSON object")
    if not isinstance(request, dict) or request.get("protocol") != "codex-monitor/v1":
        fail("unsupported protocol")
    return request


def validate_config(config: object) -> dict:
    if not isinstance(config, dict):
        fail("config must be an object")
    kind = config.get("kind", "job")
    if not isinstance(kind, str) or kind.lower() not in KINDS:
        fail(f"config.kind must be one of {sorted(KINDS)}")
    name = config.get("name")
    if not isinstance(name, str) or not (1 <= len(name.strip()) <= 253) or not K8S_NAME_RE.fullmatch(name.strip()):
        fail("config.name must be a valid Kubernetes resource name")
    namespace = config.get("namespace", "default")
    if (
        not isinstance(namespace, str)
        or not (1 <= len(namespace.strip()) <= 63)
        or not K8S_NAME_RE.fullmatch(namespace.strip())
    ):
        fail("config.namespace must be a valid Kubernetes namespace name")
    context = config.get("context")
    if context is not None and (
        not isinstance(context, str)
        or not context.strip()
        or len(context) > 200
        or context.strip().startswith("-")
        or any(ord(char) < 32 or ord(char) == 127 for char in context)
    ):
        fail("config.context must be a safe non-empty string")
    wait_ready = config.get("wait_ready", False)
    if not isinstance(wait_ready, bool):
        fail("config.wait_ready must be a boolean")
    timeout = config.get("timeout_sec", 12)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 15:
        fail("config.timeout_sec must be between 1 and 15")
    label = config.get("label")
    if label is not None and (
        not isinstance(label, str)
        or not label.strip()
        or len(label) > MAX_LABEL_CHARS
        or any(ord(char) < 32 or ord(char) == 127 for char in label)
    ):
        fail(f"config.label must be a safe string of at most {MAX_LABEL_CHARS} chars")
    return config


def output(payload: dict) -> None:
    if isinstance(payload.get("summary"), str) and len(payload["summary"]) > 1800:
        payload["summary"] = payload["summary"][:1800]
    payload["protocol"] = "codex-monitor/v1"
    json.dump(payload, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")


def _kubectl_bin() -> str:
    raw = os.environ.get("KUBECTL_BIN") or "kubectl"
    resolved = shutil.which(raw) if "/" not in raw else raw
    if not resolved or not os.path.isfile(resolved):
        fail(f"kubectl CLI not found: {raw}")
    return resolved


def _get_resource(kind: str, name: str, namespace: str, context: str | None, timeout_sec: float) -> dict:
    args = [_kubectl_bin(), "get", kind, name, "-n", namespace, "-o", "json"]
    if context:
        args.extend(["--context", context])
    try:
        result = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_sec,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        fail(f"kubectl command failed: {exc}")
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()[:500]
        fail(f"kubectl exited {result.returncode}: {err}")
    if len(result.stdout) > MAX_OUTPUT_BYTES:
        fail("kubectl output exceeded 1 MiB")
    try:
        doc = json.loads(result.stdout)
    except json.JSONDecodeError:
        fail("kubectl returned malformed JSON")
    if not isinstance(doc, dict):
        fail("kubectl returned non-object JSON")
    return doc


def _classify_job(doc: dict, prefix: str, name: str, namespace: str) -> dict:
    status = doc.get("status") if isinstance(doc.get("status"), dict) else {}
    conditions = status.get("conditions") if isinstance(status.get("conditions"), list) else []
    evidence = {
        "kind": "job",
        "name": name,
        "namespace": namespace,
        "active": status.get("active", 0),
        "succeeded": status.get("succeeded", 0),
        "failed": status.get("failed", 0),
    }
    for cond in conditions:
        if not isinstance(cond, dict) or str(cond.get("status")).lower() != "true":
            continue
        ctype = str(cond.get("type") or "")
        if ctype == "Complete":
            return {
                "status": "terminal",
                "outcome": "succeeded",
                "summary": f"{prefix}Kubernetes Job completed ({evidence['succeeded']} succeeded).",
                "evidence": evidence,
            }
        if ctype == "Failed":
            reason = str(cond.get("reason") or "Failed")
            evidence["reason"] = reason
            return {
                "status": "terminal",
                "outcome": "failed",
                "summary": f"{prefix}Kubernetes Job failed ({reason}).",
                "evidence": evidence,
            }
    return {
        "status": "pending",
        "summary": f"{prefix}Job still running (active={evidence['active']}, succeeded={evidence['succeeded']}, failed={evidence['failed']}).",
        "evidence": evidence,
    }


def _classify_pod(doc: dict, prefix: str, name: str, namespace: str, wait_ready: bool) -> dict:
    status = doc.get("status") if isinstance(doc.get("status"), dict) else {}
    phase = str(status.get("phase") or "Unknown")
    evidence: dict[str, object] = {
        "kind": "pod",
        "name": name,
        "namespace": namespace,
        "phase": phase,
    }
    # Detect container and init-container crash/image pull anomalies early.
    all_statuses = list(status.get("initContainerStatuses") or []) + list(
        status.get("containerStatuses") or []
    )
    for cs in all_statuses:
        if not isinstance(cs, dict):
            continue
        waiting = (cs.get("state") or {}).get("waiting")
        if isinstance(waiting, dict):
            reason = str(waiting.get("reason") or "")
            if reason in ANOMALY_REASONS:
                evidence["reason"] = reason
                evidence["container"] = str(cs.get("name") or "")
                return {
                    "status": "terminal",
                    "outcome": "anomaly",
                    "summary": f"{prefix}Pod container {evidence['container']!r} entered {reason}.",
                    "evidence": evidence,
                }
    if phase == "Succeeded":
        return {
            "status": "terminal",
            "outcome": "succeeded",
            "summary": f"{prefix}Pod succeeded.",
            "evidence": evidence,
        }
    if phase == "Failed":
        return {
            "status": "terminal",
            "outcome": "failed",
            "summary": f"{prefix}Pod failed.",
            "evidence": evidence,
        }
    if wait_ready:
        for cond in status.get("conditions") or []:
            if (
                isinstance(cond, dict)
                and cond.get("type") == "Ready"
                and str(cond.get("status")).lower() == "true"
            ):
                return {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": f"{prefix}Pod is Ready (phase={phase}).",
                    "evidence": evidence,
                }
    return {
        "status": "pending",
        "summary": f"{prefix}Pod phase is {phase}.",
        "evidence": evidence,
    }


def main() -> None:
    request = read_request()
    config = validate_config(request.get("config"))
    kind = config.get("kind", "job").lower()
    name = config["name"].strip()
    namespace = config.get("namespace", "default").strip()
    context = config.get("context").strip() if isinstance(config.get("context"), str) else None
    prefix = f"{config['label']}: " if config.get("label") else f"{namespace}/{kind}/{name}: "

    if request.get("phase") == "validate":
        output({"status": "pending", "summary": f"Kubernetes {kind} adapter config is valid for {namespace}/{name}."})
        return

    doc = _get_resource(kind, name, namespace, context, float(config.get("timeout_sec", 12)))
    if kind == "job":
        output(_classify_job(doc, prefix, name, namespace))
    else:
        output(_classify_pod(doc, prefix, name, namespace, bool(config.get("wait_ready", False))))


if __name__ == "__main__":
    main()
