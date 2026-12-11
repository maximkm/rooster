"""Curated monitor presets and their deterministic configuration builders."""

from __future__ import annotations

from typing import Any

MAX_LABEL_CHARS = 160
MAX_STATUS_VALUES = 100
MAX_PATTERNS = 20
MAX_PATTERN_CHARS = 512

DEFAULT_PENDING_VALUES = ("pending", "queued", "running", "in_progress")
DEFAULT_SUCCESS_VALUES = ("completed", "succeeded", "success", "done")
DEFAULT_FAILED_VALUES = ("failed", "error")
DEFAULT_CANCELLED_VALUES = ("cancelled", "canceled", "aborted")


def monitor_preset_catalog() -> list[dict[str, Any]]:
    """Return a fresh, JSON-native catalog suitable for MCP discovery."""
    return [
        {
            "name": "github-actions",
            "tool": "create_github_actions_monitor",
            "use_when": "A GitHub Actions CI/CD workflow run should wake this task on completion, failure (with failed job/step names), or cancellation (via authenticated `gh` CLI).",
            "required": ["repo", "run_id or branch or workflow"],
            "defaults": {"poll_interval_sec": 30},
        },
        {
            "name": "github-pr",
            "tool": "create_github_pr_monitor",
            "use_when": "A GitHub Pull Request should wake this task on new reviews, comments, CI check completion, or merge/close (via local authenticated `gh` CLI).",
            "required": ["repo", "pr_number"],
            "defaults": {
                "watch_merge_or_close": True,
                "watch_reviews": True,
                "watch_comments": True,
                "watch_checks": False,
                "poll_interval_sec": 60,
            },
        },
        {
            "name": "jira-issue",
            "tool": "create_jira_monitor",
            "use_when": "A Jira ticket should wake this task on a new comment, status transition, or assignee change (using local allowlisted JIRA_URL / Keychain PAT env vars).",
            "required": ["issue_key"],
            "defaults": {
                "watch_comments": True,
                "watch_status": True,
                "watch_assignee": False,
                "any_status_change": False,
                "poll_interval_sec": 60,
            },
        },
        {
            "name": "process-exit",
            "tool": "create_process_monitor",
            "use_when": "A local background PID (build, training run, migration) should wake this task when it exits, with PID-reuse protection and optional exit_code_file / log_file tail.",
            "required": ["subject_id", "pid"],
            "defaults": {"poll_interval_sec": 15},
        },
        {
            "name": "endpoint-ready",
            "tool": "create_endpoint_monitor",
            "use_when": "A TCP port (e.g. localhost:5432) or HTTP(S) health URL should wake this task once it accepts connections or returns an expected status code.",
            "required": ["subject_id", "target"],
            "defaults": {"expected_status": [200], "poll_interval_sec": 15},
        },
        {
            "name": "git-ref",
            "tool": "create_git_monitor",
            "use_when": "A Git remote branch or tag should wake this task on a new commit, tag creation, or expected SHA (works with GitHub, GitLab, Bitbucket, or any Git remote via `git ls-remote`).",
            "required": ["ref"],
            "defaults": {"remote": "origin", "mode": "changed", "poll_interval_sec": 30},
        },
        {
            "name": "k8s-job",
            "tool": "create_k8s_monitor",
            "use_when": "A Kubernetes Job or Pod should wake this task on completion, failure, Ready condition, or CrashLoopBackOff/ImagePullBackOff anomaly (via local `kubectl`).",
            "required": ["name"],
            "defaults": {"kind": "job", "namespace": "default", "wait_ready": False, "poll_interval_sec": 30},
        },
        {
            "name": "local-log-regex",
            "tool": "create_log_monitor",
            "use_when": "A local UTF-8 log should wake this task after an explicit success, failure, cancellation, or anomaly regex matches.",
            "required": ["subject_id", "file", "at least one pattern list"],
            "defaults": {"poll_interval_sec": 30},
        },
        {
            "name": "file-change",
            "tool": "create_file_monitor",
            "use_when": "A local file or directory inside the workspace should wake this task when it appears, disappears, reaches a minimum size, or is modified.",
            "required": ["subject_id", "path"],
            "defaults": {"mode": "exists", "hash_content": True, "poll_interval_sec": 30},
        },
        {
            "name": "http-json-status",
            "tool": "create_http_json_monitor",
            "use_when": "A read-only HTTP endpoint exposes lifecycle state in one JSON field.",
            "required": ["subject_id", "url"],
            "defaults": {
                "status_path": "status",
                "pending_values": list(DEFAULT_PENDING_VALUES),
                "success_values": list(DEFAULT_SUCCESS_VALUES),
                "failed_values": list(DEFAULT_FAILED_VALUES),
                "cancelled_values": list(DEFAULT_CANCELLED_VALUES),
                "case_insensitive": True,
                "poll_interval_sec": 30,
            },
        },
        {
            "name": "yql-query",
            "tool": "create_yql_monitor",
            "use_when": "An existing YQL Query Tracker query should wake this task on completion, failure, abort, timeout, or sustained polling degradation.",
            "required": ["query_id"],
            "defaults": {"poll_interval_sec": 30},
        },
    ]


def _normalize_label(label: str | None, subject_id: str) -> str:
    selected = subject_id if label is None else label
    if not isinstance(selected, str) or not selected.strip():
        raise ValueError("label must be a non-empty string")
    selected = selected.strip()
    if len(selected) > MAX_LABEL_CHARS:
        raise ValueError(f"label must be at most {MAX_LABEL_CHARS} characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in selected):
        raise ValueError("label must not contain control characters")
    return selected


def _status_values(
    name: str, values: list[str] | None, defaults: tuple[str, ...]
) -> list[str]:
    selected = list(defaults) if values is None else list(values)
    if len(selected) > MAX_STATUS_VALUES or not all(
        isinstance(item, str) and item.strip() for item in selected
    ):
        raise ValueError(
            f"{name} must contain at most {MAX_STATUS_VALUES} non-empty strings"
        )
    return selected


def build_http_json_config(
    *,
    subject_id: str,
    url: str,
    status_path: str = "status",
    pending_values: list[str] | None = None,
    success_values: list[str] | None = None,
    failed_values: list[str] | None = None,
    cancelled_values: list[str] | None = None,
    anomaly_values: list[str] | None = None,
    case_insensitive: bool = True,
    timeout_sec: int = 10,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in HTTP JSON adapter config with safe common defaults."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url must be a non-empty string")
    if not isinstance(status_path, str) or not status_path.strip():
        raise ValueError("status_path must be a non-empty dotted path")
    if not isinstance(case_insensitive, bool):
        raise ValueError("case_insensitive must be a boolean")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int):
        raise ValueError("timeout_sec must be an integer")

    groups = {
        "pending_values": _status_values(
            "pending_values", pending_values, DEFAULT_PENDING_VALUES
        ),
        "success_values": _status_values(
            "success_values", success_values, DEFAULT_SUCCESS_VALUES
        ),
        "failed_values": _status_values(
            "failed_values", failed_values, DEFAULT_FAILED_VALUES
        ),
        "cancelled_values": _status_values(
            "cancelled_values", cancelled_values, DEFAULT_CANCELLED_VALUES
        ),
        "anomaly_values": _status_values("anomaly_values", anomaly_values, ()),
    }
    seen: dict[str, str] = {}
    for group_name, values in groups.items():
        for value in values:
            key = value.casefold() if case_insensitive else value
            previous = seen.get(key)
            if previous is not None and previous != group_name:
                raise ValueError(
                    f"status value {value!r} appears in both {previous} and {group_name}"
                )
            seen[key] = group_name

    return {
        "url": url.strip(),
        "status_path": status_path.strip(),
        **groups,
        "case_insensitive": case_insensitive,
        "timeout_sec": timeout_sec,
        "label": _normalize_label(label, subject_id),
    }


def _patterns(name: str, values: list[str] | None) -> list[str]:
    selected = [] if values is None else list(values)
    if len(selected) > MAX_PATTERNS or not all(
        isinstance(item, str) and item and len(item) <= MAX_PATTERN_CHARS
        for item in selected
    ):
        raise ValueError(
            f"{name} must contain at most {MAX_PATTERNS} non-empty regexes of at most {MAX_PATTERN_CHARS} characters"
        )
    return selected


def build_log_regex_config(
    *,
    subject_id: str,
    file: str,
    success_patterns: list[str] | None = None,
    failure_patterns: list[str] | None = None,
    cancel_patterns: list[str] | None = None,
    anomaly_patterns: list[str] | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in incremental log adapter config."""
    if not isinstance(file, str) or not file.strip():
        raise ValueError("file must be a non-empty path")
    groups = {
        "success_patterns": _patterns("success_patterns", success_patterns),
        "failure_patterns": _patterns("failure_patterns", failure_patterns),
        "cancel_patterns": _patterns("cancel_patterns", cancel_patterns),
        "anomaly_patterns": _patterns("anomaly_patterns", anomaly_patterns),
    }
    if not any(groups.values()):
        raise ValueError("at least one terminal pattern is required")
    return {
        "file": file.strip(),
        **groups,
        "label": _normalize_label(label, subject_id),
    }


def _string_list(name: str, values: list[str] | None, *, limit: int = 50) -> list[str]:
    selected = [] if values is None else list(values)
    if len(selected) > limit or not all(
        isinstance(item, str) and item.strip() for item in selected
    ):
        raise ValueError(f"{name} must contain at most {limit} non-empty strings")
    return [item.strip() for item in selected]


def build_jira_issue_config(
    *,
    issue_key: str,
    base_url: str | None = None,
    watch_comments: bool = True,
    watch_status: bool = True,
    watch_assignee: bool = False,
    target_statuses: list[str] | None = None,
    failure_statuses: list[str] | None = None,
    cancel_statuses: list[str] | None = None,
    any_status_change: bool = False,
    ignore_authors: list[str] | None = None,
    authors: list[str] | None = None,
    comment_pattern: str | None = None,
    bypass_proxy: bool = False,
    timeout_sec: int = 10,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in Jira issue adapter config."""
    import re

    if not isinstance(issue_key, str) or not re.fullmatch(
        r"[A-Z][A-Z0-9_]{1,31}-\d{1,10}", issue_key.strip()
    ):
        raise ValueError("issue_key must look like PROJECT-123")
    cleaned_key = issue_key.strip()
    if base_url is not None:
        from urllib.parse import urlsplit

        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string when provided")
        parsed = urlsplit(base_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("base_url must be an absolute http(s) URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("base_url must not contain credentials")
    for name, flag in (
        ("watch_comments", watch_comments),
        ("watch_status", watch_status),
        ("watch_assignee", watch_assignee),
        ("any_status_change", any_status_change),
        ("bypass_proxy", bypass_proxy),
    ):
        if not isinstance(flag, bool):
            raise ValueError(f"{name} must be a boolean")
    if not (watch_comments or watch_status or watch_assignee):
        raise ValueError(
            "at least one of watch_comments, watch_status, or watch_assignee must be true"
        )
    if comment_pattern is not None:
        if (
            not isinstance(comment_pattern, str)
            or not comment_pattern
            or len(comment_pattern) > MAX_PATTERN_CHARS
        ):
            raise ValueError(
                f"comment_pattern must be a non-empty regex of at most {MAX_PATTERN_CHARS} characters"
            )
        try:
            re.compile(comment_pattern)
        except re.error as exc:
            raise ValueError(f"invalid comment_pattern regex: {exc}") from exc
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not 1 <= timeout_sec <= 15:
        raise ValueError("timeout_sec must be an integer between 1 and 15")
    config: dict[str, Any] = {
        "issue_key": cleaned_key,
        "watch_comments": watch_comments,
        "watch_status": watch_status,
        "watch_assignee": watch_assignee,
        "target_statuses": _string_list("target_statuses", target_statuses),
        "failure_statuses": _string_list("failure_statuses", failure_statuses),
        "cancel_statuses": _string_list("cancel_statuses", cancel_statuses),
        "any_status_change": any_status_change,
        "ignore_authors": _string_list("ignore_authors", ignore_authors),
        "authors": _string_list("authors", authors),
        "bypass_proxy": bypass_proxy,
        "timeout_sec": timeout_sec,
        "label": _normalize_label(label, cleaned_key),
    }
    if base_url is not None:
        config["base_url"] = base_url.strip()
    if comment_pattern is not None:
        config["comment_pattern"] = comment_pattern
    return config


def build_file_change_config(
    *,
    subject_id: str,
    path: str,
    mode: str = "exists",
    min_bytes: int | None = None,
    hash_content: bool = True,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in local file/path change adapter config."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path must be a non-empty string")
    if mode not in {"exists", "missing", "modified", "size_at_least"}:
        raise ValueError("mode must be one of exists, missing, modified, size_at_least")
    if not isinstance(hash_content, bool):
        raise ValueError("hash_content must be a boolean")
    config: dict[str, Any] = {
        "path": path.strip(),
        "mode": mode,
        "hash_content": hash_content,
        "label": _normalize_label(label, subject_id),
    }
    if mode == "size_at_least":
        if isinstance(min_bytes, bool) or not isinstance(min_bytes, int) or min_bytes < 0:
            raise ValueError("min_bytes must be a non-negative integer for size_at_least mode")
        config["min_bytes"] = min_bytes
    return config


def build_github_pr_config(
    *,
    repo: str,
    pr_number: int,
    watch_merge_or_close: bool = True,
    watch_reviews: bool = True,
    watch_comments: bool = True,
    watch_checks: bool = False,
    ignore_authors: list[str] | None = None,
    timeout_sec: int = 12,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in GitHub PR adapter config."""
    import re

    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo.strip()
    ):
        raise ValueError("repo must be in owner/name format")
    owner, name = repo.strip().split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError("repo owner and name cannot be '.' or '..'")
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise ValueError("pr_number must be a positive integer")
    for name, flag in (
        ("watch_merge_or_close", watch_merge_or_close),
        ("watch_reviews", watch_reviews),
        ("watch_comments", watch_comments),
        ("watch_checks", watch_checks),
    ):
        if not isinstance(flag, bool):
            raise ValueError(f"{name} must be a boolean")
    if not (watch_merge_or_close or watch_reviews or watch_comments or watch_checks):
        raise ValueError("at least one watch_* flag must be true")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not 1 <= timeout_sec <= 15:
        raise ValueError("timeout_sec must be an integer between 1 and 15")
    cleaned_repo = repo.strip()
    return {
        "repo": cleaned_repo,
        "pr_number": pr_number,
        "watch_merge_or_close": watch_merge_or_close,
        "watch_reviews": watch_reviews,
        "watch_comments": watch_comments,
        "watch_checks": watch_checks,
        "ignore_authors": _string_list("ignore_authors", ignore_authors),
        "timeout_sec": timeout_sec,
        "label": _normalize_label(label, f"{cleaned_repo}#{pr_number}"),
    }


def build_github_actions_config(
    *,
    repo: str,
    run_id: int | None = None,
    branch: str | None = None,
    workflow: str | None = None,
    timeout_sec: int = 12,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in GitHub Actions workflow run adapter config."""
    import re

    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo.strip()
    ):
        raise ValueError("repo must be in owner/name format")
    owner, name = repo.strip().split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError("repo owner and name cannot be '.' or '..'")
    if run_id is not None and (
        isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0
    ):
        raise ValueError("run_id must be a positive integer")
    for field_name, val in (("branch", branch), ("workflow", workflow)):
        if val is not None and (
            not isinstance(val, str)
            or not val.strip()
            or len(val) > 200
            or val.strip().startswith("-")
        ):
            raise ValueError(f"{field_name} must be a safe non-empty string")
    if run_id is None and not (branch and branch.strip()) and not (workflow and workflow.strip()):
        raise ValueError("at least one of run_id, branch, or workflow is required")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not 1 <= timeout_sec <= 15:
        raise ValueError("timeout_sec must be an integer between 1 and 15")
    cleaned_repo = repo.strip()
    default_label = (
        f"{cleaned_repo}#{run_id}"
        if run_id is not None
        else f"{cleaned_repo} ({workflow or branch})"
    )
    config: dict[str, Any] = {
        "repo": cleaned_repo,
        "timeout_sec": timeout_sec,
        "label": _normalize_label(label, default_label),
    }
    if run_id is not None:
        config["run_id"] = run_id
    if branch and branch.strip():
        config["branch"] = branch.strip()
    if workflow and workflow.strip():
        config["workflow"] = workflow.strip()
    return config


def build_process_exit_config(
    *,
    subject_id: str,
    pid: int,
    exit_code_file: str | None = None,
    log_file: str | None = None,
    expected_start_time: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in local process exit adapter config."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError("pid must be a positive integer")
    config: dict[str, Any] = {
        "pid": pid,
        "label": _normalize_label(label, subject_id),
    }
    if exit_code_file is not None:
        if not isinstance(exit_code_file, str) or not exit_code_file.strip():
            raise ValueError("exit_code_file must be a non-empty path")
        config["exit_code_file"] = exit_code_file.strip()
    if log_file is not None:
        if not isinstance(log_file, str) or not log_file.strip():
            raise ValueError("log_file must be a non-empty path")
        config["log_file"] = log_file.strip()
    if expected_start_time is not None:
        if not isinstance(expected_start_time, str) or not expected_start_time.strip() or len(expected_start_time) > 120:
            raise ValueError("expected_start_time must be a non-empty string <= 120 chars")
        config["expected_start_time"] = expected_start_time.strip()
    return config


def build_endpoint_ready_config(
    *,
    subject_id: str,
    target: str,
    expected_status: list[int] | None = None,
    body_regex: str | None = None,
    timeout_sec: int = 5,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in TCP/HTTP endpoint readiness adapter config."""
    import re
    from urllib.parse import urlsplit

    if not isinstance(target, str) or not target.strip():
        raise ValueError("target must be a non-empty URL or host:port")
    text = target.strip()
    if text.startswith(("http://", "https://")):
        parsed = urlsplit(text)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError("target HTTP(S) URL must have a hostname and no credentials")
        _ = parsed.port
    else:
        tcp_text = text if text.startswith("tcp://") else f"tcp://{text}"
        parsed = urlsplit(tcp_text)
        if not parsed.hostname or parsed.port is None:
            raise ValueError("target TCP address must be host:port or tcp://host:port")
    codes = [200] if expected_status is None else list(expected_status)
    if (
        not codes
        or len(codes) > 20
        or not all(not isinstance(c, bool) and isinstance(c, int) and 100 <= c <= 599 for c in codes)
    ):
        raise ValueError("expected_status must be a non-empty list of HTTP status codes (100-599)")
    if body_regex is not None:
        if not isinstance(body_regex, str) or not body_regex or len(body_regex) > MAX_PATTERN_CHARS:
            raise ValueError(f"body_regex must be a non-empty regex <= {MAX_PATTERN_CHARS} chars")
        try:
            re.compile(body_regex)
        except re.error as exc:
            raise ValueError(f"invalid body_regex: {exc}") from exc
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not 1 <= timeout_sec <= 15:
        raise ValueError("timeout_sec must be an integer between 1 and 15")
    config: dict[str, Any] = {
        "target": text,
        "expected_status": codes,
        "timeout_sec": timeout_sec,
        "label": _normalize_label(label, subject_id),
    }
    if body_regex is not None:
        config["body_regex"] = body_regex
    return config


def build_git_ref_config(
    *,
    ref: str,
    remote: str = "origin",
    mode: str = "changed",
    expected_sha: str | None = None,
    timeout_sec: int = 12,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in Git remote ref adapter config."""
    import re
    from urllib.parse import urlsplit

    if (
        not isinstance(remote, str)
        or not remote.strip()
        or len(remote) > 300
        or remote.strip().startswith("-")
        or any(ord(c) < 32 or ord(c) == 127 for c in remote)
    ):
        raise ValueError("remote must be a safe non-empty remote name or URL")
    remote_clean = remote.strip()
    stripped_ipv6 = re.sub(r"\[[0-9a-fA-F:]+\]", "", remote_clean)
    if "::" in stripped_ipv6:
        raise ValueError("remote must not use Git remote helper '::' syntax")
    if "://" in remote_clean:
        parsed = urlsplit(remote_clean)
        if parsed.scheme.lower() not in {"https", "http", "ssh", "git", "file"}:
            raise ValueError("remote URL scheme must be https, http, ssh, git, or file")
        if parsed.password is not None or (
            parsed.username is not None and parsed.scheme.lower() != "ssh"
        ):
            raise ValueError("remote URL must not contain inline credentials")
    elif "@" in remote_clean and ":" in remote_clean.split("@", 1)[0]:
        raise ValueError("remote must not contain inline credentials")
    if (
        not isinstance(ref, str)
        or not re.fullmatch(r"[A-Za-z0-9._/@{}-]{1,200}", ref.strip())
        or ref.strip().startswith("-")
        or ".." in ref
    ):
        raise ValueError("ref must be a safe non-empty Git ref")
    if mode not in {"changed", "exists", "matches"}:
        raise ValueError("mode must be one of changed, exists, matches")
    if mode == "matches":
        if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{7,40}", expected_sha.strip()):
            raise ValueError("expected_sha must be a 7-40 hex SHA for mode='matches'")
    elif expected_sha is not None and (
        not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{7,40}", expected_sha.strip())
    ):
        raise ValueError("expected_sha must be a 7-40 hex SHA when provided")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not 1 <= timeout_sec <= 15:
        raise ValueError("timeout_sec must be an integer between 1 and 15")
    ref_clean = ref.strip()
    config: dict[str, Any] = {
        "remote": remote_clean,
        "ref": ref_clean,
        "mode": mode,
        "timeout_sec": timeout_sec,
        "label": _normalize_label(label, ref_clean[:MAX_LABEL_CHARS]),
    }
    if expected_sha is not None:
        config["expected_sha"] = expected_sha.strip()
    return config


def build_k8s_job_config(
    *,
    name: str,
    kind: str = "job",
    namespace: str = "default",
    context: str | None = None,
    wait_ready: bool = False,
    timeout_sec: int = 12,
    label: str | None = None,
) -> dict[str, Any]:
    """Build the built-in Kubernetes Job/Pod adapter config."""
    import re

    k8s_re = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
    if not isinstance(kind, str) or kind.lower() not in {"job", "pod"}:
        raise ValueError("kind must be 'job' or 'pod'")
    if not isinstance(name, str) or not (1 <= len(name.strip()) <= 253) or not k8s_re.fullmatch(name.strip()):
        raise ValueError("name must be a valid Kubernetes resource name")
    if (
        not isinstance(namespace, str)
        or not (1 <= len(namespace.strip()) <= 63)
        or not k8s_re.fullmatch(namespace.strip())
    ):
        raise ValueError("namespace must be a valid Kubernetes namespace name")
    if context is not None and (
        not isinstance(context, str)
        or not context.strip()
        or len(context) > 200
        or context.strip().startswith("-")
        or any(ord(c) < 32 or ord(c) == 127 for c in context)
    ):
        raise ValueError("context must be a safe non-empty string")
    if not isinstance(wait_ready, bool):
        raise ValueError("wait_ready must be a boolean")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not 1 <= timeout_sec <= 15:
        raise ValueError("timeout_sec must be an integer between 1 and 15")
    clean_kind = kind.lower()
    clean_name = name.strip()
    clean_ns = namespace.strip()
    config: dict[str, Any] = {
        "kind": clean_kind,
        "name": clean_name,
        "namespace": clean_ns,
        "wait_ready": wait_ready,
        "timeout_sec": timeout_sec,
        "label": _normalize_label(label, f"{clean_ns}/{clean_kind}/{clean_name}"[:MAX_LABEL_CHARS]),
    }
    if context is not None:
        config["context"] = context.strip()
    return config
