from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from rooster import install
from rooster.install import (
    _plist_payloads,
    _read_codex_version,
    _write_launcher,
    preflight_install,
    preflight_runtime,
    source_digest,
)
from rooster.settings import Settings


def settings_for(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "uncreated" / "data"
    state_dir = data_dir / "state"
    return Settings(
        data_dir=data_dir,
        state_dir=state_dir,
        log_dir=tmp_path / "uncreated" / "logs",
        registry_file=data_dir / "adapters.toml",
        disabled_marker=data_dir / "DISABLED",
        ensure_lock=state_dir / "ensure.lock",
        worker_heartbeat=state_dir / "worker-heartbeat.json",
        wake_process_dir=state_dir / "wake-processes",
        adapter_runtime_dir=state_dir / "adapter-runtime",
        temporal_target="127.0.0.1:7233",
        temporal_namespace="codex-monitor",
        task_queue="codex-monitor-v1",
        codex_bin="/usr/bin/true",
        yt_bin="/usr/bin/true",
    )


def write_skill_bundle(skill: Path) -> None:
    (skill / "agents").mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: rooster\ndescription: fixture\n---\n",
        encoding="utf-8",
    )
    (skill / "agents" / "openai.yaml").write_text(
        'dependencies:\n  tools:\n    - value: "rooster"\n      transport: "stdio"\n',
        encoding="utf-8",
    )


def write_release(
    settings: Settings,
    *,
    version: str,
    digest_char: str,
    created_at: float,
) -> Path:
    digest = digest_char * 64
    release = settings.data_dir / "releases" / f"{version}-{digest[:12]}"
    release.mkdir(parents=True)
    (release / "payload.bin").write_bytes(b"fixture")
    (release / "release.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "version": version,
                "source_sha256": digest,
                "created_at": created_at,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return release


def test_preflight_is_non_mutating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_for(tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "uncreated" / "codex-home"))
    observed_codex_paths: list[str] = []

    def version(codex_path: str) -> tuple[tuple[int, int, int], str]:
        observed_codex_paths.append(codex_path)
        return (0, 149, 0), "codex-cli 0.149.0"

    monkeypatch.setattr(install, "_read_codex_version", version)

    result = preflight_install(install.source_project_dir(), settings)

    assert result["ready"] is True
    assert result["binaries"]["codex"] == settings.codex_bin
    assert observed_codex_paths == [settings.codex_bin]
    assert not (tmp_path / "uncreated").exists()


def test_preflight_accepts_an_existing_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_for(tmp_path)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "fixture"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(
        install,
        "_read_codex_version",
        lambda _: ((0, 149, 0), "codex-cli 0.149.0"),
    )

    result = preflight_install(install.source_project_dir(), settings)

    assert result["ready"] is True


def test_runtime_preflight_validates_packaged_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_for(tmp_path)
    release = settings.data_dir / "releases" / "fixture"
    project = release / "source" / "rooster"
    project.mkdir(parents=True)
    (project / "pyproject.toml").write_text(
        "[project]\nname='fixture'\n", encoding="utf-8"
    )
    (project / "requirements.lock.txt").write_text("fastmcp==4.2.8\n", encoding="utf-8")
    skill = project / "skills" / "rooster"
    write_skill_bundle(skill)
    digest = source_digest(project)
    (release / "release.json").write_text(
        json.dumps({"schema_version": 1, "source_sha256": digest}) + "\n",
        encoding="utf-8",
    )
    (release / "venv").mkdir()
    settings.data_dir.mkdir(exist_ok=True)
    (settings.data_dir / "current").symlink_to(release)
    launcher = settings.data_dir / "bin" / "rooster"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "skills").mkdir()
    (codex_home / "skills" / "rooster").symlink_to(
        settings.data_dir / "current" / "source" / "rooster" / "skills" / "rooster"
    )
    (codex_home / "config.toml").write_text(
        "[mcp_servers.rooster]\n"
        f'command = "{launcher}"\n'
        'args = ["mcp"]\n'
        "enabled = true\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(install.sys, "prefix", str(release / "venv"))
    monkeypatch.setattr(
        install.sys, "executable", str(release / "venv" / "bin" / "python")
    )
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        install,
        "_read_codex_version",
        lambda _: ((0, 147, 0), "codex-cli 0.147.0"),
    )
    monkeypatch.setattr(
        install.metadata,
        "version",
        lambda package: {"fastmcp": "4.2.8", "temporalio": "1.38.0"}[package],
    )

    result = preflight_runtime(settings)

    assert result["ready"] is True
    assert result["source_sha256"] == digest
    assert result["skill_dir"] == str(codex_home / "skills" / "rooster")


def test_source_digest_ignores_generated_python_cache(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    before = source_digest(project)

    cache = project / "__pycache__"
    cache.mkdir()
    (cache / "main.cpython-314.pyc").write_bytes(b"generated")

    metadata_dir = project / "fixture.egg-info"
    metadata_dir.mkdir()
    (metadata_dir / "PKG-INFO").write_text("generated\n", encoding="utf-8")

    build_dir = project / "build" / "lib"
    build_dir.mkdir(parents=True)
    (build_dir / "main.py").write_text("generated\n", encoding="utf-8")

    for generated_dir_name in (".venv", ".git", ".ruff_cache", ".mypy_cache"):
        generated_dir = project / generated_dir_name
        generated_dir.mkdir()
        (generated_dir / "generated.txt").write_text("generated\n", encoding="utf-8")

    assert source_digest(project) == before


def test_release_pruning_keeps_active_and_newest_rollback(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    old = write_release(
        settings,
        version="0.1.0",
        digest_char="a",
        created_at=1.0,
    )
    active = write_release(
        settings,
        version="0.2.0",
        digest_char="b",
        created_at=2.0,
    )
    rollback = write_release(
        settings,
        version="0.3.0",
        digest_char="c",
        created_at=3.0,
    )
    (settings.data_dir / "current").symlink_to(active)

    planned = install.prune_releases(settings=settings, keep=2)

    assert planned.applied is False
    assert planned.kept_release_ids == (active.name, rollback.name)
    assert planned.removed_release_ids == (old.name,)
    assert planned.reclaimed_bytes > 0
    assert old.exists()

    applied = install.prune_releases(settings=settings, keep=2, apply=True)

    assert applied.applied is True
    assert applied.removed_release_ids == (old.name,)
    assert not old.exists()
    assert active.exists()
    assert rollback.exists()


def test_release_pruning_rejects_unverified_entry(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    active = write_release(
        settings,
        version="0.2.0",
        digest_char="b",
        created_at=2.0,
    )
    (settings.data_dir / "current").symlink_to(active)
    (settings.data_dir / "releases" / "unverified").mkdir()

    with pytest.raises(RuntimeError, match="manifest is invalid"):
        install.prune_releases(settings=settings, keep=1, apply=True)

    assert active.exists()


def test_launchd_temporal_is_loopback_persistent_and_worker_uses_launcher(
    tmp_path: Path,
) -> None:
    settings = settings_for(tmp_path)
    launcher = tmp_path / "rooster"
    payloads = _plist_payloads(settings, launcher, "/opt/homebrew/bin/temporal")
    temporal = payloads[install.TEMPORAL_LABEL]
    worker = payloads[install.WORKER_LABEL]

    arguments = temporal["ProgramArguments"]
    assert arguments[arguments.index("--ip") + 1] == "127.0.0.1"
    assert arguments[arguments.index("--ui-ip") + 1] == "127.0.0.1"
    assert arguments[arguments.index("--db-filename") + 1] == str(
        settings.state_dir / "temporal.db"
    )
    assert worker["ProgramArguments"] == [str(launcher), "worker"]


def test_stable_launcher_does_not_use_relocated_console_script(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)

    launcher = _write_launcher(settings)
    content = launcher.read_text(encoding="utf-8")

    assert '/current/venv/bin/python" -I -m rooster.cli' in content
    assert "/current/venv/bin/rooster" not in content


def test_global_skill_uses_stable_current_release_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_for(tmp_path)
    release = settings.data_dir / "releases" / "fixture"
    skill = release / "source" / "rooster" / "skills" / "rooster"
    write_skill_bundle(skill)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "current").symlink_to(release)
    codex_home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    registered = install._register_skill(settings)

    expected = (
        settings.data_dir / "current" / "source" / "rooster" / "skills" / "rooster"
    )
    assert registered == codex_home / "skills" / "rooster"
    assert registered.is_symlink()
    assert registered.readlink() == expected
    assert registered.resolve() == skill.resolve()
    assert install._register_skill(settings) == registered


def test_global_skill_registration_refuses_existing_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_for(tmp_path)
    release = settings.data_dir / "releases" / "fixture"
    skill = release / "source" / "rooster" / "skills" / "rooster"
    write_skill_bundle(skill)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "current").symlink_to(release)
    codex_home = tmp_path / "codex-home"
    destination = codex_home / "skills" / "rooster"
    destination.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    with pytest.raises(RuntimeError, match="existing Codex skill directory"):
        install._register_skill(settings)


def test_global_skill_symlink_snapshot_is_reversible(tmp_path: Path) -> None:
    destination = tmp_path / "skills" / "rooster"
    destination.parent.mkdir()
    destination.symlink_to("/previous/rooster")
    snapshot = install._snapshot_symlink(destination)
    destination.unlink()
    destination.symlink_to("/new/rooster")

    install._restore_symlink(snapshot)

    assert destination.is_symlink()
    assert destination.readlink() == Path("/previous/rooster")


def test_failed_codex_validation_restores_original_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    config = codex_home / "config.toml"
    original = b'model = "fixture"\n'
    config.write_bytes(original)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def rejected(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({"name": "wrong"}).encode(),
            stderr=b"",
        )

    monkeypatch.setattr(subprocess, "run", rejected)

    with pytest.raises(RuntimeError, match="did not confirm"):
        install._register_mcp(Path("/bin/echo"))

    assert config.read_bytes() == original


def test_launchd_bootstrap_retries_transient_eio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    def launchctl(
        *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        nonlocal attempts
        attempts += 1
        return subprocess.CompletedProcess(
            args=[],
            returncode=0 if attempts == 3 else 5,
            stdout=b"",
            stderr=b"transient EIO",
        )

    monkeypatch.setattr(subprocess, "run", launchctl)
    monkeypatch.setattr(install, "launchd_loaded", lambda _: False)
    monkeypatch.setattr(install.time, "sleep", lambda _: None)

    install._bootstrap(tmp_path / "com.openai.fixture.plist")

    assert attempts == 3


def test_codex_version_preflight_uses_semantic_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"codex-cli 0.147.0\n", stderr=b""
        ),
    )

    parsed, rendered = _read_codex_version("/usr/local/bin/codex")

    assert parsed == (0, 147, 0)
    assert rendered == "codex-cli 0.147.0"


def test_codex_version_preflight_accepts_bundled_prerelease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=b"codex-cli 0.149.0-alpha.4.3\n",
            stderr=b"",
        ),
    )

    parsed, rendered = _read_codex_version(
        "/Applications/ChatGPT.app/Contents/Resources/codex"
    )

    assert parsed == (0, 149, 0)
    assert rendered == "codex-cli 0.149.0-alpha.4.3"


def test_failed_upgrade_restarts_previously_loaded_services(tmp_path, monkeypatch):
    from rooster.backend import BackendStatus

    settings = settings_for(tmp_path)
    settings.ensure_runtime_dirs()
    old = settings.data_dir / "releases" / "old"
    new = settings.data_dir / "releases" / "new"
    old.mkdir(parents=True)
    new.mkdir()
    (settings.data_dir / "current").symlink_to(old)
    launch_agents = tmp_path / "LaunchAgents"
    launch_agents.mkdir()
    for label in (install.TEMPORAL_LABEL, install.WORKER_LABEL):
        (launch_agents / f"{label}.plist").write_bytes(b"previous")
    monkeypatch.setattr(install, "LAUNCH_AGENTS", launch_agents)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(
        install, "_preflight", lambda *a, **kw: {"temporal": "/bin/true", "codex": "/bin/true"}
    )
    monkeypatch.setattr(install, "_copy_release", lambda *_: new)
    monkeypatch.setattr(install, "_write_registry", lambda *_: None)
    monkeypatch.setattr(install, "_reload_services", lambda *a, **kw: None)
    monkeypatch.setattr(install, "_register_skill", lambda *_: None)
    monkeypatch.setattr(install, "launchd_loaded", lambda _: True)
    monkeypatch.setattr(install, "_wait_unloaded", lambda *a, **kw: None)
    healthy = BackendStatus(True, True, True, False, False, "ready")
    monkeypatch.setattr(install, "inspect_backend", lambda *_: healthy)
    monkeypatch.setattr(install, "ensure_backend", lambda *a, **kw: healthy)

    def fail_registration(*_):
        raise RuntimeError("registration rejected")

    monkeypatch.setattr(install, "_register_mcp", fail_registration)
    monkeypatch.setattr(install, "_bootout", lambda *_: None)
    restored = []
    monkeypatch.setattr(install, "_bootstrap", lambda path: restored.append(path.stem))
    with pytest.raises(RuntimeError, match="registration rejected"):
        install.install_global(tmp_path, settings)
    assert (settings.data_dir / "current").resolve() == old
    assert restored == [install.TEMPORAL_LABEL, install.WORKER_LABEL]


def test_install_cannot_clear_operator_disable(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_runtime_dirs()
    settings.disabled_marker.write_text("operator stop")
    monkeypatch.setattr(
        install, "_preflight", lambda *_: pytest.fail("must refuse before preparation")
    )
    with pytest.raises(RuntimeError, match="disabled"):
        install.install_global(tmp_path, settings)
    assert settings.disabled_marker.read_text() == "operator stop"


def test_service_reload_invalidates_previous_heartbeat(tmp_path, monkeypatch):
    heartbeat = tmp_path / "heartbeat.json"
    heartbeat.write_text("previous worker")
    monkeypatch.setattr(install, "_bootout", lambda *_: None)
    monkeypatch.setattr(install, "launchd_loaded", lambda _: False)

    def bootstrap(_):
        assert not heartbeat.exists()

    monkeypatch.setattr(install, "_bootstrap", bootstrap)
    install._reload_services(
        {
            install.TEMPORAL_LABEL: tmp_path / "temporal",
            install.WORKER_LABEL: tmp_path / "worker",
        },
        heartbeat_file=heartbeat,
    )


def test_launcher_cannot_import_a_shadow_package_from_workspace(tmp_path):
    import sys

    settings = settings_for(tmp_path)
    venv = settings.data_dir / "current" / "venv"
    venv.parent.mkdir(parents=True)
    venv.symlink_to(Path(sys.prefix))
    launcher = _write_launcher(settings)
    workspace = tmp_path / "workspace"
    package = workspace / "rooster"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        'raise RuntimeError("workspace package executed")'
    )
    result = subprocess.run(
        [str(launcher), "--help"],
        cwd=workspace,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "workspace package executed" not in result.stderr


def _claude_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    settings = settings_for(tmp_path)
    release = settings.data_dir / "releases" / "r1"
    write_skill_bundle(release / "source" / "rooster" / "skills" / "rooster")
    (settings.data_dir / "current").symlink_to(release)
    launcher = settings.data_dir / "bin" / "rooster"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n")
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    # Fake `claude mcp add/remove` that edits the user-scope config file.
    fake = tmp_path / "fake-claude"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "path = os.path.join(os.environ['CLAUDE_CONFIG_DIR'], '.claude.json')\n"
        "doc = json.load(open(path)) if os.path.exists(path) else {}\n"
        "servers = doc.setdefault('mcpServers', {})\n"
        "args = sys.argv[2:]\n"
        "if args[0] == 'add':\n"
        "    rest = args[args.index('--') + 1:]\n"
        "    servers[args[3]] = {'type': 'stdio', 'command': rest[0], 'args': rest[1:]}\n"
        "elif args[0] == 'remove':\n"
        "    servers.pop(args[-1], None)\n"
        "json.dump(doc, open(path, 'w'))\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("CODEX_MONITOR_CLAUDE_BIN", str(fake))
    config.mkdir()
    return settings


def test_install_claude_registers_mcp_and_skill_idempotently(tmp_path, monkeypatch):
    settings = _claude_release(tmp_path, monkeypatch)

    install.install_claude(settings)
    install.install_claude(settings)

    entry = install._claude_mcp_entry()
    assert entry is not None
    assert entry["command"] == str(settings.data_dir / "bin" / "rooster")
    assert entry["args"] == ["mcp"]
    skill = tmp_path / "claude" / "skills" / "rooster"
    assert skill.is_symlink()

    install.uninstall_claude(settings)
    assert install._claude_mcp_entry() is None
    assert not skill.exists()


def test_install_claude_refuses_foreign_entry_and_rolls_back_skill(
    tmp_path, monkeypatch
):
    settings = _claude_release(tmp_path, monkeypatch)
    (tmp_path / "claude" / ".claude.json").write_text(
        json.dumps({"mcpServers": {"rooster": {"command": "/other"}}})
    )

    with pytest.raises(RuntimeError, match="does not target"):
        install.install_claude(settings)

    assert not (tmp_path / "claude" / "skills" / "rooster").exists()


def test_legacy_install_migrates_state_and_registrations(tmp_path, monkeypatch):
    legacy = tmp_path / "Codex Monitor"
    (legacy / "releases" / "r1").mkdir(parents=True)
    (legacy / "state").mkdir()
    (legacy / "state" / "temporal.db").write_text("db")
    (legacy / "bin").mkdir()
    (legacy / "bin" / "codex-monitor").write_text("#!/bin/sh\n")
    (legacy / "current").symlink_to(legacy / "releases" / "r1")
    legacy_logs = tmp_path / "Logs" / "Codex Monitor"
    legacy_logs.mkdir(parents=True)
    settings = settings_for(tmp_path)
    settings = Settings(
        **{
            **settings.__dict__,
            "data_dir": tmp_path / "Rooster",
            "log_dir": tmp_path / "Logs" / "Rooster",
        }
    )
    codex_home = tmp_path / "codex-home"
    (codex_home / "skills").mkdir(parents=True)
    (codex_home / "skills" / "codex-monitor").symlink_to(legacy / "current" / "source")
    (codex_home / "config.toml").write_text(
        "[mcp_servers.codex-monitor]\n"
        f'command = "{legacy / "bin" / "codex-monitor"}"\n'
        '[mcp_servers.other]\ncommand = "/bin/other"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    launch_agents = tmp_path / "LaunchAgents"
    launch_agents.mkdir()
    legacy_plist = launch_agents / "com.openai.codex-monitor.worker.plist"
    legacy_plist.write_text("plist")
    booted_out = []
    monkeypatch.setattr(install, "LAUNCH_AGENTS", launch_agents)
    monkeypatch.setattr(install, "legacy_data_dir", lambda: legacy)
    monkeypatch.setattr(install, "legacy_log_dir", lambda: legacy_logs)
    monkeypatch.setattr(install, "default_data_dir", lambda: settings.data_dir)
    monkeypatch.setattr(install, "_bootout", booted_out.append)
    monkeypatch.setattr(install, "launchd_loaded", lambda _: False)

    assert install.migrate_legacy_install(settings) == str(legacy)

    assert not legacy.exists() and not legacy_logs.exists()
    assert (settings.data_dir / "state" / "temporal.db").read_text() == "db"
    assert (settings.data_dir / "current").resolve() == (
        settings.data_dir / "releases" / "r1"
    ).resolve()
    assert not (settings.data_dir / "bin" / "codex-monitor").exists()
    assert settings.log_dir.is_dir()
    assert set(booted_out) == set(install.LEGACY_LABELS)
    assert not legacy_plist.exists()
    config = (codex_home / "config.toml").read_text()
    assert "codex-monitor" not in config and "mcp_servers.other" in config
    assert not (codex_home / "skills" / "codex-monitor").is_symlink()
    # Idempotent: nothing left to migrate.
    assert install.migrate_legacy_install(settings) is None


def test_legacy_migration_ignores_overridden_data_dir(tmp_path, monkeypatch):
    legacy = tmp_path / "Codex Monitor"
    legacy.mkdir()
    monkeypatch.setattr(install, "legacy_data_dir", lambda: legacy)
    assert install.migrate_legacy_install(settings_for(tmp_path)) is None
    assert legacy.is_dir()
