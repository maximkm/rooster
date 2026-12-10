#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): classify a bounded HTTP JSON status field."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import sys
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_BODY_BYTES = 1024 * 1024
MAX_LABEL_CHARS = 160
HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ARG002
        fail(f"refusing to follow HTTP {code} redirect")


def _validate_target_ips(hostname: str, port: int) -> None:
    if os.environ.get("ROOSTER_HTTP_ALLOW_PRIVATE") == "1":
        return
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        fail(f"failed to resolve host {hostname!r}: {exc}")
    if not infos:
        fail(f"host {hostname!r} resolved to no addresses")
    for info in infos:
        raw_ip = info[4][0].split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(raw_ip)
        except ValueError:
            fail(f"invalid resolved IP address {raw_ip!r}")
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if not addr.is_global:
            fail(
                f"refusing to connect to non-global IP {addr} for {hostname!r} "
                "(set ROOSTER_HTTP_ALLOW_PRIVATE=1 to allow private/loopback targets)"
            )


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


def get_path(value: object, field_path: str) -> object:
    current = value
    for part in field_path.split("."):
        if not isinstance(current, dict) or part not in current:
            fail(f"status_path component {part!r} is missing")
        current = current[part]
    return current


def validate_config(config: object) -> dict:
    if not isinstance(config, dict):
        fail("config must be an object")
    url = config.get("url")
    if not isinstance(url, str):
        fail("config.url must be a string")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        fail("config.url must be an absolute http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        fail("config.url must not contain credentials")
    status_path = config.get("status_path", "status")
    if not isinstance(status_path, str) or not status_path or len(status_path) > 256:
        fail("config.status_path must be a non-empty dotted path")
    for field in (
        "pending_values",
        "success_values",
        "failed_values",
        "cancelled_values",
        "anomaly_values",
    ):
        value = config.get(field, [])
        if not isinstance(value, list) or len(value) > 100:
            fail(f"config.{field} must be a list with at most 100 values")
    env_headers = config.get("env_headers", [])
    if not isinstance(env_headers, list) or len(env_headers) > 20:
        fail("config.env_headers must be a list with at most 20 entries")
    for entry in env_headers:
        if not isinstance(entry, dict) or set(entry) != {"name", "env"}:
            fail("each env_headers entry must contain exactly name and env")
        if not all(
            isinstance(entry[key], str) and entry[key] for key in ("name", "env")
        ):
            fail("env_headers name/env must be non-empty strings")
        if not HEADER_NAME_RE.fullmatch(entry["name"]):
            fail(f"env_headers name {entry['name']!r} is not a valid HTTP header name")
    timeout = config.get("timeout_sec", 10)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not 1 <= timeout <= 15
    ):
        fail("config.timeout_sec must be between 1 and 15")
    case_insensitive = config.get("case_insensitive", False)
    if not isinstance(case_insensitive, bool):
        fail("config.case_insensitive must be a boolean")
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


def main() -> None:
    request = read_request()
    config = validate_config(request.get("config"))
    if request.get("phase") == "validate":
        output(
            {
                "status": "pending",
                "summary": "HTTP JSON adapter configuration is valid.",
            }
        )
        return

    headers = {
        "Accept": "application/json",
        "User-Agent": "rooster-adapter/v1",
    }
    for entry in config.get("env_headers", []):
        value = os.environ.get(entry["env"])
        if value is None:
            fail(f"allowlisted environment variable {entry['env']!r} is missing")
        headers[entry["name"]] = value
    parsed = urlsplit(config["url"])
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    _validate_target_ips(parsed.hostname or "", port)
    http_request = Request(config["url"], headers=headers, method="GET")
    opener = build_opener(_NoRedirectHandler())
    with opener.open(
        http_request, timeout=float(config.get("timeout_sec", 10))
    ) as response:
        body = response.read(MAX_BODY_BYTES + 1)
        if len(body) > MAX_BODY_BYTES:
            fail("HTTP response exceeds 1 MiB")
    try:
        document = json.loads(body)
    except json.JSONDecodeError:
        fail("HTTP response is not JSON")

    observed = get_path(document, config.get("status_path", "status"))
    case_insensitive = config.get("case_insensitive", False)

    def comparable(value: object) -> object:
        return value.casefold() if case_insensitive and isinstance(value, str) else value

    comparable_observed = comparable(observed)

    def matches(group: str) -> bool:
        return comparable_observed in [
            comparable(item) for item in config.get(group, [])
        ]

    outcome = None
    if matches("success_values"):
        outcome = "succeeded"
    elif matches("failed_values"):
        outcome = "failed"
    elif matches("cancelled_values"):
        outcome = "cancelled"
    elif matches("anomaly_values"):
        outcome = "anomaly"
    elif not matches("pending_values"):
        fail(f"observed value {observed!r} is not classified by config")

    parsed = urlsplit(config["url"])
    safe_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    prefix = f"{config['label']}: " if config.get("label") else ""
    if outcome is None:
        output(
            {
                "status": "pending",
                "summary": f"{prefix}HTTP status remains {observed!r}.",
                "evidence": {"observed_status": observed},
                "source_url": safe_url,
            }
        )
    else:
        output(
            {
                "status": "terminal",
                "outcome": outcome,
                "summary": f"{prefix}HTTP status is {observed!r} ({outcome}).",
                "evidence": {"observed_status": observed},
                "source_url": safe_url,
            }
        )


if __name__ == "__main__":
    main()
