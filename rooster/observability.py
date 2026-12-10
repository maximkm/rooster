"""Small redacted JSON logger and dependency-free Prometheus endpoint."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .redaction import redact_text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def configure_logging(log_file: Path, *, level: int = logging.INFO) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_file, encoding="utf-8")
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: Counter[str] = Counter()
        self._gauges: dict[str, float] = {}

    def increment(self, name: str, value: int = 1) -> None:
        with self._lock:
            self._counters[name] += value

    def gauge(self, name: str, value: float) -> None:
        with self._lock:
            self._gauges[name] = value

    def render(self) -> str:
        with self._lock:
            lines = [
                f"{name} {value}" for name, value in sorted(self._counters.items())
            ]
            lines.extend(
                f"{name} {value}" for name, value in sorted(self._gauges.items())
            )
        return "\n".join(lines) + "\n"


METRICS = Metrics()


async def serve_metrics(host: str = "127.0.0.1", port: int = 9466) -> asyncio.Server:
    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request = await asyncio.wait_for(reader.readline(), timeout=2)
            first_line = request.decode("ascii", errors="ignore")
            if first_line.startswith("GET /metrics "):
                body = METRICS.render().encode("utf-8")
                status = (
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; version=0.0.4\r\n"
                )
            else:
                body = b"not found\n"
                status = b"HTTP/1.1 404 Not Found\r\nContent-Type: text/plain\r\n"
            writer.write(
                status + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    return await asyncio.start_server(handle, host, port)


def safe_log_fields(**fields: Any) -> str:
    return json.dumps(
        {key: redact_text(value) for key, value in fields.items()}, sort_keys=True
    )
