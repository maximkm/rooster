from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path

import pytest

from rooster.antigravity_transport import (
    antigravity_transport_snapshot,
    deliver_antigravity_batch,
    run_antigravity_waiter,
)
from rooster.ids import antigravity_conversation_id, antigravity_thread_id
from rooster.install import install_antigravity, uninstall_antigravity
from rooster.models import (
    DELIVERY_DELIVERED,
    DELIVERY_UNKNOWN,
    MonitorEvent,
    WakeBatch,
)
from rooster.settings import Settings
from rooster.wake import build_wake_prompt


def _settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    data = tmp_path / "data"
    state = data / "state"
    monkeypatch.setenv("ROOSTER_ANTIGRAVITY_CONFIG_DIR", str(tmp_path / "gemini-cfg"))
    monkeypatch.setenv("ROOSTER_ANTIGRAVITY_SKILLS_DIR", str(tmp_path / "agy-skills"))
    return Settings(
        data_dir=data,
        state_dir=state,
        log_dir=tmp_path / "logs",
        registry_file=data / "adapters.toml",
        disabled_marker=data / "DISABLED",
        ensure_lock=state / "ensure.lock",
        worker_heartbeat=state / "worker-heartbeat.json",
        wake_process_dir=state / "wake-processes",
        adapter_runtime_dir=state / "adapter-runtime",
        temporal_target="127.0.0.1:7233",
        temporal_namespace="codex-monitor",
        task_queue="codex-monitor-v1",
        codex_bin="/usr/bin/true",
        yt_bin="/usr/bin/true",
    )


def test_antigravity_waiter_delivery_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    conv_id = "00000000-0000-4000-8000-000000000001"
    thread_id = antigravity_thread_id(conv_id)
    assert antigravity_conversation_id(thread_id) == conv_id

    event = MonitorEvent(
        event_id="event:v1:deadbeef:1:succeeded",
        monitor_id="monitor:v1:deadbeef",
        thread_id=thread_id,
        kind="SUCCEEDED",
        observation="SUCCEEDED",
        summary="PROJ-10: new Jira comment",
        evidence={"author": "Bob"},
        source_url=None,
        observed_at="2026-12-08T13:30:00Z",
    )
    batch = WakeBatch(
        thread_id=thread_id,
        workspace_cwd=str(tmp_path),
        events=[event],
    )
    prompt = build_wake_prompt([event])

    # Without an armed waiter, delivery stays UNKNOWN and queues the batch
    unarmed = deliver_antigravity_batch(
        batch, conv_id, prompt, {event.event_id}, settings
    )
    assert unarmed.status == DELIVERY_UNKNOWN
    snap = antigravity_transport_snapshot(conv_id, settings)
    assert snap["waiter_armed"] is False
    assert snap["pending_batches"] == 1

    # Arm waiter in background thread -> immediately flushes queued batch
    output = io.StringIO()
    exit_codes: list[int] = []

    def run() -> None:
        exit_codes.append(
            run_antigravity_waiter(
                conv_id,
                settings,
                output=output,
                poll_interval_sec=0.1,
                timeout_sec=5.0,
            )
        )

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=5.0)
    assert exit_codes == [0]
    assert "[rooster:deadbeef.1]" in output.getvalue()

    # Retrying delivery now reconciles via ack file -> DELIVERED
    acked = deliver_antigravity_batch(
        batch, conv_id, prompt, {event.event_id}, settings
    )
    assert acked.status == DELIVERY_DELIVERED

    # Live delivery while waiter is armed
    event2 = MonitorEvent(
        event_id="event:v1:deadbeef:2:succeeded",
        monitor_id="monitor:v1:deadbeef",
        thread_id=thread_id,
        kind="SUCCEEDED",
        observation="SUCCEEDED",
        summary="PROJ-11: status changed",
        evidence={"status": "Done"},
        source_url=None,
        observed_at="2026-12-08T13:31:00Z",
    )
    batch2 = WakeBatch(
        thread_id=thread_id,
        workspace_cwd=str(tmp_path),
        events=[event2],
    )
    out2 = io.StringIO()
    waiter2 = threading.Thread(
        target=lambda: run_antigravity_waiter(
            conv_id, settings, output=out2, poll_interval_sec=0.1, timeout_sec=5.0
        ),
        daemon=True,
    )
    waiter2.start()
    time.sleep(0.2)
    live_res = deliver_antigravity_batch(
        batch2, conv_id, build_wake_prompt([event2]), {event2.event_id}, settings
    )
    waiter2.join(timeout=5.0)
    assert live_res.status == DELIVERY_DELIVERED
    assert "[rooster:deadbeef.2]" in out2.getvalue()


def test_install_and_uninstall_antigravity_preserves_other_mcp_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    # Create minimal active release structure
    release = settings.data_dir / "releases" / "0.7.0-test"
    skill_src = release / "source" / "rooster" / "skills" / "rooster"
    skill_src.mkdir(parents=True)
    (skill_src / "SKILL.md").write_text("---\nname: rooster\ndescription: test\n---\n", encoding="utf-8")
    (settings.data_dir / "current").symlink_to(release)
    settings.launcher.parent.mkdir(parents=True, exist_ok=True)
    settings.launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    settings.launcher.chmod(0o755)

    # Existing MCP config with another server must be preserved
    mcp_cfg = settings.antigravity_config_dir / "mcp_config.json"
    mcp_cfg.parent.mkdir(parents=True, exist_ok=True)
    mcp_cfg.write_text(
        json.dumps({"mcpServers": {"other": {"command": "/bin/echo"}}}),
        encoding="utf-8",
    )

    result = install_antigravity(settings)
    assert result["mcp_registered"] is True
    doc = json.loads(mcp_cfg.read_text(encoding="utf-8"))
    assert "other" in doc["mcpServers"]
    assert doc["mcpServers"]["rooster"] == {
        "command": str(settings.launcher),
        "args": ["mcp"],
    }
    skill_link = settings.antigravity_skills_dir / "rooster"
    assert skill_link.is_symlink()

    uninstall_antigravity(settings)
    doc_after = json.loads(mcp_cfg.read_text(encoding="utf-8"))
    assert "other" in doc_after["mcpServers"]
    assert "rooster" not in doc_after["mcpServers"]
    assert not skill_link.exists()
