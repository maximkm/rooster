#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): watch a GitHub Actions workflow run via `gh`."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

MAX_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_LABEL_CHARS = 160
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SUCCESS_CONCLUSIONS = {"success", "neutral", "skipped"}
CANCEL_CONCLUSIONS = {"cancelled", "stale"}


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
    repo = config.get("repo")
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo.strip()):
        fail("config.repo must be in owner/name format")
    owner, name = repo.strip().split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        fail("config.repo owner and name cannot be '.' or '..'")
    run_id = config.get("run_id")
    if run_id is not None and (
        isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0
    ):
        fail("config.run_id must be a positive integer")
    for field in ("branch", "workflow"):
        value = config.get(field)
        if value is not None and (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 200
            or value.strip().startswith("-")
        ):
            fail(f"config.{field} must be a safe non-empty string")
    if run_id is None and not config.get("branch") and not config.get("workflow"):
        fail("at least one of config.run_id, config.branch, or config.workflow is required")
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
    payload["protocol"] = "codex-monitor/v1"
    json.dump(payload, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")


def _gh_bin() -> str:
    raw = os.environ.get("GH_BIN") or "gh"
    resolved = shutil.which(raw) if "/" not in raw else raw
    if not resolved or not os.path.isfile(resolved):
        fail(f"gh CLI not found: {raw}")
    return resolved


def _run_gh(args: list[str], timeout_sec: float) -> object:
    try:
        result = subprocess.run(
            [_gh_bin(), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_sec,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        fail(f"gh command failed: {exc}")
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()[:500]
        fail(f"gh exited {result.returncode}: {err}")
    if len(result.stdout) > MAX_OUTPUT_BYTES:
        fail("gh output exceeded 2 MiB")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        fail("gh returned malformed JSON")


def _failed_jobs(run: dict) -> list[str]:
    jobs = run.get("jobs")
    if not isinstance(jobs, list):
        return []
    failed: list[str] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        if str(job.get("conclusion") or "").lower() in {"failure", "timed_out", "action_required"}:
            name = str(job.get("name") or "unnamed-job").strip()
            steps = job.get("steps")
            failed_step = None
            if isinstance(steps, list):
                for step in steps:
                    if isinstance(step, dict) and str(step.get("conclusion") or "").lower() == "failure":
                        failed_step = str(step.get("name") or "").strip()
                        break
            failed.append(f"{name} ({failed_step})" if failed_step else name)
    return failed[:10]


def main() -> None:
    request = read_request()
    config = validate_config(request.get("config"))
    repo = config["repo"].strip()
    timeout_sec = float(config.get("timeout_sec", 12))
    prefix = f"{config['label']}: " if config.get("label") else f"{repo}: "

    if request.get("phase") == "validate":
        output({"status": "pending", "summary": f"GitHub Actions adapter config is valid for {repo}."})
        return

    cursor = request.get("cursor") if isinstance(request.get("cursor"), dict) else {}
    run_id = config.get("run_id") or cursor.get("run_id")

    if run_id is None:
        list_args = [
            "run", "list", "--repo", repo, "--limit", "1",
            "--json", "databaseId,status,conclusion,workflowName,headBranch,url",
        ]
        if config.get("branch"):
            list_args.extend(["--branch", config["branch"].strip()])
        if config.get("workflow"):
            list_args.extend(["--workflow", config["workflow"].strip()])
        runs = _run_gh(list_args, timeout_sec)
        if not isinstance(runs, list) or not runs or not isinstance(runs[0], dict):
            output({
                "status": "pending",
                "summary": f"{prefix}no matching workflow run found yet.",
                "cursor": {},
            })
            return
        run_id = runs[0].get("databaseId")
        if not isinstance(run_id, int):
            fail("gh run list did not return an integer databaseId")

    run = _run_gh(
        [
            "run", "view", str(run_id), "--repo", repo,
            "--json", "databaseId,status,conclusion,workflowName,headBranch,url,jobs",
        ],
        timeout_sec,
    )
    if not isinstance(run, dict):
        fail("gh run view returned unexpected payload")

    status = str(run.get("status") or "unknown").lower()
    conclusion = str(run.get("conclusion") or "").lower()
    wf_name = str(run.get("workflowName") or "workflow").strip()
    branch = str(run.get("headBranch") or "").strip()
    url = run.get("url") if isinstance(run.get("url"), str) else f"https://github.com/{repo}/actions/runs/{run_id}"
    next_cursor = {"run_id": int(run_id)}
    evidence: dict[str, object] = {
        "repo": repo,
        "run_id": int(run_id),
        "workflow": wf_name,
        "branch": branch,
        "status": status,
        "conclusion": conclusion or None,
    }

    if status != "completed":
        output({
            "status": "pending",
            "summary": f"{prefix}{wf_name} #{run_id} is {status}.",
            "evidence": evidence,
            "cursor": next_cursor,
            "source_url": url,
        })
        return

    if conclusion in SUCCESS_CONCLUSIONS:
        outcome = "succeeded"
    elif conclusion in CANCEL_CONCLUSIONS:
        outcome = "cancelled"
    else:
        outcome = "failed"
        failed_jobs = _failed_jobs(run)
        if failed_jobs:
            evidence["failed_jobs"] = failed_jobs

    detail = f" (failed: {', '.join(evidence['failed_jobs'])})" if "failed_jobs" in evidence else ""
    output({
        "status": "terminal",
        "outcome": outcome,
        "summary": f"{prefix}{wf_name} #{run_id} completed with {conclusion or outcome}{detail}.",
        "evidence": evidence,
        "cursor": next_cursor,
        "source_url": url,
    })


if __name__ == "__main__":
    main()
