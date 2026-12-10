"""Shell-free, bounded subprocess execution."""

from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from .validation import MAX_CAPTURE_BYTES


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    output_exceeded: bool = False


def run_capped_process(
    command: Sequence[str],
    *,
    input_bytes: bytes = b"",
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout_sec: float = 20,
    max_stdout_bytes: int = MAX_CAPTURE_BYTES,
    max_stderr_bytes: int = MAX_CAPTURE_BYTES,
    start_new_session: bool = True,
) -> ProcessResult:
    if not command or any(not isinstance(item, str) or not item for item in command):
        raise ValueError("command must be a non-empty sequence of strings")
    proc = subprocess.Popen(
        list(command),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
        env=dict(env) if env is not None else None,
        shell=False,
        start_new_session=start_new_session,
    )
    assert (
        proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    )
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
    selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
    if input_bytes:
        os.set_blocking(proc.stdin.fileno(), False)
        selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
    else:
        proc.stdin.close()
    written = 0
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    limits = {"stdout": max_stdout_bytes, "stderr": max_stderr_bytes}
    deadline = time.monotonic() + timeout_sec
    timed_out = False
    output_exceeded = False
    try:
        while selector.get_map() or proc.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if not selector.get_map():
                try:
                    proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    timed_out = True
                break
            for key, _ in selector.select(min(remaining, 0.25)):
                if key.data == "stdin":
                    try:
                        # Small nonblocking writes avoid starving output drains.
                        written += os.write(
                            proc.stdin.fileno(), input_bytes[written : written + 4096]
                        )
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        written = len(input_bytes)
                    if written == len(input_bytes):
                        selector.unregister(proc.stdin)
                        proc.stdin.close()
                    continue
                chunk = os.read(key.fd, 8192)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                bucket = buffers[key.data]
                if len(bucket) + len(chunk) > limits[key.data]:
                    keep = max(0, limits[key.data] - len(bucket))
                    bucket.extend(chunk[:keep])
                    output_exceeded = True
                    break
                bucket.extend(chunk)
            if output_exceeded:
                break
    finally:
        selector.close()
        # The group includes adapter children, even if its original leader exited.
        # SIGKILL guarantees an ignored SIGTERM cannot leave a probe running.
        if proc.poll() is None or timed_out or output_exceeded:
            try:
                if start_new_session:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
        returncode = proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()
    return ProcessResult(
        returncode=returncode,
        stdout=bytes(buffers["stdout"]),
        stderr=bytes(buffers["stderr"]),
        timed_out=timed_out,
        output_exceeded=output_exceeded,
    )
