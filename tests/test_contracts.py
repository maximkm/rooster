from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from rooster.ids import make_monitor_id, validate_thread_id
from rooster.process import run_capped_process
from rooster.redaction import redact_data, redact_text
from rooster.validation import (
    normalize_deadline,
    normalize_poll_interval,
    validate_config,
)

THREAD_ID = "019ff609-1838-7f90-a382-e6158c313054"


def test_monitor_id_is_stable_and_generation_is_explicit() -> None:
    first = make_monitor_id(
        thread_id=THREAD_ID,
        adapter_type="yql",
        adapter_name="yql",
        subject_id="query-1",
        generation=1,
    )
    assert first == make_monitor_id(
        thread_id=THREAD_ID,
        adapter_type="yql",
        adapter_name="yql",
        subject_id="query-1",
        generation=1,
    )
    assert first != make_monitor_id(
        thread_id=THREAD_ID,
        adapter_type="yql",
        adapter_name="yql",
        subject_id="query-1",
        generation=2,
    )


def test_thread_and_interval_validation_fail_closed() -> None:
    assert validate_thread_id(THREAD_ID) == THREAD_ID
    with pytest.raises(ValueError):
        validate_thread_id("short")
    for invalid in (True, 4, 3601):
        with pytest.raises(ValueError):
            normalize_poll_interval(invalid)  # type: ignore[arg-type]


def test_deadline_is_timezone_aware_and_bounded() -> None:
    now = datetime(2026, 8, 15, tzinfo=timezone.utc)
    assert normalize_deadline(None, now=now) == "2026-08-22T00:00:00Z"
    with pytest.raises(ValueError, match="timezone"):
        normalize_deadline("2026-08-16T00:00:00", now=now)
    with pytest.raises(ValueError, match="30 days"):
        normalize_deadline((now + timedelta(days=31)).isoformat(), now=now)


def test_secret_bearing_config_is_rejected() -> None:
    with pytest.raises(ValueError, match="secret-bearing"):
        validate_config({"api_key": "do-not-store"})
    with pytest.raises(ValueError, match="credentials"):
        validate_config({"url": "https://user:pass@example.test/status"})
    assert validate_config(
        {"env_headers": [{"name": "Authorization", "env": "SERVICE_TOKEN"}]}
    )


def test_redaction_is_recursive() -> None:
    value = redact_data({"nested": ["Authorization: abc", "token=def"]})
    assert "abc" not in str(value)
    assert "def" not in str(value)
    assert "REDACTED" in str(value)
    assert "secret-value" not in redact_text("password=secret-value")


def test_process_arguments_are_not_interpreted_by_a_shell(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    literal = f"$(touch {marker})"
    result = run_capped_process(["/bin/echo", literal])
    assert result.returncode == 0
    assert result.stdout.decode().strip() == literal
    assert not marker.exists()


def test_process_output_limit_is_enforced() -> None:
    result = run_capped_process(
        ["/usr/bin/yes", "x"],
        timeout_sec=5,
        max_stdout_bytes=1024,
        max_stderr_bytes=1024,
    )
    assert result.output_exceeded
    assert len(result.stdout) == 1024


def test_default_codex_bin_prefers_relocated_desktop_bundle(tmp_path, monkeypatch):
    from rooster import settings as settings_module

    new = tmp_path / "CodexCLI.app" / "codex"
    old = tmp_path / "Resources" / "codex"
    for path in (new, old):
        path.parent.mkdir(parents=True)
        path.write_text("")
    for name in ("ROOSTER_CODEX_BIN", "CODEX_MONITOR_CODEX_BIN", "CODEX_CLI_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings_module.sys, "platform", "darwin")
    monkeypatch.setattr(settings_module, "DESKTOP_CODEX_BINARIES", (new, old))
    assert settings_module._default_codex_bin() == str(new)
    new.unlink()
    assert settings_module._default_codex_bin() == str(old)
