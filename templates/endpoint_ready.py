#!/usr/bin/env python3
"""Rooster v1 adapter (protocol id codex-monitor/v1): wait for a TCP port or HTTP(S) endpoint to be ready."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_BODY_BYTES = 256 * 1024
MAX_LABEL_CHARS = 160
MAX_PATTERN_CHARS = 512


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


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ARG002
        raise HTTPError(req.full_url, code, f"redirect blocked ({code})", headers, fp)


def _parse_target(raw: object) -> tuple[str, str, int, str]:
    if not isinstance(raw, str) or not raw.strip():
        fail("config.target must be a non-empty URL or host:port")
    text = raw.strip()
    if text.startswith(("http://", "https://")):
        parsed = urlsplit(text)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            fail("config.target HTTP(S) URL must have a hostname and no credentials")
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError as exc:
            fail(f"invalid port in config.target: {exc}")
        safe_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        return "http", parsed.hostname, port, safe_url
    tcp_text = text if text.startswith("tcp://") else f"tcp://{text}"
    parsed = urlsplit(tcp_text)
    if not parsed.hostname or parsed.port is None:
        fail("config.target TCP address must be in host:port or tcp://host:port format")
    return "tcp", parsed.hostname, parsed.port, f"{parsed.hostname}:{parsed.port}"


def _resolve_safe_ips(hostname: str, port: int) -> list[str]:
    allow_private = os.environ.get("ROOSTER_HTTP_ALLOW_PRIVATE") == "1"
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    ips: list[str] = []
    for info in infos:
        raw_ip = info[4][0].split("%", 1)[0]
        addr = ipaddress.ip_address(raw_ip)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        # Allow loopback (local dev servers/databases) and public IPs; block
        # cloud metadata / RFC1918 unless ROOSTER_HTTP_ALLOW_PRIVATE=1.
        if not (allow_private or addr.is_global or addr.is_loopback):
            fail(
                f"refusing to probe non-global private IP {addr} for {hostname!r} "
                "(set ROOSTER_HTTP_ALLOW_PRIVATE=1 to allow private network targets)"
            )
        if raw_ip not in ips:
            ips.append(raw_ip)
    return ips


def validate_config(config: object) -> tuple[dict, tuple[str, str, int, str]]:
    if not isinstance(config, dict):
        fail("config must be an object")
    target = _parse_target(config.get("target"))
    expected_status = config.get("expected_status", [200])
    if (
        not isinstance(expected_status, list)
        or not expected_status
        or len(expected_status) > 20
        or not all(not isinstance(c, bool) and isinstance(c, int) and 100 <= c <= 599 for c in expected_status)
    ):
        fail("config.expected_status must be a non-empty list of HTTP status codes (100-599)")
    body_regex = config.get("body_regex")
    if body_regex is not None:
        if not isinstance(body_regex, str) or not body_regex or len(body_regex) > MAX_PATTERN_CHARS:
            fail(f"config.body_regex must be a non-empty regex <= {MAX_PATTERN_CHARS} chars")
        try:
            re.compile(body_regex)
        except re.error as exc:
            fail(f"config.body_regex is invalid regex: {exc}")
    timeout = config.get("timeout_sec", 5)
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
    return config, target


def output(payload: dict) -> None:
    payload["protocol"] = "codex-monitor/v1"
    json.dump(payload, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")


def main() -> None:
    request = read_request()
    config, (mode, hostname, port, display_target) = validate_config(request.get("config"))
    prefix = f"{config['label']}: " if config.get("label") else f"{display_target}: "
    timeout_sec = float(config.get("timeout_sec", 5))

    if request.get("phase") == "validate":
        output({"status": "pending", "summary": f"Endpoint readiness adapter config is valid for {display_target}."})
        return

    ips = _resolve_safe_ips(hostname, port)
    if not ips:
        output({
            "status": "pending",
            "summary": f"{prefix}host did not resolve yet.",
            "evidence": {"target": display_target, "mode": mode, "ready": False},
        })
        return

    if mode == "tcp":
        last_err = "connection failed"
        for ip in ips:
            try:
                with socket.create_connection((ip, port), timeout=timeout_sec):
                    output({
                        "status": "terminal",
                        "outcome": "succeeded",
                        "summary": f"{prefix}TCP port is accepting connections.",
                        "evidence": {"target": display_target, "mode": "tcp", "ready": True},
                    })
                    return
            except OSError as exc:
                last_err = str(exc)
        output({
            "status": "pending",
            "summary": f"{prefix}TCP port not ready ({last_err}).",
            "evidence": {"target": display_target, "mode": "tcp", "ready": False},
        })
        return

    expected_codes = set(config.get("expected_status", [200]))
    body_pattern = re.compile(config["body_regex"]) if config.get("body_regex") else None
    opener = build_opener(_NoRedirectHandler())
    req = Request(display_target, headers={"User-Agent": "rooster-adapter/v1"}, method="GET")
    status_code: int | None = None
    body_text = ""
    err_detail: str | None = None
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status_code = resp.status
            body_text = resp.read(MAX_BODY_BYTES).decode("utf-8", errors="replace")
    except HTTPError as exc:
        status_code = exc.code
        try:
            body_text = exc.read(MAX_BODY_BYTES).decode("utf-8", errors="replace")
        except Exception:
            body_text = ""
    except (URLError, OSError, TimeoutError) as exc:
        err_detail = str(exc)

    if status_code in expected_codes and (body_pattern is None or body_pattern.search(body_text)):
        output({
            "status": "terminal",
            "outcome": "succeeded",
            "summary": f"{prefix}HTTP endpoint is ready (status {status_code}).",
            "evidence": {"target": display_target, "mode": "http", "http_status": status_code, "ready": True},
            "source_url": display_target,
        })
        return

    reason = err_detail or f"HTTP {status_code}"
    output({
        "status": "pending",
        "summary": f"{prefix}endpoint not ready yet ({reason}).",
        "evidence": {"target": display_target, "mode": "http", "http_status": status_code, "ready": False},
        "source_url": display_target,
    })


if __name__ == "__main__":
    main()
