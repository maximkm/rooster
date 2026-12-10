from __future__ import annotations

import io
import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from rooster import claude_transport
from rooster.claude_transport import (
    WAITER_BUSY,
    WAITER_TIMEOUT,
    batch_key,
    deliver_claude_batch,
    hold_session_presence,
    run_waiter,
    session_paths,
    transcript_confirms_markers,
)
from rooster.ids import claude_session_id, claude_thread_id
from rooster.models import (
    DELIVERY_DELIVERED,
    DELIVERY_FAILED,
    DELIVERY_UNKNOWN,
    MonitorEvent,
    WakeBatch,
)
from rooster.settings import Settings
from rooster.wake import build_wake_prompt, event_marker

SESSION = "ab766f52-83c4-4881-9212-c6c5785493f5"


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(claude_transport, "WAITER_ACK_TIMEOUT_SEC", 3)
    monkeypatch.setattr(claude_transport, "HEADLESS_START_TIMEOUT_SEC", 10)
    monkeypatch.setattr(claude_transport, "_presence_fds", {})
    return replace(
        Settings.from_env(),
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "data" / "state",
        log_dir=tmp_path / "logs",
        wake_process_dir=tmp_path / "data" / "state" / "wake-processes",
        adapter_runtime_dir=tmp_path / "data" / "state" / "adapter-runtime",
    )


def _batch(event_id: str = "event:v1:a:1:terminal") -> WakeBatch:
    event = MonitorEvent(
        event_id=event_id,
        monitor_id="monitor:v1:abc",
        thread_id=claude_thread_id(SESSION),
        kind="terminal",
        observation="SUCCEEDED",
        summary="Training completed.",
        evidence={},
        source_url=None,
        observed_at="2026-10-22T00:00:00Z",
    )
    return WakeBatch(
        thread_id=event.thread_id, workspace_cwd=str(Path.cwd()), events=[event]
    )


def _deliver(batch: WakeBatch, settings: Settings):
    event_ids = {event.event_id for event in batch.events}
    return deliver_claude_batch(
        batch, build_wake_prompt(batch.events), event_ids, settings
    )


def test_claude_thread_ids_roundtrip_and_reject_codex_ids() -> None:
    assert claude_session_id(claude_thread_id(SESSION)) == SESSION
    assert claude_session_id("019ff609-1838-7f90-a382-e6158c313054") is None
    with pytest.raises(ValueError):
        claude_thread_id(SESSION.upper())


def test_armed_waiter_receives_batch_and_ack_settles_delivery(settings) -> None:
    output = io.StringIO()
    codes: list[int] = []
    waiter = threading.Thread(
        target=lambda: codes.append(
            run_waiter(
                SESSION,
                settings,
                output=output,
                poll_interval_sec=0.05,
                timeout_sec=10,
                rearm_hint="re-arm",
            )
        )
    )
    waiter.start()
    paths = session_paths(SESSION, settings)
    while not paths.waiter_lock.exists():
        time.sleep(0.01)
    time.sleep(0.1)

    batch = _batch()
    result = _deliver(batch, settings)
    waiter.join(5)

    assert result.status == DELIVERY_DELIVERED
    assert codes == [0]
    assert "[rooster:event:v1:a:1:terminal]" in output.getvalue()
    assert output.getvalue().rstrip().endswith("re-arm")
    # Retrying an acknowledged batch is idempotent and never re-queues it.
    assert _deliver(batch, settings).status == DELIVERY_DELIVERED
    assert not list(paths.inbox.iterdir())


def test_open_session_without_waiter_keeps_batch_for_next_waiter(settings) -> None:
    hold_session_presence(SESSION, settings)
    batch = _batch()

    first = _deliver(batch, settings)
    assert first.status == DELIVERY_UNKNOWN
    assert "without an armed waiter" in first.detail

    output = io.StringIO()
    assert run_waiter(SESSION, settings, output=output, timeout_sec=1) == 0
    assert batch_key(batch) and "Training completed." in output.getvalue()
    assert _deliver(batch, settings).status == DELIVERY_DELIVERED


def test_waiter_merges_pending_batches_into_one_wake(settings) -> None:
    hold_session_presence(SESSION, settings)
    _deliver(_batch("event:v1:a:1:terminal"), settings)
    _deliver(_batch("event:v1:b:1:terminal"), settings)

    output = io.StringIO()
    assert run_waiter(SESSION, settings, output=output, timeout_sec=1) == 0
    text = output.getvalue()
    assert "event:v1:a:1:terminal" in text and "event:v1:b:1:terminal" in text


def test_single_waiter_per_session_and_timeout(settings) -> None:
    output = io.StringIO()
    assert (
        run_waiter(SESSION, settings, output=output, timeout_sec=0.1) == WAITER_TIMEOUT
    )
    paths = session_paths(SESSION, settings)
    import fcntl

    fd = os.open(paths.waiter_lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert (
            run_waiter(SESSION, settings, output=output, timeout_sec=0.1) == WAITER_BUSY
        )
    finally:
        os.close(fd)


def test_dead_waiter_claim_is_requeued(settings) -> None:
    hold_session_presence(SESSION, settings)
    batch = _batch()
    _deliver(batch, settings)
    paths = session_paths(SESSION, settings)
    key = batch_key(batch)
    os.replace(paths.inbox / f"{key}.json", paths.claimed / f"{key}.waiter")

    assert _deliver(batch, settings).status == DELIVERY_UNKNOWN
    assert (paths.inbox / f"{key}.json").exists()


def _fake_claude(tmp_path: Path, lines: list[dict], monkeypatch) -> Path:
    script = tmp_path / "fake-claude"
    record = tmp_path / "fake-claude.args"
    body = "\n".join(json.dumps(line) for line in lines)
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$PWD" "$@" > "{record}"\n'
        f"cat <<'JSON'\n{body}\nJSON\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("CODEX_MONITOR_CLAUDE_BIN", str(script))
    return record


def test_closed_session_resumes_headlessly_in_workspace(
    settings, tmp_path, monkeypatch
) -> None:
    record = _fake_claude(
        tmp_path,
        [
            {"type": "system", "subtype": "init"},
            {"type": "assistant", "message": {"model": "claude-test", "content": []}},
        ],
        monkeypatch,
    )
    batch = replace(_batch(), workspace_cwd=str(tmp_path))

    result = _deliver(batch, settings)

    assert result.status == DELIVERY_DELIVERED
    args = record.read_text().splitlines()
    assert Path(args[0]).resolve() == tmp_path.resolve()
    assert args[1:6] == ["-p", "--resume", SESSION, "--output-format", "stream-json"]
    prompt_start = args.index("--") + 1
    assert args[prompt_start].startswith("[rooster:")
    assert _deliver(batch, settings).status == DELIVERY_DELIVERED


def test_synthetic_reply_is_not_delivery_and_requeues(
    settings, tmp_path, monkeypatch
) -> None:
    _fake_claude(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "model": "<synthetic>",
                    "content": [{"type": "text", "text": "Not logged in"}],
                },
            },
            {"type": "result", "is_error": True, "result": "Not logged in"},
        ],
        monkeypatch,
    )
    batch = replace(_batch(), workspace_cwd=str(tmp_path))

    result = _deliver(batch, settings)

    assert result.status == DELIVERY_FAILED
    assert "Not logged in" in result.detail
    paths = session_paths(SESSION, settings)
    assert (paths.inbox / f"{batch_key(batch)}.json").exists()


def test_transcript_marker_requires_real_model_reply(settings, tmp_path) -> None:
    project = tmp_path / "claude" / "projects" / "-tmp-project"
    project.mkdir(parents=True)
    marker = event_marker("event:v1:a:1:terminal")
    transcript = project / f"{SESSION}.jsonl"
    user = {"type": "user", "message": {"role": "user", "content": f"{marker} done"}}
    synthetic = {
        "type": "assistant",
        "message": {"model": "<synthetic>", "content": []},
    }
    transcript.write_text(json.dumps(user) + "\n" + json.dumps(synthetic) + "\n")
    assert (
        transcript_confirms_markers(SESSION, {"event:v1:a:1:terminal"}, settings)
        is False
    )

    real = {"type": "assistant", "message": {"model": "claude-test", "content": []}}
    with transcript.open("a") as stream:
        stream.write(json.dumps(real) + "\n")
    assert (
        transcript_confirms_markers(SESSION, {"event:v1:a:1:terminal"}, settings)
        is True
    )
