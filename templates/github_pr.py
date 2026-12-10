#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): watch a GitHub PR for reviews, comments, checks, or merge/close via `gh`."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

MAX_LABEL_CHARS = 160
MAX_LIST_ITEMS = 50
MAX_TAIL_ITEMS = 30
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CHECK_FAIL_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}
CHECK_CANCEL_CONCLUSIONS = {"CANCELLED", "STALE"}
CHECK_PASS_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}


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
    pr_number = config.get("pr_number")
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        fail("config.pr_number must be a positive integer")
    for flag in ("watch_merge_or_close", "watch_reviews", "watch_comments", "watch_checks"):
        value = config.get(flag)
        if value is not None and not isinstance(value, bool):
            fail(f"config.{flag} must be a boolean")
    if not any(
        config.get(flag, default)
        for flag, default in (
            ("watch_merge_or_close", True),
            ("watch_reviews", True),
            ("watch_comments", True),
            ("watch_checks", False),
        )
    ):
        fail("at least one watch_* flag must be true")
    ignore_authors = config.get("ignore_authors", [])
    if not isinstance(ignore_authors, list) or len(ignore_authors) > MAX_LIST_ITEMS or not all(
        isinstance(a, str) and a.strip() for a in ignore_authors
    ):
        fail(f"config.ignore_authors must be a list of at most {MAX_LIST_ITEMS} non-empty strings")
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
    configured = os.environ.get("GH_BIN")
    if configured:
        return configured
    for candidate in ("gh", "/opt/homebrew/bin/gh", "/usr/local/bin/gh"):
        found = shutil.which(candidate)
        if found:
            return found
    fail("gh CLI is not installed or not in PATH")
    raise AssertionError("unreachable")


def _fetch_pr(repo: str, pr_number: int, timeout_sec: float) -> dict:
    result = subprocess.run(
        [
            _gh_bin(),
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "state,url,title,mergeStateStatus,comments,reviews,statusCheckRollup",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout_sec,
        check=False,
        shell=False,
    )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()[-400:]
        fail(f"gh pr view failed ({result.returncode}): {err}")
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        fail("gh pr view returned invalid JSON")
    if not isinstance(data, dict):
        fail("gh pr view payload must be a JSON object")
    return data


def _author_login(item: dict) -> str:
    author = item.get("author")
    if isinstance(author, dict) and isinstance(author.get("login"), str):
        return author["login"].strip()
    return "unknown"


def _evaluate_checks(rollup: object) -> tuple[str | None, str]:
    if not isinstance(rollup, list) or not rollup:
        return None, "no checks reported"
    pending = 0
    failed_names: list[str] = []
    cancelled_names: list[str] = []
    for check in rollup:
        if not isinstance(check, dict):
            continue
        status = str(check.get("status") or check.get("state") or "").upper()
        conclusion = str(check.get("conclusion") or check.get("state") or "").upper()
        name = str(check.get("name") or check.get("context") or "check")
        if status in {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"} or not conclusion:
            pending += 1
        elif conclusion in CHECK_FAIL_CONCLUSIONS:
            failed_names.append(name)
        elif conclusion in CHECK_CANCEL_CONCLUSIONS:
            cancelled_names.append(name)
        elif conclusion not in CHECK_PASS_CONCLUSIONS:
            pending += 1
    if failed_names:
        return "failed", f"checks failed: {', '.join(failed_names[:5])}"
    if cancelled_names and pending == 0:
        return "cancelled", f"checks cancelled: {', '.join(cancelled_names[:5])}"
    if pending == 0:
        return "succeeded", f"all {len(rollup)} checks passed"
    return None, f"{pending} check(s) still pending"


def _new_items_after_tail(
    items: list[object], prev_tail: list[object], prev_count: int
) -> list[dict]:
    tail_set = {str(x) for x in prev_tail if x}
    last_idx = -1
    for idx, item in enumerate(items):
        if isinstance(item, dict) and str(item.get("id", "")) in tail_set:
            last_idx = idx
    if last_idx >= 0:
        sliced = items[last_idx + 1 :]
    elif isinstance(prev_count, int) and 0 <= prev_count <= len(items):
        sliced = items[prev_count:]
    else:
        sliced = []
    return [item for item in sliced if isinstance(item, dict)]


def main() -> None:
    request = read_request()
    config = validate_config(request.get("config"))
    repo = config["repo"].strip()
    pr_number = config["pr_number"]
    prefix = f"{config['label']}: " if config.get("label") else f"{repo}#{pr_number}: "
    if request.get("phase") == "validate":
        output(
            {
                "status": "pending",
                "summary": f"GitHub PR adapter configuration is valid for {repo}#{pr_number}.",
            }
        )
        return

    pr = _fetch_pr(repo, pr_number, float(config.get("timeout_sec", 12)))
    state = str(pr.get("state") or "UNKNOWN").upper()
    pr_url = pr.get("url") if isinstance(pr.get("url"), str) else f"https://github.com/{repo}/pull/{pr_number}"

    comments = pr.get("comments") if isinstance(pr.get("comments"), list) else []
    reviews = pr.get("reviews") if isinstance(pr.get("reviews"), list) else []
    seen_comments = [
        str(c.get("id")) for c in comments if isinstance(c, dict) and c.get("id")
    ][-MAX_TAIL_ITEMS:]
    seen_reviews = [
        str(r.get("id")) for r in reviews if isinstance(r, dict) and r.get("id")
    ][-MAX_TAIL_ITEMS:]
    next_cursor = {
        "initialized": True,
        "baseline_comment_count": len(comments),
        "baseline_review_count": len(reviews),
        "seen_comment_tail": seen_comments,
        "seen_review_tail": seen_reviews,
    }

    if config.get("watch_merge_or_close", True):
        if state == "MERGED":
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": f"{prefix}PR merged.",
                    "evidence": {"repo": repo, "pr_number": pr_number, "event": "merged", "state": state},
                    "cursor": next_cursor,
                    "source_url": pr_url,
                }
            )
            return
        if state == "CLOSED":
            output(
                {
                    "status": "terminal",
                    "outcome": "cancelled",
                    "summary": f"{prefix}PR closed without merge.",
                    "evidence": {"repo": repo, "pr_number": pr_number, "event": "closed", "state": state},
                    "cursor": next_cursor,
                    "source_url": pr_url,
                }
            )
            return

    if config.get("watch_checks", False):
        check_outcome, check_detail = _evaluate_checks(pr.get("statusCheckRollup"))
        if check_outcome is not None:
            output(
                {
                    "status": "terminal",
                    "outcome": check_outcome,
                    "summary": f"{prefix}{check_detail}.",
                    "evidence": {"repo": repo, "pr_number": pr_number, "event": "checks", "detail": check_detail},
                    "cursor": next_cursor,
                    "source_url": pr_url,
                }
            )
            return

    cursor = request.get("cursor") if isinstance(request.get("cursor"), dict) else {}
    if not cursor.get("initialized"):
        output(
            {
                "status": "pending",
                "summary": f"{prefix}baseline recorded (state={state}, reviews={len(reviews)}, comments={len(comments)}).",
                "evidence": {"repo": repo, "pr_number": pr_number, "state": state},
                "cursor": next_cursor,
                "source_url": pr_url,
            }
        )
        return

    ignore_authors = {a.strip().casefold() for a in config.get("ignore_authors", [])}

    if config.get("watch_reviews", True):
        new_reviews = _new_items_after_tail(
            reviews,
            cursor.get("seen_review_tail", []),
            cursor.get("baseline_review_count", 0),
        )
        for review in new_reviews:
            rid = str(review.get("id", ""))
            if not rid:
                continue
            author = _author_login(review)
            if author.casefold() in ignore_authors:
                continue
            review_state = str(review.get("state") or "REVIEWED").upper()
            excerpt = re.sub(r"\s+", " ", str(review.get("body") or "")).strip()[:200]
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": (
                        f"{prefix}new review ({review_state}) by {author}: {excerpt}"
                        if excerpt
                        else f"{prefix}new review ({review_state}) by {author}."
                    )[:1800],
                    "evidence": {
                        "repo": repo,
                        "pr_number": pr_number,
                        "event": f"review_{review_state.lower()}",
                        "author": author,
                        "review_id": rid,
                    },
                    "cursor": next_cursor,
                    "source_url": pr_url,
                }
            )
            return

    if config.get("watch_comments", True):
        new_comments = _new_items_after_tail(
            comments,
            cursor.get("seen_comment_tail", []),
            cursor.get("baseline_comment_count", 0),
        )
        for comment in new_comments:
            cid = str(comment.get("id", ""))
            if not cid:
                continue
            author = _author_login(comment)
            if author.casefold() in ignore_authors:
                continue
            excerpt = re.sub(r"\s+", " ", str(comment.get("body") or "")).strip()[:240]
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": f"{prefix}new comment by {author}: {excerpt}"[:1800],
                    "evidence": {
                        "repo": repo,
                        "pr_number": pr_number,
                        "event": "comment",
                        "author": author,
                        "comment_id": cid,
                        "excerpt": excerpt,
                    },
                    "cursor": next_cursor,
                    "source_url": pr_url,
                }
            )
            return

    output(
        {
            "status": "pending",
            "summary": f"{prefix}PR still {state} (reviews={len(reviews)}, comments={len(comments)}).",
            "evidence": {"repo": repo, "pr_number": pr_number, "state": state},
            "cursor": next_cursor,
            "source_url": pr_url,
        }
    )


if __name__ == "__main__":
    main()
