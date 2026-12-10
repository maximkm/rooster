#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): watch a Jira issue for comments, status or assignee changes."""

from __future__ import annotations

import json
import os
import re
import shlex
import ssl
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_LABEL_CHARS = 160
MAX_LIST_ITEMS = 50
MAX_RECENT_COMMENTS = 30
MAX_PATTERN_CHARS = 512
ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,31}-\d{1,10}$")
ALLOWED_TOKEN_BINARIES = {"/usr/bin/security"}
ALLOWED_AUTH_ENVS = {"JIRA_PERSONAL_TOKEN"}
ALLOWED_AUTH_CMD_ENVS = {"JIRA_PERSONAL_TOKEN_COMMAND"}
ALLOWED_CA_ENVS = {"REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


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


def _validate_str_list(config: dict, field: str) -> list[str]:
    raw = config.get(field, [])
    if not isinstance(raw, list) or len(raw) > MAX_LIST_ITEMS:
        fail(f"config.{field} must be a list of at most {MAX_LIST_ITEMS} strings")
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or len(item) > 200:
            fail(f"config.{field} entries must be non-empty strings")
        result.append(item.strip())
    return result


def validate_config(config: object) -> dict:
    if not isinstance(config, dict):
        fail("config must be an object")
    issue_key = config.get("issue_key")
    if not isinstance(issue_key, str) or not ISSUE_KEY_RE.fullmatch(issue_key.strip()):
        fail("config.issue_key must look like PROJECT-123")
    base_url = config.get("base_url")
    if base_url is not None:
        if not isinstance(base_url, str) or not base_url.strip():
            fail("config.base_url must be a non-empty string when provided")
        parsed = urlsplit(base_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            fail("config.base_url must be an absolute http(s) URL")
        if parsed.username is not None or parsed.password is not None:
            fail("config.base_url must not contain credentials")
    for flag in (
        "watch_comments",
        "watch_status",
        "watch_assignee",
        "any_status_change",
        "bypass_proxy",
    ):
        value = config.get(flag)
        if value is not None and not isinstance(value, bool):
            fail(f"config.{flag} must be a boolean")
    watch_comments = config.get("watch_comments", True)
    watch_status = config.get("watch_status", True)
    watch_assignee = config.get("watch_assignee", False)
    if not (watch_comments or watch_status or watch_assignee):
        fail("at least one of watch_comments, watch_status, or watch_assignee must be true")
    for list_field in (
        "target_statuses",
        "failure_statuses",
        "cancel_statuses",
        "ignore_authors",
        "authors",
    ):
        _validate_str_list(config, list_field)
    comment_pattern = config.get("comment_pattern")
    if comment_pattern is not None:
        if (
            not isinstance(comment_pattern, str)
            or not comment_pattern
            or len(comment_pattern) > MAX_PATTERN_CHARS
        ):
            fail(f"config.comment_pattern must be a non-empty regex <= {MAX_PATTERN_CHARS} chars")
        try:
            re.compile(comment_pattern)
        except re.error as exc:
            fail(f"config.comment_pattern is invalid regex: {exc}")
    for env_field, allowed in (
        ("auth_env", ALLOWED_AUTH_ENVS),
        ("auth_command_env", ALLOWED_AUTH_CMD_ENVS),
        ("ca_bundle_env", ALLOWED_CA_ENVS),
    ):
        val = config.get(env_field)
        if val is not None and (not isinstance(val, str) or val not in allowed):
            fail(f"config.{env_field} must be one of {sorted(allowed)}")
    timeout = config.get("timeout_sec", 10)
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


def _resolve_base_url(config: dict) -> str:
    raw = config.get("base_url") or os.environ.get("JIRA_URL")
    if not raw or not isinstance(raw, str) or not raw.strip():
        fail("Jira base URL is required via config.base_url or JIRA_URL environment variable")
    parsed = urlsplit(raw.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        fail("Jira base URL must be an absolute http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        fail("Jira base URL must not contain credentials")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def _resolve_token(config: dict) -> str | None:
    auth_env = config.get("auth_env", "JIRA_PERSONAL_TOKEN")
    token = os.environ.get(auth_env)
    if token and token.strip():
        return token.strip()
    cmd_env = config.get("auth_command_env", "JIRA_PERSONAL_TOKEN_COMMAND")
    command_str = os.environ.get(cmd_env)
    if not command_str or not command_str.strip():
        return None
    try:
        argv = shlex.split(command_str)
    except ValueError as exc:
        fail(f"{cmd_env} is not valid shell syntax: {exc}")
    if not argv or argv[0] not in ALLOWED_TOKEN_BINARIES:
        fail(f"{cmd_env} executable is not allowlisted")
    try:
        result = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        fail(f"{cmd_env} execution failed: {exc}")
    if result.returncode != 0:
        fail(f"{cmd_env} failed with exit code {result.returncode}")
    secret = result.stdout.decode("utf-8", errors="replace").strip()
    if not secret:
        fail(f"{cmd_env} returned an empty token")
    return secret


def _ssl_context(config: dict) -> ssl.SSLContext:
    ca_env = config.get("ca_bundle_env", "REQUESTS_CA_BUNDLE")
    ca_path = os.environ.get(ca_env) or os.environ.get("SSL_CERT_FILE")
    if ca_path:
        resolved = Path(ca_path).expanduser()
        if not resolved.is_file():
            fail(f"CA bundle file does not exist: {resolved}")
        return ssl.create_default_context(cafile=str(resolved))
    return ssl.create_default_context()


def _author_identifiers(author: object) -> set[str]:
    if not isinstance(author, dict):
        return set()
    values = set()
    for field in ("name", "displayName", "emailAddress", "accountId", "key"):
        val = author.get(field)
        if isinstance(val, str) and val.strip():
            values.add(val.strip().casefold())
    return values


def _author_display(author: object) -> str:
    if not isinstance(author, dict):
        return "unknown"
    for field in ("displayName", "name", "emailAddress", "accountId"):
        val = author.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "unknown"


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ARG002
        fail(f"refusing to follow HTTP {code} redirect for Jira API request")


def _allowed_token_hosts() -> set[str]:
    hosts: set[str] = set()
    env_url = (os.environ.get("JIRA_URL") or "").strip()
    if env_url:
        parsed = urlsplit(env_url)
        if parsed.hostname:
            hosts.add(parsed.hostname.lower())
    raw_allowed = os.environ.get("ROOSTER_JIRA_ALLOWED_HOSTS", "")
    for item in raw_allowed.split(","):
        host = item.strip().lower()
        if host:
            hosts.add(host)
    return hosts


def _fetch_issue(base_url: str, issue_key: str, config: dict) -> dict:
    from urllib.request import HTTPSHandler

    api_url = f"{base_url}/rest/api/2/issue/{quote(issue_key, safe='')}?fields=status,assignee,summary,comment,resolution"
    parsed_api = urlsplit(api_url)
    host = (parsed_api.hostname or "").lower()
    headers = {
        "Accept": "application/json",
        "User-Agent": "rooster-adapter/v1",
    }
    token = _resolve_token(config)
    if token:
        if parsed_api.scheme != "https" and host not in LOOPBACK_HOSTS:
            fail("refusing to send Jira bearer token over plaintext non-loopback HTTP")
        allowed_hosts = _allowed_token_hosts()
        if host not in allowed_hosts and not (not allowed_hosts and host in LOOPBACK_HOSTS):
            fail(
                "refusing to send Jira bearer token to non-allowlisted host "
                f"{host!r}; set JIRA_URL or ROOSTER_JIRA_ALLOWED_HOSTS"
            )
        headers["Authorization"] = f"Bearer {token}"
    request = Request(api_url, headers=headers, method="GET")
    context = _ssl_context(config)
    handlers: list[object] = [_NoRedirectHandler(), HTTPSHandler(context=context)]
    if config.get("bypass_proxy", False):
        handlers.append(ProxyHandler({}))
    opener = build_opener(*handlers)
    with opener.open(request, timeout=float(config.get("timeout_sec", 10))) as response:
        body = response.read(MAX_BODY_BYTES + 1)
        if len(body) > MAX_BODY_BYTES:
            fail("Jira response exceeds 2 MiB")
    try:
        document = json.loads(body)
    except json.JSONDecodeError:
        fail("Jira response is not valid JSON")
    if not isinstance(document, dict) or not isinstance(document.get("fields"), dict):
        fail("Jira response does not contain issue fields")
    return document


def main() -> None:
    request = read_request()
    config = validate_config(request.get("config"))
    issue_key = config["issue_key"].strip()
    prefix = f"{config['label']}: " if config.get("label") else f"{issue_key}: "
    if request.get("phase") == "validate":
        output(
            {
                "status": "pending",
                "summary": f"Jira issue adapter configuration is valid for {issue_key}.",
            }
        )
        return

    base_url = _resolve_base_url(config)
    browse_url = f"{base_url}/browse/{issue_key}"
    document = _fetch_issue(base_url, issue_key, config)
    fields = document["fields"]

    status_obj = fields.get("status")
    status_name = (
        status_obj.get("name", "").strip() if isinstance(status_obj, dict) else ""
    ) or "unknown"
    assignee_name = _author_display(fields.get("assignee")) if fields.get("assignee") else "unassigned"

    comment_container = fields.get("comment")
    raw_comments = (
        comment_container.get("comments", [])
        if isinstance(comment_container, dict) and isinstance(comment_container.get("comments"), list)
        else []
    )
    all_comment_ids = [
        str(c.get("id")) for c in raw_comments if isinstance(c, dict) and c.get("id") is not None
    ]
    numeric_ids = [int(cid) for cid in all_comment_ids if cid.isdigit()]
    max_numeric_id = max(numeric_ids) if numeric_ids else None
    recent_comment_ids = all_comment_ids[-MAX_RECENT_COMMENTS:]

    cursor = request.get("cursor") if isinstance(request.get("cursor"), dict) else {}
    initialized = bool(cursor.get("initialized"))

    def _status_in(field_name: str) -> bool:
        targets = {s.casefold() for s in config.get(field_name, [])}
        return status_name.casefold() in targets

    next_cursor = {
        "initialized": True,
        "baseline_status": (cursor.get("baseline_status", status_name) if initialized else status_name)[:120],
        "baseline_assignee": (cursor.get("baseline_assignee", assignee_name) if initialized else assignee_name)[:120],
        "max_numeric_comment_id": max_numeric_id,
        "comment_count": len(raw_comments),
        "recent_comment_ids": recent_comment_ids,
    }

    # Explicit terminal status rules fire even on the first observation.
    if config.get("watch_status", True):
        if _status_in("failure_statuses"):
            output(
                {
                    "status": "terminal",
                    "outcome": "failed",
                    "summary": f"{prefix}Jira status is {status_name!r} (failed).",
                    "evidence": {"issue_key": issue_key, "event": "status", "status": status_name, "assignee": assignee_name},
                    "cursor": next_cursor,
                    "source_url": browse_url,
                }
            )
            return
        if _status_in("cancel_statuses"):
            output(
                {
                    "status": "terminal",
                    "outcome": "cancelled",
                    "summary": f"{prefix}Jira status is {status_name!r} (cancelled).",
                    "evidence": {"issue_key": issue_key, "event": "status", "status": status_name, "assignee": assignee_name},
                    "cursor": next_cursor,
                    "source_url": browse_url,
                }
            )
            return
        if _status_in("target_statuses"):
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": f"{prefix}Jira status reached {status_name!r}.",
                    "evidence": {"issue_key": issue_key, "event": "status", "status": status_name, "assignee": assignee_name},
                    "cursor": next_cursor,
                    "source_url": browse_url,
                }
            )
            return

    if not initialized:
        output(
            {
                "status": "pending",
                "summary": f"{prefix}baseline recorded (status={status_name!r}, comments={len(raw_comments)}).",
                "evidence": {"issue_key": issue_key, "status": status_name, "comments": len(raw_comments)},
                "cursor": next_cursor,
                "source_url": browse_url,
            }
        )
        return

    # Check for new comments since baseline without false positives on >200 historical comments.
    if config.get("watch_comments", True):
        prev_max_id = cursor.get("max_numeric_comment_id")
        prev_recent = set(cursor.get("recent_comment_ids", []))
        prev_count = cursor.get("comment_count", 0)
        ignore_authors = {a.casefold() for a in config.get("ignore_authors", [])}
        allowed_authors = {a.casefold() for a in config.get("authors", [])}
        compiled_pattern = (
            re.compile(config["comment_pattern"]) if config.get("comment_pattern") else None
        )
        # Only inspect comments strictly newer than previous max numeric ID or tail slice.
        candidate_comments = raw_comments
        if prev_max_id is None and prev_recent:
            last_idx = -1
            for idx, item in enumerate(raw_comments):
                if isinstance(item, dict) and str(item.get("id", "")) in prev_recent:
                    last_idx = idx
            if last_idx >= 0:
                candidate_comments = raw_comments[last_idx + 1 :]
            elif isinstance(prev_count, int) and prev_count <= len(raw_comments):
                candidate_comments = raw_comments[prev_count:]
        for comment in candidate_comments:
            if not isinstance(comment, dict):
                continue
            cid = str(comment.get("id", ""))
            if not cid or cid in prev_recent:
                continue
            if prev_max_id is not None and cid.isdigit() and int(cid) <= int(prev_max_id):
                continue
            author_ids = _author_identifiers(comment.get("author"))
            if ignore_authors and (author_ids & ignore_authors):
                continue
            if allowed_authors and not (author_ids & allowed_authors):
                continue
            body_text = comment.get("body") if isinstance(comment.get("body"), str) else ""
            if compiled_pattern and not compiled_pattern.search(body_text):
                continue
            author_label = _author_display(comment.get("author"))
            excerpt = re.sub(r"\s+", " ", body_text).strip()[:240]
            summary_text = f"{prefix}new Jira comment by {author_label}: {excerpt}"[:1800]
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": summary_text,
                    "evidence": {
                        "issue_key": issue_key,
                        "event": "comment",
                        "comment_id": cid,
                        "author": author_label,
                        "status": status_name,
                        "excerpt": excerpt,
                    },
                    "cursor": next_cursor,
                    "source_url": browse_url,
                }
            )
            return

    # Check for any status change from baseline.
    if config.get("watch_status", True) and config.get("any_status_change", False):
        baseline_status = cursor.get("baseline_status")
        if baseline_status and status_name.casefold() != str(baseline_status).casefold():
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": f"{prefix}Jira status changed {baseline_status!r} -> {status_name!r}.",
                    "evidence": {
                        "issue_key": issue_key,
                        "event": "status_changed",
                        "previous_status": baseline_status,
                        "status": status_name,
                        "assignee": assignee_name,
                    },
                    "cursor": next_cursor,
                    "source_url": browse_url,
                }
            )
            return

    # Check for assignee change from baseline.
    if config.get("watch_assignee", False):
        baseline_assignee = cursor.get("baseline_assignee")
        if baseline_assignee is not None and assignee_name.casefold() != str(baseline_assignee).casefold():
            output(
                {
                    "status": "terminal",
                    "outcome": "succeeded",
                    "summary": f"{prefix}Jira assignee changed {baseline_assignee!r} -> {assignee_name!r}.",
                    "evidence": {
                        "issue_key": issue_key,
                        "event": "assignee_changed",
                        "previous_assignee": baseline_assignee,
                        "assignee": assignee_name,
                        "status": status_name,
                    },
                    "cursor": next_cursor,
                    "source_url": browse_url,
                }
            )
            return

    output(
        {
            "status": "pending",
            "summary": f"{prefix}no matching Jira update (status={status_name!r}, comments={len(raw_comments)}).",
            "evidence": {"issue_key": issue_key, "status": status_name, "comments": len(raw_comments)},
            "cursor": next_cursor,
            "source_url": browse_url,
        }
    )


if __name__ == "__main__":
    main()
