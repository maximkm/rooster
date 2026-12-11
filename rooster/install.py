"""Preflighted, reversible macOS installation of the local-first backend."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Iterable

import tomlkit

from . import LEGACY_MCP_NAME, MCP_NAME, __version__
from .adapters.registry import AdapterRegistry, sha256_file
from .backend import (
    LEGACY_LABELS,
    TEMPORAL_LABEL,
    WORKER_LABEL,
    ensure_backend,
    inspect_backend,
    launchd_loaded,
)
from .redaction import redact_text
from .settings import Settings, default_data_dir, legacy_data_dir, legacy_log_dir

LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
MIN_CODEX_VERSION = (0, 147, 0)
SKILL_NAME = MCP_NAME
DEFAULT_RELEASE_RETENTION = 2
GENERATED_SOURCE_DIRS = frozenset(
    {
        "__pycache__",
        ".git",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        "build",
        "dist",
    }
)


@dataclass(frozen=True)
class InstallResult:
    release_id: str
    release_dir: str
    launcher: str
    backend_ready: bool
    mcp_registered: bool
    skill_registered: bool
    config_backup: str | None
    pruned_release_ids: tuple[str, ...]
    reclaimed_bytes: int
    cleanup_warning: str | None
    migrated_from: str | None = None


@dataclass(frozen=True)
class PruneResult:
    applied: bool
    kept_release_ids: tuple[str, ...]
    removed_release_ids: tuple[str, ...]
    reclaimed_bytes: int


@dataclass(frozen=True)
class _FileSnapshot:
    path: Path
    content: bytes | None
    mode: int | None


@dataclass(frozen=True)
class _SymlinkSnapshot:
    path: Path
    target: str | None


def source_project_dir() -> Path:
    candidate = Path(__file__).resolve().parents[1]
    if (candidate / "pyproject.toml").is_file():
        return candidate
    for parent in Path(__file__).resolve().parents:
        packaged = parent / "source" / "rooster"
        if (packaged / "pyproject.toml").is_file():
            return packaged
    return candidate


def _source_files(root: Path) -> list[Path]:
    result = []
    for file_path in root.rglob("*"):
        if not file_path.is_file():
            continue
        if any(
            part in GENERATED_SOURCE_DIRS or part.endswith(".egg-info")
            for part in file_path.parts
        ):
            continue
        if file_path.suffix in {".pyc", ".pyo"}:
            continue
        result.append(file_path)
    return sorted(result)


def source_digest(project_dir: Path) -> str:
    digest = hashlib.sha256()
    for file_path in _source_files(project_dir):
        digest.update(str(file_path.relative_to(project_dir)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _remove_generated_build_artifacts(package_root: Path) -> None:
    for directory in (package_root / "build", package_root / "dist"):
        shutil.rmtree(directory, ignore_errors=True)
    for directory in package_root.glob("*.egg-info"):
        if directory.is_dir():
            shutil.rmtree(directory)


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def _config_path() -> Path:
    return _codex_home() / "config.toml"


def _global_skill_path() -> Path:
    return _codex_home() / "skills" / SKILL_NAME


def _stable_skill_source(settings: Settings) -> Path:
    return settings.data_dir / "current" / "source" / "rooster" / "skills" / SKILL_NAME


def _skill_bundle_is_complete(skill_dir: Path) -> bool:
    skill_file = skill_dir / "SKILL.md"
    metadata_file = skill_dir / "agents" / "openai.yaml"
    if not skill_file.is_file() or not metadata_file.is_file():
        return False
    try:
        skill_text = skill_file.read_text(encoding="utf-8")
        metadata_text = metadata_file.read_text(encoding="utf-8")
    except OSError:
        return False
    return (
        skill_text.startswith("---\n")
        and f"\nname: {SKILL_NAME}\n" in skill_text
        and f'value: "{SKILL_NAME}"' in metadata_text
        and 'transport: "stdio"' in metadata_text
    )


def _nearest_existing_parent(path: Path) -> Path:
    candidate = path.expanduser()
    if candidate.exists() and not candidate.is_dir():
        candidate = candidate.parent
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def _require_creatable(path: Path, label: str, errors: list[str]) -> None:
    parent = _nearest_existing_parent(path)
    if not parent.is_dir():
        errors.append(f"{label} has no existing directory ancestor: {path}")
    elif not os.access(parent, os.W_OK | os.X_OK):
        errors.append(f"{label} is not creatable below: {parent}")


def _read_codex_version(codex_bin: str) -> tuple[tuple[int, int, int], str]:
    result = subprocess.run(
        [codex_bin, "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=10,
        check=False,
    )
    text = result.stdout.decode("utf-8", errors="replace").strip()
    match = re.fullmatch(r"codex-cli (\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?", text)
    if result.returncode != 0 or match is None:
        raise RuntimeError("unable to determine Codex CLI semantic version")
    return (int(match[1]), int(match[2]), int(match[3])), text


def _resolve_binary(label: str, executable: str) -> str | None:
    resolved = shutil.which(executable)
    if resolved:
        return resolved
    if label == "temporal":
        for candidate in (
            Path.home() / ".local" / "bin" / "temporal",
            Path("/opt/homebrew/bin/temporal"),
            Path("/usr/local/bin/temporal"),
        ):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def _preflight(
    project_dir: Path, settings: Settings, *, register_codex: bool = True
) -> dict[str, str]:
    errors = []
    if sys.platform != "darwin":
        errors.append("v1 global installer supports macOS launchd only")
    if not project_dir.is_dir() or not (project_dir / "pyproject.toml").is_file():
        errors.append(f"rooster source is incomplete: {project_dir}")
    binaries: dict[str, str] = {}
    required_binaries: list[tuple[str, str]] = [
        ("temporal", "temporal"),
        ("launchctl", "launchctl"),
    ]
    if register_codex:
        required_binaries.append(("codex", settings.codex_bin))
    for label, executable in required_binaries:
        resolved = _resolve_binary(label, executable)
        if not resolved:
            errors.append(f"required binary {label!r} is missing: {executable}")
        else:
            binaries[label] = resolved
    if "codex" in binaries:
        try:
            version, rendered_version = _read_codex_version(binaries["codex"])
            binaries["codex_version"] = rendered_version
            if version < MIN_CODEX_VERSION:
                errors.append(
                    "Codex CLI 0.147.0 or newer is required for App Server wake; "
                    "run `codex update` explicitly"
                )
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            errors.append(redact_text(exc))
    lock_file = project_dir / "requirements.lock.txt"
    if not lock_file.is_file():
        errors.append(f"dependency lock is missing: {lock_file}")
    skill_source = project_dir / "skills" / SKILL_NAME
    if not _skill_bundle_is_complete(skill_source):
        errors.append(f"Rooster skill bundle is incomplete: {skill_source}")
    creatable_targets: list[tuple[Path, str]] = [
        (settings.data_dir, "data directory"),
        (settings.log_dir, "log directory"),
        (settings.registry_file, "adapter registry"),
        (LAUNCH_AGENTS, "LaunchAgents directory"),
    ]
    if register_codex:
        config_file = _config_path()
        if config_file.exists():
            try:
                tomlkit.parse(config_file.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"Codex config is not parseable TOML: {redact_text(exc)}")
        creatable_targets.extend(
            [
                (_config_path(), "Codex config"),
                (_global_skill_path(), "Codex skill registration"),
            ]
        )
        skill_path = _global_skill_path()
        if skill_path.exists() and not skill_path.is_symlink():
            errors.append(
                f"Codex skill path exists and is not a managed symlink: {skill_path}"
            )
        elif skill_path.is_symlink():
            expected = str(_stable_skill_source(settings))
            if os.readlink(skill_path) != expected:
                errors.append(
                    f"Codex skill path points to an unmanaged target: {skill_path}"
                )
    for target, label in creatable_targets:
        _require_creatable(target, label, errors)
    if errors:
        raise RuntimeError("preflight failed:\n- " + "\n- ".join(errors))
    return binaries


def preflight_install(
    project_dir: Path | None = None,
    settings: Settings | None = None,
    *,
    register_codex: bool = True,
) -> dict[str, object]:
    """Validate the complete install input without writing any local state."""
    project_dir = (project_dir or source_project_dir()).expanduser().resolve()
    settings = settings or Settings.from_env()
    binaries = _preflight(project_dir, settings, register_codex=register_codex)
    return {
        "ready": True,
        "source_root": str(project_dir),
        "source_sha256": source_digest(project_dir),
        "data_dir": str(settings.data_dir),
        "log_dir": str(settings.log_dir),
        "config_file": str(_config_path()),
        "register_codex": register_codex,
        "binaries": binaries,
    }


def preflight_runtime(settings: Settings | None = None) -> dict[str, object]:
    """Validate the active immutable release without assuming a source checkout."""
    settings = settings or Settings.from_env()
    errors: list[str] = []
    current = settings.data_dir / "current"
    release_dir: Path | None = None
    manifest: dict[str, object] = {}

    try:
        release_dir = current.resolve(strict=True)
        if not release_dir.is_dir():
            errors.append(f"active release is not a directory: {release_dir}")
    except OSError as exc:
        errors.append(f"active release is unavailable: {redact_text(exc)}")

    project_dir = release_dir / "source" / "rooster" if release_dir else None
    if release_dir is not None:
        manifest_file = release_dir / "release.json"
        try:
            parsed = json.loads(manifest_file.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("release manifest must be an object")
            manifest = parsed
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            errors.append(f"release manifest is invalid: {redact_text(exc)}")

    if project_dir is not None:
        if not project_dir.is_dir() or not (project_dir / "pyproject.toml").is_file():
            errors.append(f"packaged rooster source is incomplete: {project_dir}")
        lock_file = project_dir / "requirements.lock.txt"
        if not lock_file.is_file():
            errors.append(f"packaged dependency lock is missing: {lock_file}")
        skill_source = project_dir / "skills" / SKILL_NAME
        if not _skill_bundle_is_complete(skill_source):
            errors.append(f"packaged Codex skill is incomplete: {skill_source}")
        if not errors:
            expected_digest = manifest.get("source_sha256")
            actual_digest = source_digest(project_dir)
            if expected_digest != actual_digest:
                errors.append("active release source does not match release manifest")

    if release_dir is not None:
        expected_prefix = (release_dir / "venv").resolve()
        if Path(sys.prefix).resolve() != expected_prefix:
            errors.append("runtime interpreter is outside the active release venv")

    dependencies: dict[str, str] = {}
    for package, expected in (("fastmcp", "4.2.8"), ("temporalio", "1.38.0")):
        try:
            actual = metadata.version(package)
            dependencies[package] = actual
            if actual != expected:
                errors.append(
                    f"runtime dependency {package} is {actual}, expected {expected}"
                )
        except metadata.PackageNotFoundError:
            errors.append(f"runtime dependency {package} is missing")

    binaries: dict[str, str] = {"python": sys.executable}
    for label, executable in (
        ("temporal", "temporal"),
        ("launchctl", "launchctl"),
    ):
        resolved = _resolve_binary(label, executable)
        if not resolved:
            errors.append(f"required binary {label!r} is missing: {executable}")
        else:
            binaries[label] = resolved

    config_file = _config_path()
    launcher = settings.launcher
    skill_path = _global_skill_path()
    codex_configured = False
    if config_file.is_file():
        try:
            parsed_cfg = tomlkit.parse(config_file.read_text(encoding="utf-8"))
            servers = parsed_cfg.get("mcp_servers")
            codex_configured = isinstance(servers, Mapping) and MCP_NAME in servers
        except (OSError, ValueError):
            codex_configured = True
    if skill_path.exists() or skill_path.is_symlink():
        codex_configured = True

    codex_resolved = _resolve_binary("codex", settings.codex_bin)
    if codex_resolved:
        binaries["codex"] = codex_resolved
        try:
            version, rendered_version = _read_codex_version(codex_resolved)
            binaries["codex_version"] = rendered_version
            if codex_configured and version < MIN_CODEX_VERSION:
                errors.append("Codex CLI 0.147.0 or newer is required")
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            if codex_configured:
                errors.append(redact_text(exc))
    elif codex_configured:
        errors.append(f"required binary 'codex' is missing: {settings.codex_bin}")

    if codex_configured:
        try:
            document = tomlkit.parse(config_file.read_text(encoding="utf-8"))
            servers = document.get("mcp_servers")
            entry = servers.get(MCP_NAME) if isinstance(servers, Mapping) else None
            if not isinstance(entry, Mapping):
                errors.append(f"global MCP registration {MCP_NAME} is missing")
            elif (
                entry.get("command") != str(launcher)
                or list(entry.get("args", [])) != ["mcp"]
                or entry.get("enabled", True) is not True
            ):
                errors.append("global MCP registration does not target the stable launcher")
        except (OSError, ValueError) as exc:
            errors.append(f"Codex config is unavailable or invalid: {redact_text(exc)}")

        expected_skill_source = _stable_skill_source(settings)
        if not skill_path.is_symlink():
            errors.append(f"global Codex skill registration is missing: {skill_path}")
        elif os.readlink(skill_path) != str(expected_skill_source):
            errors.append("global Codex skill does not target the stable release path")
        else:
            try:
                resolved_skill = skill_path.resolve(strict=True)
                expected_resolved = expected_skill_source.resolve(strict=True)
                if resolved_skill != expected_resolved:
                    errors.append("global Codex skill resolves outside the active release")
                elif not _skill_bundle_is_complete(resolved_skill):
                    errors.append("global Codex skill bundle is incomplete")
            except OSError as exc:
                errors.append(f"global Codex skill is unavailable: {redact_text(exc)}")

    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        errors.append(f"stable launcher is unavailable: {launcher}")
    if errors:
        raise RuntimeError("runtime preflight failed:\n- " + "\n- ".join(errors))
    return {
        "ready": True,
        "release_dir": str(release_dir),
        "source_sha256": manifest.get("source_sha256"),
        "launcher": str(launcher),
        "config_file": str(config_file),
        "skill_dir": str(skill_path),
        "dependencies": dependencies,
        "binaries": binaries,
    }


def _copy_release(project_dir: Path, settings: Settings, digest: str) -> Path:
    release_id = f"{__version__}-{digest[:12]}"
    releases_dir = settings.data_dir / "releases"
    release_dir = releases_dir / release_id
    if release_dir.exists():
        manifest = release_dir / "release.json"
        try:
            recorded = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"existing release is not verifiable: {redact_text(exc)}"
            ) from exc
        if recorded.get("source_sha256") != digest:
            raise RuntimeError(
                "existing immutable release digest does not match its manifest"
            )
        return release_dir

    releases_dir.mkdir(parents=True, exist_ok=True)
    staging = releases_dir / f".staging-{release_id}-{uuid.uuid4().hex}"
    try:
        shutil.copytree(
            project_dir,
            staging / "source" / "rooster",
            ignore=shutil.ignore_patterns(
                *GENERATED_SOURCE_DIRS,
                "*.pyc",
                "*.pyo",
                "*.egg-info",
            ),
        )
        # The installer's own interpreter passed preflight; `python3` from PATH
        # may be an unrelated conda/x86 build without wheels for the lock.
        python_bin = sys.executable
        subprocess.run(
            [python_bin, "-m", "venv", str(staging / "venv")], check=True, timeout=120
        )
        pip_env = os.environ.copy()
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "http_proxy",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
        ):
            pip_env.pop(key, None)
        pip = staging / "venv" / "bin" / "python"
        subprocess.run(
            [
                str(pip),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "-r",
                str(staging / "source" / "rooster" / "requirements.lock.txt"),
            ],
            check=True,
            timeout=600,
            env=pip_env,
        )
        subprocess.run(
            [
                str(pip),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-deps",
                str(staging / "source" / "rooster"),
            ],
            check=True,
            timeout=300,
            env=pip_env,
        )
        _remove_generated_build_artifacts(staging / "source" / "rooster")
        release_manifest = {
            "schema_version": 1,
            "version": __version__,
            "source_sha256": digest,
            "created_at": time.time(),
        }
        (staging / "release.json").write_text(
            json.dumps(release_manifest, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(staging, release_dir)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return release_dir


def _switch_current(settings: Settings, release_dir: Path) -> str | None:
    current = settings.data_dir / "current"
    old_target = (
        str(current.resolve()) if current.is_symlink() or current.exists() else None
    )
    temporary = settings.data_dir / f".current-{uuid.uuid4().hex}"
    temporary.symlink_to(release_dir)
    os.replace(temporary, current)
    return old_target


def _restore_current(settings: Settings, old_target: str | None) -> None:
    current = settings.data_dir / "current"
    if old_target is None:
        current.unlink(missing_ok=True)
        return
    temporary = settings.data_dir / f".current-rollback-{uuid.uuid4().hex}"
    temporary.symlink_to(old_target)
    os.replace(temporary, current)


def _write_launcher(settings: Settings) -> Path:
    bin_dir = settings.data_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    launcher = settings.launcher
    content = (
        f'#!/bin/sh\nexec "{settings.data_dir}/current/venv/bin/python" '
        '-I -m rooster.cli "$@"\n'
    )
    fd, temp_name = tempfile.mkstemp(prefix=".rooster.", dir=bin_dir)
    try:
        os.fchmod(fd, 0o755)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, launcher)
    finally:
        try:
            Path(temp_name).unlink()
        except FileNotFoundError:
            pass
    return launcher


def _write_registry(settings: Settings, release_dir: Path) -> None:
    settings.ensure_runtime_dirs()
    if settings.registry_file.exists():
        document = tomlkit.parse(settings.registry_file.read_text(encoding="utf-8"))
    else:
        document = tomlkit.document()
    document["schema_version"] = 1
    adapters = document.get("adapters")
    if adapters is None or not hasattr(adapters, "add"):
        adapters = tomlkit.table()
        document["adapters"] = adapters
    template_root = release_dir / "source" / "rooster" / "templates"
    home_root = [str(Path.home().resolve())]
    any_root = ["/"]
    builtin_templates: tuple[tuple[str, str, list[str], list[str]], ...] = (
        ("http-json", "http_json.py", ["ROOSTER_HTTP_ALLOW_PRIVATE"], any_root),
        ("log-regex", "log_regex.py", [], home_root),
        (
            "jira-issue",
            "jira_issue.py",
            [
                "JIRA_URL",
                "JIRA_PERSONAL_TOKEN",
                "JIRA_PERSONAL_TOKEN_COMMAND",
                "ROOSTER_JIRA_ALLOWED_HOSTS",
                "REQUESTS_CA_BUNDLE",
                "SSL_CERT_FILE",
            ],
            any_root,
        ),
        ("file-change", "file_change.py", [], home_root),
        (
            "github-pr",
            "github_pr.py",
            ["GH_BIN", "GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR"],
            any_root,
        ),
        (
            "github-actions",
            "github_actions.py",
            ["GH_BIN", "GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR"],
            any_root,
        ),
        ("process-exit", "process_exit.py", [], home_root),
        ("endpoint-ready", "endpoint_ready.py", ["ROOSTER_HTTP_ALLOW_PRIVATE"], any_root),
        ("git-ref", "git_ref.py", ["GIT_BIN", "SSH_AUTH_SOCK"], home_root),
        ("k8s-job", "k8s_job.py", ["KUBECTL_BIN", "KUBECONFIG"], any_root),
    )
    for name, filename, env_vars, cwd_roots in builtin_templates:
        executable = template_root / filename
        if not executable.is_file():
            raise RuntimeError(f"built-in adapter template is missing: {executable}")
        executable.chmod(0o755)
        entry = tomlkit.table()
        entry["executable"] = str(executable)
        entry["sha256"] = sha256_file(executable)
        entry["allowed_cwd_roots"] = list(cwd_roots)
        entry["env_vars"] = list(env_vars)
        adapters[name] = entry
    _atomic_text(settings.registry_file, tomlkit.dumps(document), mode=0o600)
    AdapterRegistry(settings.registry_file).read()


def register_adapter(
    *,
    name: str,
    executable: Path,
    allowed_cwd_roots: Iterable[Path],
    env_vars: Iterable[str],
    settings: Settings | None = None,
) -> None:
    settings = settings or Settings.from_env()
    resolved = executable.expanduser().resolve(strict=True)
    roots = [root.expanduser().resolve(strict=True) for root in allowed_cwd_roots]
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ValueError("adapter executable must exist and be executable")
    if not roots or not all(root.is_dir() for root in roots):
        raise ValueError("all allowed cwd roots must be existing directories")
    current = (
        tomlkit.parse(settings.registry_file.read_text(encoding="utf-8"))
        if settings.registry_file.exists()
        else tomlkit.document()
    )
    current["schema_version"] = 1
    adapters = current.get("adapters")
    if adapters is None or not hasattr(adapters, "add"):
        adapters = tomlkit.table()
        current["adapters"] = adapters
    entry = tomlkit.table()
    entry["executable"] = str(resolved)
    entry["sha256"] = sha256_file(resolved)
    entry["allowed_cwd_roots"] = [str(root) for root in roots]
    entry["env_vars"] = list(env_vars)
    adapters[name] = entry
    _atomic_text(settings.registry_file, tomlkit.dumps(current), mode=0o600)
    AdapterRegistry(settings.registry_file).get(name)


def _plist_payloads(
    settings: Settings, launcher: Path, temporal_bin: str
) -> dict[str, dict]:
    settings.ensure_runtime_dirs()
    common = {
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "ThrottleInterval": 5,
    }
    temporal = {
        **common,
        "Label": TEMPORAL_LABEL,
        "ProgramArguments": [
            temporal_bin,
            "server",
            "start-dev",
            "--db-filename",
            str(settings.state_dir / "temporal.db"),
            "--ip",
            "127.0.0.1",
            "--port",
            "7233",
            "--ui-ip",
            "127.0.0.1",
            "--ui-port",
            "8233",
            "--metrics-port",
            "9465",
            "--namespace",
            settings.temporal_namespace,
            "--sqlite-pragma",
            "journal_mode=WAL",
            "--sqlite-pragma",
            "synchronous=FULL",
            "--log-format",
            "json",
            "--log-level",
            "warn",
        ],
        "StandardOutPath": str(settings.log_dir / "temporal.stdout.log"),
        "StandardErrorPath": str(settings.log_dir / "temporal.stderr.log"),
    }
    worker_path_parts = [
        p
        for p in (
            str(Path.home() / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            os.environ.get("PATH", ""),
        )
        if p
    ]
    worker_env: dict[str, str] = {
        "ROOSTER_DATA_DIR": str(settings.data_dir),
        "ROOSTER_LOG_DIR": str(settings.log_dir),
        "ROOSTER_TEMPORAL_TARGET": settings.temporal_target,
        "ROOSTER_TEMPORAL_NAMESPACE": settings.temporal_namespace,
        "ROOSTER_TASK_QUEUE": settings.task_queue,
        "PATH": ":".join(dict.fromkeys(":".join(worker_path_parts).split(":"))),
    }
    for passthrough_var in (
        "JIRA_URL",
        "JIRA_PERSONAL_TOKEN_COMMAND",
        "ROOSTER_JIRA_ALLOWED_HOSTS",
        "ROOSTER_HTTP_ALLOW_PRIVATE",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_FILE",
        "ROOSTER_YQL_ALLOWED_PROXIES",
        "ROOSTER_YQL_DEFAULT_PROXY",
        "ROOSTER_YQL_ALLOWED_PROXY_SUFFIXES",
        "ROOSTER_YQL_UI_URL_TEMPLATE",
        "ROOSTER_YT_BIN",
        "ROOSTER_CLAUDE_BIN",
        "ROOSTER_CODEX_BIN",
        "ROOSTER_CODEX_WAKE_MODE",
        "ROOSTER_EVENTS_ALLOW_PRIVATE_CALLBACKS",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "GH_BIN",
        "GH_CONFIG_DIR",
        "GIT_BIN",
        "KUBECTL_BIN",
        "KUBECONFIG",
    ):
        val = os.environ.get(passthrough_var)
        if val:
            worker_env[passthrough_var] = val
    worker = {
        **common,
        "Label": WORKER_LABEL,
        "ProgramArguments": [str(launcher), "worker"],
        "EnvironmentVariables": worker_env,
        "StandardOutPath": str(settings.log_dir / "worker.stdout.log"),
        "StandardErrorPath": str(settings.log_dir / "worker.stderr.log"),
    }
    return {TEMPORAL_LABEL: temporal, WORKER_LABEL: worker}


def _write_plists(payloads: dict[str, dict]) -> dict[str, Path]:
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    result = {}
    for label, payload in payloads.items():
        destination = LAUNCH_AGENTS / f"{label}.plist"
        fd, temp_name = tempfile.mkstemp(prefix=f".{label}.", dir=LAUNCH_AGENTS)
        try:
            with os.fdopen(fd, "wb") as stream:
                plistlib.dump(payload, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, destination)
        finally:
            try:
                Path(temp_name).unlink()
            except FileNotFoundError:
                pass
        result[label] = destination
    return result


def _bootout(label: str) -> None:
    subprocess.run(
        ["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )


def _bootstrap(plist_file: Path) -> None:
    last_stderr = b""
    for attempt in range(5):
        result = subprocess.run(
            ["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
        if result.returncode == 0 or launchd_loaded(plist_file.stem):
            return
        last_stderr = result.stderr
        time.sleep(0.25 * (attempt + 1))
    raise RuntimeError(
        f"launchctl bootstrap failed for {plist_file.name}: "
        f"{redact_text(last_stderr.decode('utf-8', errors='replace'))}"
    )


# A Temporal dev server cold start was observed at ~30 s on 2026-10-22.
HEALTH_TIMEOUT_SEC = 90


def _wait_unloaded(labels: Iterable[str], timeout_sec: float = 15) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not any(launchd_loaded(label) for label in labels):
            return
        time.sleep(0.1)


def _reload_services(
    plists: dict[str, Path], *, heartbeat_file: Path | None = None
) -> None:
    _bootout(WORKER_LABEL)
    _bootout(TEMPORAL_LABEL)
    _wait_unloaded((WORKER_LABEL, TEMPORAL_LABEL))
    if heartbeat_file is not None:
        heartbeat_file.unlink(missing_ok=True)
    _bootstrap(plists[TEMPORAL_LABEL])
    _bootstrap(plists[WORKER_LABEL])


def _atomic_text(file_path: Path, content: str, *, mode: int | None = None) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{file_path.name}.", dir=file_path.parent)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, file_path)
    finally:
        try:
            Path(temp_name).unlink()
        except FileNotFoundError:
            pass


def _snapshot_file(file_path: Path) -> _FileSnapshot:
    if not file_path.exists():
        return _FileSnapshot(file_path, None, None)
    stat = file_path.stat()
    return _FileSnapshot(file_path, file_path.read_bytes(), stat.st_mode & 0o777)


def _restore_file(snapshot: _FileSnapshot) -> None:
    if snapshot.content is None:
        snapshot.path.unlink(missing_ok=True)
        return
    snapshot.path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{snapshot.path.name}.rollback.", dir=snapshot.path.parent
    )
    try:
        if snapshot.mode is not None:
            os.fchmod(fd, snapshot.mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(snapshot.content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, snapshot.path)
    finally:
        try:
            Path(temp_name).unlink()
        except FileNotFoundError:
            pass


def _snapshot_symlink(path: Path) -> _SymlinkSnapshot:
    if path.is_symlink():
        return _SymlinkSnapshot(path, os.readlink(path))
    if path.exists():
        raise RuntimeError(f"refusing to replace non-symlink path: {path}")
    return _SymlinkSnapshot(path, None)


def _restore_symlink(snapshot: _SymlinkSnapshot) -> None:
    if snapshot.path.exists() and not snapshot.path.is_symlink():
        raise RuntimeError(
            f"refusing to replace non-symlink path during rollback: {snapshot.path}"
        )
    snapshot.path.unlink(missing_ok=True)
    if snapshot.target is None:
        return
    snapshot.path.parent.mkdir(parents=True, exist_ok=True)
    temporary = snapshot.path.parent / f".{SKILL_NAME}-rollback-{uuid.uuid4().hex}"
    temporary.symlink_to(snapshot.target)
    os.replace(temporary, snapshot.path)


def _register_skill(settings: Settings) -> Path:
    source = _stable_skill_source(settings)
    if not _skill_bundle_is_complete(source):
        raise RuntimeError(f"active release Codex skill is incomplete: {source}")
    destination = _global_skill_path()
    expected_target = str(source)
    if destination.is_symlink():
        if os.readlink(destination) == expected_target:
            return destination
        raise RuntimeError(
            f"refusing to replace unmanaged Codex skill symlink: {destination}"
        )
    if destination.exists():
        raise RuntimeError(
            f"refusing to replace existing Codex skill directory: {destination}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.parent / f".{SKILL_NAME}-{uuid.uuid4().hex}"
    temporary.symlink_to(expected_target)
    os.replace(temporary, destination)
    return destination


def _remove_skill_registration(settings: Settings) -> None:
    destination = _global_skill_path()
    if destination.is_symlink() and os.readlink(destination) == str(
        _stable_skill_source(settings)
    ):
        destination.unlink()


def _register_mcp(launcher: Path, codex_bin: str | None = None) -> str | None:
    config_file = _config_path()
    config_file.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    original = _snapshot_file(config_file)
    if config_file.exists():
        backup = config_file.with_name(
            f"config.toml.rooster-backup-{int(time.time())}-{uuid.uuid4().hex[:8]}"
        )
        shutil.copy2(config_file, backup)
        content = config_file.read_text(encoding="utf-8")
        document = tomlkit.parse(content)
    else:
        document = tomlkit.document()
    servers = document.get("mcp_servers")
    if servers is None or not hasattr(servers, "add"):
        servers = tomlkit.table()
        document["mcp_servers"] = servers
    entry = tomlkit.table()
    entry["command"] = str(launcher)
    entry["args"] = ["mcp"]
    entry["env_vars"] = [
        "CODEX_THREAD_ID",
        "CODEX_PERMISSION_PROFILE",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
    ]
    entry["startup_timeout_sec"] = 20
    entry["tool_timeout_sec"] = 60
    entry["enabled"] = True
    servers[MCP_NAME] = entry
    rendered = tomlkit.dumps(document)
    tomlkit.parse(rendered)
    try:
        _atomic_text(config_file, rendered, mode=0o600)
        resolved_codex = codex_bin or shutil.which("codex") or "codex"
        result = subprocess.run(
            [resolved_codex, "mcp", "get", MCP_NAME, "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "Codex rejected the MCP config: "
                f"{redact_text(result.stderr.decode('utf-8', errors='replace'))}"
            )
        try:
            parsed = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("codex mcp get returned malformed JSON") from exc
        if parsed.get("name") != MCP_NAME or not parsed.get("enabled", False):
            raise RuntimeError(f"codex mcp get did not confirm enabled {MCP_NAME}")
    except Exception:
        _restore_file(original)
        raise
    return str(backup) if backup else None


def _remove_mcp_registration(
    name: str = MCP_NAME, launcher: Path | None = None
) -> None:
    """Remove our Codex MCP entry; with `launcher`, only if it targets it."""
    config_file = _config_path()
    if not config_file.exists():
        return
    document = tomlkit.parse(config_file.read_text(encoding="utf-8"))
    servers = document.get("mcp_servers")
    if servers is not None and name in servers:
        if launcher is not None and servers[name].get("command") != str(launcher):
            return
        del servers[name]
        _atomic_text(config_file, tomlkit.dumps(document), mode=0o600)


def _release_allocated_bytes(release_dir: Path) -> int:
    total = release_dir.lstat().st_blocks * 512
    for entry in release_dir.rglob("*"):
        total += entry.lstat().st_blocks * 512
    return total


def _release_inventory(settings: Settings) -> tuple[Path, list[tuple[Path, float]]]:
    releases_dir = (settings.data_dir / "releases").resolve()
    current = (settings.data_dir / "current").resolve(strict=True)
    if current.parent != releases_dir:
        raise RuntimeError("active release is outside the managed releases directory")

    inventory: list[tuple[Path, float]] = []
    for candidate in releases_dir.iterdir():
        if candidate.name.startswith("."):
            continue
        if candidate.is_symlink() or not candidate.is_dir():
            raise RuntimeError(f"unexpected release entry: {candidate}")
        if candidate.resolve(strict=True).parent != releases_dir:
            raise RuntimeError(f"release escapes managed directory: {candidate}")
        manifest_file = candidate / "release.json"
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"release manifest is invalid: {candidate.name}"
            ) from exc
        if not isinstance(manifest, dict):
            raise RuntimeError(f"release manifest is not an object: {candidate.name}")
        version = manifest.get("version")
        digest = manifest.get("source_sha256")
        created_at = manifest.get("created_at")
        if (
            not isinstance(version, str)
            or not isinstance(digest, str)
            or len(digest) != 64
            or candidate.name != f"{version}-{digest[:12]}"
            or not isinstance(created_at, (int, float))
        ):
            raise RuntimeError(
                f"release manifest identity is invalid: {candidate.name}"
            )
        inventory.append((candidate, float(created_at)))
    if current not in {path for path, _ in inventory}:
        raise RuntimeError("active release is missing from release inventory")
    return current, inventory


def prune_releases(
    *,
    settings: Settings | None = None,
    keep: int = DEFAULT_RELEASE_RETENTION,
    apply: bool = False,
) -> PruneResult:
    """Plan or apply bounded retention for verified immutable releases."""
    if keep < 1:
        raise ValueError("release retention must keep at least the active release")
    settings = settings or Settings.from_env()
    current, inventory = _release_inventory(settings)
    newest_others = sorted(
        (
            (candidate, created_at)
            for candidate, created_at in inventory
            if candidate != current
        ),
        key=lambda item: item[1],
        reverse=True,
    )
    ordered = [current, *(candidate for candidate, _ in newest_others)]
    kept = ordered[:keep]
    removed = ordered[keep:]
    reclaimed_bytes = sum(_release_allocated_bytes(path) for path in removed)

    if apply:
        releases_dir = (settings.data_dir / "releases").resolve()
        for candidate in removed:
            if (
                candidate == current
                or candidate.is_symlink()
                or candidate.resolve(strict=True).parent != releases_dir
            ):
                raise RuntimeError(f"refusing unsafe release removal: {candidate}")
            shutil.rmtree(candidate)

    return PruneResult(
        applied=apply,
        kept_release_ids=tuple(path.name for path in kept),
        removed_release_ids=tuple(path.name for path in removed),
        reclaimed_bytes=reclaimed_bytes,
    )


def install_global(
    project_dir: Path | None = None,
    settings: Settings | None = None,
    *,
    keep_releases: int = DEFAULT_RELEASE_RETENTION,
    register_codex: bool = True,
) -> InstallResult:
    project_dir = (project_dir or source_project_dir()).expanduser().resolve()
    settings = settings or Settings.from_env()
    legacy = _legacy_install_dir(settings)
    if settings.disabled_marker.exists() or (
        legacy is not None and (legacy / "DISABLED").exists()
    ):
        raise RuntimeError(
            "backend is disabled; explicitly enable it before installing"
        )
    binaries = _preflight(project_dir, settings, register_codex=register_codex)
    migrated_from = migrate_legacy_install(settings)
    digest = source_digest(project_dir)
    release_dir = _copy_release(project_dir, settings, digest)
    launcher_path = settings.launcher
    plist_paths = {
        TEMPORAL_LABEL: LAUNCH_AGENTS / f"{TEMPORAL_LABEL}.plist",
        WORKER_LABEL: LAUNCH_AGENTS / f"{WORKER_LABEL}.plist",
    }
    snapshots = [
        _snapshot_file(launcher_path),
        _snapshot_file(settings.registry_file),
        _snapshot_file(settings.disabled_marker),
        *(_snapshot_file(path) for path in plist_paths.values()),
    ]
    skill_snapshot = _snapshot_symlink(_global_skill_path()) if register_codex else None
    previous_temporal_loaded = launchd_loaded(TEMPORAL_LABEL)
    previous_worker_loaded = launchd_loaded(WORKER_LABEL)
    settings.ensure_runtime_dirs()
    old_target = _switch_current(settings, release_dir)
    backup: str | None = None
    try:
        launcher = _write_launcher(settings)
        _write_registry(settings, release_dir)
        plists = _write_plists(
            _plist_payloads(settings, launcher, binaries["temporal"])
        )
        _reload_services(plists, heartbeat_file=settings.worker_heartbeat)
        status = ensure_backend(settings, timeout_sec=HEALTH_TIMEOUT_SEC)
        if not status.ready:
            raise RuntimeError(
                f"installed backend failed health check: {status.detail}"
            )
        if register_codex:
            _register_skill(settings)
            backup = _register_mcp(launcher, binaries["codex"])
    except Exception as exc:
        _bootout(WORKER_LABEL)
        _bootout(TEMPORAL_LABEL)
        _restore_current(settings, old_target)
        for snapshot in snapshots:
            _restore_file(snapshot)
        if skill_snapshot is not None:
            _restore_symlink(skill_snapshot)
        # Bootstrapping while launchd still unloads fails with EIO; that used to
        # be swallowed and left the previous backend stopped.
        _wait_unloaded((WORKER_LABEL, TEMPORAL_LABEL))
        try:
            if previous_temporal_loaded and plist_paths[TEMPORAL_LABEL].exists():
                _bootstrap(plist_paths[TEMPORAL_LABEL])
            if previous_worker_loaded and plist_paths[WORKER_LABEL].exists():
                _bootstrap(plist_paths[WORKER_LABEL])
        except Exception as restart_error:
            exc.add_note(
                "rollback restored files but could not restart the previous "
                f"backend ({redact_text(restart_error)}); run `rooster enable`"
            )
        raise
    cleanup_warning = None
    pruned_release_ids: tuple[str, ...] = ()
    reclaimed_bytes = 0
    try:
        prune_result = prune_releases(
            settings=settings,
            keep=keep_releases,
            apply=True,
        )
        pruned_release_ids = prune_result.removed_release_ids
        reclaimed_bytes = prune_result.reclaimed_bytes
    except (OSError, RuntimeError, ValueError) as exc:
        cleanup_warning = redact_text(exc)

    return InstallResult(
        release_id=release_dir.name,
        release_dir=str(release_dir),
        launcher=str(launcher),
        backend_ready=True,
        mcp_registered=register_codex,
        skill_registered=register_codex,
        config_backup=backup,
        pruned_release_ids=pruned_release_ids,
        reclaimed_bytes=reclaimed_bytes,
        cleanup_warning=cleanup_warning,
        migrated_from=migrated_from,
    )


def _legacy_install_dir(settings: Settings) -> Path | None:
    """The pre-rename directory, only for the default (non-overridden) layout."""
    if settings.data_dir != default_data_dir():
        return None
    legacy = legacy_data_dir()
    return legacy if legacy.is_dir() else None


def migrate_legacy_install(settings: Settings) -> str | None:
    """Move a pre-rename "Codex Monitor" installation into Rooster's paths.

    Runs once, after preflight: the legacy services are stopped, the data
    directory (Temporal SQLite, registry, releases, coordination state) and
    logs are renamed in place, and only registrations that still target the
    legacy launcher are removed. Temporal names are untouched, so running
    monitors continue under the new worker. Returns the migrated directory.
    """
    legacy = _legacy_install_dir(settings)
    if legacy is None:
        return None
    if settings.data_dir.exists():
        raise RuntimeError(
            f"both {legacy} and {settings.data_dir} exist; refusing to merge "
            "installations automatically"
        )
    legacy_launcher = legacy / "bin" / LEGACY_MCP_NAME
    for label in LEGACY_LABELS:
        _bootout(label)
    _wait_unloaded(LEGACY_LABELS)
    if any(launchd_loaded(label) for label in LEGACY_LABELS):
        raise RuntimeError("legacy Codex Monitor services did not stop")
    settings.data_dir.parent.mkdir(parents=True, exist_ok=True)
    os.rename(legacy, settings.data_dir)
    current = settings.data_dir / "current"
    if current.is_symlink():
        target = os.readlink(current)
        if target.startswith(str(legacy) + os.sep):
            temporary = settings.data_dir / f".current-migrate-{uuid.uuid4().hex}"
            temporary.symlink_to(str(settings.data_dir) + target[len(str(legacy)) :])
            os.replace(temporary, current)
    # The old launcher runs the old package from the old path; it cannot work.
    (settings.data_dir / "bin" / LEGACY_MCP_NAME).unlink(missing_ok=True)
    legacy_logs = legacy_log_dir()
    if legacy_logs.is_dir():
        # Preflight may already have created an empty new log directory.
        if settings.log_dir.is_dir() and not any(settings.log_dir.iterdir()):
            settings.log_dir.rmdir()
        if not settings.log_dir.exists():
            os.rename(legacy_logs, settings.log_dir)
    for label in LEGACY_LABELS:
        (LAUNCH_AGENTS / f"{label}.plist").unlink(missing_ok=True)
    _remove_mcp_registration(LEGACY_MCP_NAME, legacy_launcher)
    for skill in (
        _codex_home() / "skills" / LEGACY_MCP_NAME,
        settings.claude_config_dir / "skills" / LEGACY_MCP_NAME,
    ):
        if skill.is_symlink() and os.readlink(skill).startswith(str(legacy) + os.sep):
            skill.unlink()
    entry = _claude_mcp_entry(LEGACY_MCP_NAME)
    if entry is not None and entry.get("command") == str(legacy_launcher):
        _run_claude_mcp(settings, "remove", "--scope", "user", LEGACY_MCP_NAME)
    return str(legacy)


def disable_global(settings: Settings | None = None) -> None:
    settings = settings or Settings.from_env()
    settings.ensure_runtime_dirs()
    _atomic_text(settings.disabled_marker, "disabled by operator\n", mode=0o600)
    _bootout(WORKER_LABEL)
    _bootout(TEMPORAL_LABEL)


def enable_global(settings: Settings | None = None) -> None:
    settings = settings or Settings.from_env()
    temporal_plist = LAUNCH_AGENTS / f"{TEMPORAL_LABEL}.plist"
    worker_plist = LAUNCH_AGENTS / f"{WORKER_LABEL}.plist"
    if not temporal_plist.exists() or not worker_plist.exists():
        raise RuntimeError("launchd services are not installed; run rooster install")
    settings.disabled_marker.unlink(missing_ok=True)
    _reload_services({TEMPORAL_LABEL: temporal_plist, WORKER_LABEL: worker_plist})
    status = ensure_backend(settings, timeout_sec=HEALTH_TIMEOUT_SEC)
    if not status.ready:
        raise RuntimeError(f"backend did not become ready: {status.detail}")


def _claude_skill_path(settings: Settings) -> Path:
    return settings.claude_config_dir / "skills" / SKILL_NAME


def _claude_json_path() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    if configured:
        return Path(configured).expanduser() / ".claude.json"
    return Path.home() / ".claude.json"


def _claude_mcp_entry(name: str = MCP_NAME) -> dict | None:
    try:
        document = json.loads(_claude_json_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    servers = document.get("mcpServers") if isinstance(document, dict) else None
    entry = servers.get(name) if isinstance(servers, dict) else None
    return entry if isinstance(entry, dict) else None


def _run_claude_mcp(settings: Settings, *args: str) -> None:
    result = subprocess.run(
        [settings.claude_bin, "mcp", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"claude mcp {args[0]} failed: "
            f"{redact_text(result.stderr.decode('utf-8', errors='replace'))}"
        )


def install_claude(settings: Settings | None = None) -> dict[str, object]:
    """Register the active release with Claude Code (user-scope MCP + skill).

    Separate from the Codex transaction: the backend, launcher and release are
    shared, so this only adds a second host and never touches launchd.
    """
    settings = settings or Settings.from_env()
    launcher = settings.launcher
    if not launcher.is_file() or not (settings.data_dir / "current").is_dir():
        raise RuntimeError("no active release; run rooster install first")
    source = _stable_skill_source(settings)
    if not (source / "SKILL.md").is_file():
        raise RuntimeError(f"active release skill is incomplete: {source}")

    destination = _claude_skill_path(settings)
    skill_snapshot = _snapshot_symlink(destination)
    if destination.is_symlink():
        if os.readlink(destination) != str(source):
            raise RuntimeError(
                f"refusing to replace unmanaged Claude skill symlink: {destination}"
            )
    elif destination.exists():
        raise RuntimeError(
            f"refusing to replace existing Claude skill directory: {destination}"
        )
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.parent / f".{SKILL_NAME}-{uuid.uuid4().hex}"
        temporary.symlink_to(source)
        os.replace(temporary, destination)

    try:
        entry = _claude_mcp_entry()
        if entry is None:
            _run_claude_mcp(
                settings,
                "add",
                "--scope",
                "user",
                MCP_NAME,
                "--",
                str(launcher),
                "mcp",
            )
            entry = _claude_mcp_entry()
        if entry is None or entry.get("command") != str(launcher):
            raise RuntimeError(
                f"Claude Code MCP entry {MCP_NAME} exists but does not target "
                f"the stable launcher {launcher}; remove it with "
                f"`claude mcp remove --scope user {MCP_NAME}` and retry"
            )
    except Exception:
        _restore_symlink(skill_snapshot)
        raise
    return {
        "mcp_registered": True,
        "skill_dir": str(destination),
        "claude_bin": settings.claude_bin,
        "note": "Start a new Claude Code session to load the tools. Headless "
        "resume of closed sessions needs a logged-in claude CLI for the worker "
        "(set ROOSTER_CLAUDE_BIN in the worker plist if needed).",
    }


def uninstall_claude(settings: Settings | None = None) -> None:
    settings = settings or Settings.from_env()
    launcher = settings.launcher
    entry = _claude_mcp_entry()
    if entry is not None and entry.get("command") == str(launcher):
        _run_claude_mcp(settings, "remove", "--scope", "user", MCP_NAME)
    destination = _claude_skill_path(settings)
    if destination.is_symlink() and os.readlink(destination) == str(
        _stable_skill_source(settings)
    ):
        destination.unlink()


def _antigravity_skill_path(settings: Settings) -> Path:
    return settings.antigravity_skills_dir / SKILL_NAME


def _antigravity_mcp_config_path(settings: Settings) -> Path:
    return settings.antigravity_config_dir / "mcp_config.json"


def install_antigravity(settings: Settings | None = None) -> dict[str, object]:
    """Register the active release with Antigravity (global MCP + skill)."""
    settings = settings or Settings.from_env()
    launcher = settings.launcher
    if not launcher.is_file() or not (settings.data_dir / "current").is_dir():
        raise RuntimeError("no active release; run rooster install first")
    source = _stable_skill_source(settings)
    if not (source / "SKILL.md").is_file():
        raise RuntimeError(f"active release skill is incomplete: {source}")

    destination = _antigravity_skill_path(settings)
    skill_snapshot = _snapshot_symlink(destination)
    if destination.is_symlink():
        if os.readlink(destination) != str(source):
            raise RuntimeError(
                f"refusing to replace unmanaged Antigravity skill symlink: {destination}"
            )
    elif destination.exists():
        raise RuntimeError(
            f"refusing to replace existing Antigravity skill directory: {destination}"
        )
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.parent / f".{SKILL_NAME}-{uuid.uuid4().hex}"
        temporary.symlink_to(source)
        os.replace(temporary, destination)

    mcp_path = _antigravity_mcp_config_path(settings)
    mcp_snapshot: _FileSnapshot | None = None
    try:
        mcp_snapshot = _snapshot_file(mcp_path)
        if mcp_path.exists() and mcp_path.read_text(encoding="utf-8").strip():
            document = json.loads(mcp_path.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise RuntimeError(
                    f"Antigravity mcp_config.json must contain a JSON object: {mcp_path}"
                )
        else:
            document = {}
        servers = document.get("mcpServers")
        if servers is None:
            servers = {}
            document["mcpServers"] = servers
        if not isinstance(servers, dict):
            raise RuntimeError(
                f"Antigravity mcp_config.json mcpServers must be an object: {mcp_path}"
            )
        existing = servers.get(MCP_NAME)
        if existing is not None and not isinstance(existing, dict):
            raise RuntimeError(
                f"Antigravity MCP entry {MCP_NAME} must be a JSON object in {mcp_path}"
            )
        if (
            isinstance(existing, dict)
            and existing.get("command") not in {None, str(launcher)}
        ):
            raise RuntimeError(
                f"Antigravity MCP entry {MCP_NAME} exists but does not target "
                f"the stable launcher {launcher}; remove it from {mcp_path} and retry"
            )
        updated_entry = dict(existing) if isinstance(existing, dict) else {}
        updated_entry["command"] = str(launcher)
        updated_entry["args"] = ["mcp"]
        servers[MCP_NAME] = updated_entry
        mcp_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_text(
            mcp_path,
            json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )
    except Exception:
        if mcp_snapshot is not None:
            _restore_file(mcp_snapshot)
        _restore_symlink(skill_snapshot)
        raise

    return {
        "mcp_registered": True,
        "mcp_config_file": str(mcp_path),
        "skill_dir": str(destination),
        "note": (
            "Antigravity will pick up the rooster skill and MCP server in new "
            "conversations (or after reloading MCP servers). For in-session waits "
            "run `rooster watch` via background `run_command`; for durable Temporal "
            "monitors arm `rooster wait` in the background."
        ),
    }


def uninstall_antigravity(settings: Settings | None = None) -> None:
    settings = settings or Settings.from_env()
    launcher = settings.launcher
    mcp_path = _antigravity_mcp_config_path(settings)
    if mcp_path.is_file():
        try:
            raw = mcp_path.read_text(encoding="utf-8")
            document = json.loads(raw) if raw.strip() else None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            document = None
        if isinstance(document, dict) and isinstance(document.get("mcpServers"), dict):
            entry = document["mcpServers"].get(MCP_NAME)
            if isinstance(entry, dict) and entry.get("command") == str(launcher):
                del document["mcpServers"][MCP_NAME]
                _atomic_text(
                    mcp_path,
                    json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)
                    + "\n",
                    mode=0o600,
                )
    destination = _antigravity_skill_path(settings)
    if destination.is_symlink() and os.readlink(destination) == str(
        _stable_skill_source(settings)
    ):
        destination.unlink()


def uninstall_global(settings: Settings | None = None) -> None:
    settings = settings or Settings.from_env()
    disable_global(settings)
    _remove_mcp_registration()
    _remove_skill_registration(settings)
    try:
        uninstall_claude(settings)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    try:
        uninstall_antigravity(settings)
    except (OSError, RuntimeError):
        pass
    for label in (WORKER_LABEL, TEMPORAL_LABEL):
        (LAUNCH_AGENTS / f"{label}.plist").unlink(missing_ok=True)


def install_codex(settings: Settings | None = None) -> dict[str, object]:
    """Register Rooster MCP server and skill with Codex without reinstalling backend."""
    settings = settings or Settings.from_env()
    launcher = settings.launcher
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise RuntimeError(f"Rooster is not installed yet: {launcher}")
    resolved_codex = _resolve_binary("codex", settings.codex_bin)
    if not resolved_codex:
        raise RuntimeError(f"Codex CLI not found: {settings.codex_bin}")
    version, rendered_version = _read_codex_version(resolved_codex)
    if version < MIN_CODEX_VERSION:
        raise RuntimeError(
            "Codex CLI 0.147.0 or newer is required for App Server wake; "
            "run `codex update` explicitly"
        )
    skill_snapshot = _snapshot_symlink(_global_skill_path())
    try:
        _register_skill(settings)
        backup = _register_mcp(launcher, resolved_codex)
    except Exception:
        _restore_symlink(skill_snapshot)
        raise
    return {
        "mcp_registered": True,
        "codex_version": rendered_version,
        "mcp_config_file": str(_config_path()),
        "skill_dir": str(_global_skill_path()),
        "config_backup": backup,
    }


def uninstall_codex(settings: Settings | None = None) -> None:
    settings = settings or Settings.from_env()
    _remove_mcp_registration(launcher=settings.launcher)
    _remove_skill_registration(settings)


def installation_status(settings: Settings | None = None) -> dict[str, object]:
    settings = settings or Settings.from_env()
    status = inspect_backend(settings)
    current = settings.data_dir / "current"
    agy_skill = _antigravity_skill_path(settings)
    agy_mcp = _antigravity_mcp_config_path(settings)
    agy_mcp_registered = False
    if agy_mcp.is_file():
        try:
            doc = json.loads(agy_mcp.read_text(encoding="utf-8"))
            entry = (
                (doc.get("mcpServers") or {}).get(MCP_NAME)
                if isinstance(doc, dict)
                else None
            )
            agy_mcp_registered = isinstance(entry, dict) and entry.get("command") == str(
                settings.launcher
            )
        except (OSError, json.JSONDecodeError):
            agy_mcp_registered = False
    codex_mcp_registered = False
    if _config_path().is_file():
        try:
            codex_doc = tomlkit.parse(_config_path().read_text(encoding="utf-8"))
            servers = codex_doc.get("mcp_servers")
            entry = servers.get(MCP_NAME) if isinstance(servers, Mapping) else None
            codex_mcp_registered = (
                isinstance(entry, Mapping)
                and entry.get("command") == str(settings.launcher)
                and entry.get("enabled", True) is True
            )
        except (OSError, ValueError):
            codex_mcp_registered = False
    claude_skill = _claude_skill_path(settings)
    return {
        "backend": status.to_dict(),
        "data_dir": str(settings.data_dir),
        "current_release": str(current.resolve()) if current.exists() else None,
        "registry_file": str(settings.registry_file),
        "registry_exists": settings.registry_file.exists(),
        "mcp_config_file": str(_config_path()),
        "codex_mcp_registered": codex_mcp_registered,
        "skill_dir": str(_global_skill_path()),
        "skill_registered": (
            _global_skill_path().is_symlink()
            and os.readlink(_global_skill_path()) == str(_stable_skill_source(settings))
        ),
        "claude_skill_dir": str(claude_skill),
        "claude_skill_registered": (
            claude_skill.is_symlink()
            and os.readlink(claude_skill) == str(_stable_skill_source(settings))
        ),
        "antigravity_mcp_config_file": str(agy_mcp),
        "antigravity_mcp_registered": agy_mcp_registered,
        "antigravity_skill_dir": str(agy_skill),
        "antigravity_skill_registered": (
            agy_skill.is_symlink()
            and os.readlink(agy_skill) == str(_stable_skill_source(settings))
        ),
    }
