from __future__ import annotations

import io
import shutil
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from rooster.adapters import AdapterError
from rooster.install import register_adapter
from rooster.models import Observation
from rooster.presets import build_log_regex_config
from rooster.settings import Settings
from rooster.watch import (
    EXIT_DEGRADED,
    EXIT_FAILED,
    EXIT_SUCCEEDED,
    EXIT_TIMED_OUT,
    WatchTarget,
    build_spec,
    parse_duration,
    run_watch,
)

START = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)
TARGET = WatchTarget("json", "log-regex", "train", {"file": "train.log"})


class FakeClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def no_claude_session(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


def _spec(duration=timedelta(hours=1)):
    return build_spec(
        TARGET,
        poll_interval_sec=30,
        duration=duration,
        workspace_cwd=Path.cwd(),
        now=START,
    )


def _run(observations, duration=timedelta(hours=1)):
    clock = FakeClock()
    seen_cursors = []
    items = iter(observations)

    def observe(request, _settings):
        seen_cursors.append(request.cursor)
        item = next(items)
        if isinstance(item, Exception):
            raise item
        return item

    out, log = io.StringIO(), io.StringIO()
    code = run_watch(
        _spec(duration),
        Settings.from_env(),
        output=out,
        log=log,
        observe_fn=observe,
        sleep=clock.sleep,
        clock=clock,
    )
    return code, out.getvalue(), clock, seen_cursors


def test_silent_while_pending_then_one_event_on_success():
    pending = Observation("PENDING", "running", cursor={"offset": 10})
    done = Observation("SUCCEEDED", "train: TRAINING COMPLETE", {"line": 42})

    code, out, clock, cursors = _run([pending, pending, done])

    assert code == EXIT_SUCCEEDED
    assert out.count("[rooster:") == 1
    assert "SUCCEEDED · train: TRAINING COMPLETE" in out
    assert cursors == [{}, {"offset": 10}, {"offset": 10}]
    assert clock.now == START + timedelta(seconds=60)


def test_failure_outcome_exits_nonzero():
    code, out, *_ = _run([Observation("FAILED", "Traceback")])
    assert code == EXIT_FAILED and "FAILED · Traceback" in out


def test_transient_errors_retry_then_degrade():
    errors = [AdapterError("ssh: connection refused")] * 15

    code, out, *_ = _run(errors)

    assert code == EXIT_DEGRADED
    assert "DEGRADED · Watch source failed 5 consecutive checks." in out
    assert "connection refused" in out


def test_recovery_resets_error_streak():
    error = AdapterError("flaky")
    pending = Observation("PENDING", "running")
    sequence = (
        [error] * 12 + [pending] + [error] * 12 + [Observation("SUCCEEDED", "ok")]
    )

    code, *_ = _run(sequence)

    assert code == EXIT_SUCCEEDED


def test_deadline_produces_timeout_event():
    pending = Observation("PENDING", "running")

    code, out, clock, _ = _run([pending] * 10, duration=timedelta(minutes=1))

    assert code == EXIT_TIMED_OUT
    assert "TIMED_OUT" in out
    assert clock.now == START + timedelta(minutes=1)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("90m", timedelta(minutes=90)),
        ("1d12h", timedelta(hours=36)),
        ("45s", timedelta(seconds=45)),
    ],
)
def test_parse_duration(text, expected):
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "10", "5x", "0m", "31d", "1h foo"])
def test_parse_duration_rejects(text):
    with pytest.raises(ValueError):
        parse_duration(text)


def test_spec_uses_claude_session_when_present(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "ab766f52-83c4-4881-9212-c6c5785493f5")
    assert _spec().thread_id == "claude-ab766f52-83c4-4881-9212-c6c5785493f5"


def test_real_log_adapter_end_to_end(tmp_path, monkeypatch):
    """The watch path runs the same registered adapter process as Temporal."""
    settings = replace(
        Settings.from_env(),
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "data" / "state",
        registry_file=tmp_path / "data" / "adapters.toml",
        wake_process_dir=tmp_path / "data" / "state" / "wake-processes",
        adapter_runtime_dir=tmp_path / "data" / "state" / "adapter-runtime",
        log_dir=tmp_path / "logs",
    )
    settings.ensure_runtime_dirs()
    adapter = tmp_path / "log_regex.py"
    shutil.copy(Path(__file__).parents[1] / "templates" / "log_regex.py", adapter)
    adapter.chmod(0o755)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    register_adapter(
        name="log-regex",
        executable=adapter,
        allowed_cwd_roots=[workspace],
        env_vars=[],
        settings=settings,
    )
    log_file = workspace / "train.log"
    log_file.write_text("step 1 loss 0.5\n")
    config = build_log_regex_config(
        subject_id="train",
        file="train.log",
        success_patterns=["TRAINING COMPLETE"],
        failure_patterns=["Traceback"],
    )
    spec = build_spec(
        WatchTarget("json", "log-regex", "train", config),
        poll_interval_sec=5,
        duration=timedelta(minutes=5),
        workspace_cwd=workspace,
    )
    polls = []

    def sleep(_seconds):
        polls.append(1)
        if len(polls) == 1:
            with log_file.open("a") as stream:
                stream.write("step 2 loss 0.4\nTRAINING COMPLETE\n")

    out = io.StringIO()
    code = run_watch(spec, settings, output=out, log=io.StringIO(), sleep=sleep)

    assert code == EXIT_SUCCEEDED, out.getvalue()
    assert len(polls) == 1
    assert "TRAINING COMPLETE" in out.getvalue()


def _command_spec(tmp_path, argv, **patterns):
    from rooster.watch import build_command_config

    config = build_command_config(argv, subject_id="pod", **patterns)
    return build_spec(
        WatchTarget("command", "command", "pod", config),
        poll_interval_sec=5,
        duration=timedelta(minutes=5),
        workspace_cwd=tmp_path,
    )


def test_command_probe_matches_and_reports_tail(tmp_path):
    from rooster.watch import observe_command

    state = tmp_path / "state"
    state.write_text("EVAL epoch 3\nALIVE 1\n")
    spec = _command_spec(
        tmp_path,
        ["/bin/cat", "state"],
        success_patterns=["^ALIVE 0$"],
        failure_patterns=["Traceback", "out of memory"],
    )
    polls = []

    def sleep(_seconds):
        polls.append(1)
        state.write_text("EVAL epoch 9\nDONE\nALIVE 0\n")

    out = io.StringIO()
    code = run_watch(
        spec,
        Settings.from_env(),
        output=out,
        log=io.StringIO(),
        observe_fn=observe_command,
        sleep=sleep,
    )

    assert code == EXIT_SUCCEEDED
    assert len(polls) == 1
    text = out.getvalue()
    assert "success pattern matched: ALIVE 0" in text
    assert "EVAL epoch 9" in text  # tail rides along in evidence


def test_command_failure_line_wins_over_success(tmp_path):
    from rooster.models import ObserveRequest
    from rooster.watch import observe_command

    (tmp_path / "out").write_text("Traceback (most recent call last)\nALIVE 0\n")
    spec = _command_spec(
        tmp_path,
        ["/bin/cat", "out"],
        success_patterns=["ALIVE 0"],
        failure_patterns=["Traceback"],
    )
    result = observe_command(ObserveRequest(spec=spec, attempt=1), Settings.from_env())
    assert result.status == "FAILED"


def test_command_nonzero_exit_is_transient(tmp_path):
    from rooster.models import ObserveRequest
    from rooster.watch import observe_command

    spec = _command_spec(tmp_path, ["/usr/bin/false"], success_patterns=["x"])
    with pytest.raises(AdapterError, match="exited 1"):
        observe_command(ObserveRequest(spec=spec, attempt=1), Settings.from_env())


def test_command_rejects_bad_regex(tmp_path):
    with pytest.raises(ValueError, match="invalid regex"):
        _command_spec(tmp_path, ["/bin/echo"], success_patterns=["("])
