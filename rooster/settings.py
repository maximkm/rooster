"""Runtime paths and process-level configuration."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from platformdirs import user_data_path, user_log_path

from . import APP_NAME, LEGACY_APP_NAME, NAMESPACE, TASK_QUEUE


def _env(name: str) -> str | None:
    """ROOSTER_<name>, falling back to the pre-rename CODEX_MONITOR_<name>."""
    return os.environ.get(f"ROOSTER_{name}") or os.environ.get(f"CODEX_MONITOR_{name}")


def _env_or(name: str, default: str) -> str:
    return _env(name) or default


DESKTOP_CODEX_BINARIES = (
    Path(
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app"
        "/Contents/MacOS/codex"
    ),
    Path("/Applications/ChatGPT.app/Contents/Resources/codex"),
)


def _default_codex_bin() -> str:
    configured = _env("CODEX_BIN")
    if configured:
        return configured
    inherited = os.environ.get("CODEX_CLI_PATH")
    if inherited:
        return inherited
    if sys.platform == "darwin":
        # The Desktop bundle tracks the models Desktop threads use; a PATH
        # `codex` can lag behind and fail resume/turn/start on newer models.
        for bundled in DESKTOP_CODEX_BINARIES:
            if bundled.is_file():
                return str(bundled)
    return shutil.which("codex") or "codex"


def _default_data_dir(app_name: str = APP_NAME) -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / app_name
    return Path(user_data_path(app_name, appauthor=False))


def _default_log_dir(app_name: str = APP_NAME) -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / app_name
    return Path(user_log_path(app_name, appauthor=False))


def default_data_dir() -> Path:
    return _default_data_dir()


def legacy_data_dir() -> Path:
    return _default_data_dir(LEGACY_APP_NAME)


def legacy_log_dir() -> Path:
    return _default_log_dir(LEGACY_APP_NAME)


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    state_dir: Path
    log_dir: Path
    registry_file: Path
    disabled_marker: Path
    ensure_lock: Path
    worker_heartbeat: Path
    wake_process_dir: Path
    adapter_runtime_dir: Path
    temporal_target: str
    temporal_namespace: str
    task_queue: str
    codex_bin: str
    yt_bin: str

    @classmethod
    def from_env(cls) -> Settings:
        data_dir = Path(_env("DATA_DIR") or _default_data_dir()).expanduser()
        log_dir = Path(_env("LOG_DIR") or _default_log_dir()).expanduser()
        state_dir = data_dir / "state"
        return cls(
            data_dir=data_dir,
            state_dir=state_dir,
            log_dir=log_dir,
            registry_file=Path(
                _env("ADAPTER_REGISTRY") or data_dir / "adapters.toml"
            ).expanduser(),
            disabled_marker=data_dir / "DISABLED",
            ensure_lock=state_dir / "ensure.lock",
            worker_heartbeat=state_dir / "worker-heartbeat.json",
            wake_process_dir=state_dir / "wake-processes",
            adapter_runtime_dir=state_dir / "adapter-runtime",
            temporal_target=_env_or("TEMPORAL_TARGET", "127.0.0.1:7233"),
            temporal_namespace=_env_or("TEMPORAL_NAMESPACE", NAMESPACE),
            task_queue=_env_or("TASK_QUEUE", TASK_QUEUE),
            codex_bin=_default_codex_bin(),
            yt_bin=_env("YT_BIN") or shutil.which("yt") or "yt",
        )

    def ensure_runtime_dirs(self) -> None:
        for directory in (
            self.data_dir,
            self.state_dir,
            self.log_dir,
            self.wake_process_dir,
            self.adapter_runtime_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        os.chmod(self.wake_process_dir, 0o700)
        os.chmod(self.adapter_runtime_dir, 0o700)

    @property
    def desktop_ipc_socket(self) -> Path:
        configured = _env("DESKTOP_IPC_SOCKET")
        if configured:
            return Path(configured).expanduser()
        return self.codex_home / "ipc" / "ipc.sock"

    @property
    def codex_home(self) -> Path:
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()

    @property
    def codex_global_state_file(self) -> Path:
        configured = _env("CODEX_GLOBAL_STATE")
        if configured:
            return Path(configured).expanduser()
        return self.codex_home / ".codex-global-state.json"

    @property
    def codex_wake_mode(self) -> str:
        """`steer` (default): Desktop steer/queue; `queue`: Desktop queue only; `app-server`: direct App Server (CLI-only)."""
        mode = (_env("CODEX_WAKE_MODE") or "steer").strip().lower()
        return mode if mode in {"steer", "queue", "app-server"} else "steer"

    @property
    def launcher(self) -> Path:
        return self.data_dir / "bin" / "rooster"

    @property
    def claude_bin(self) -> str:
        return _env("CLAUDE_BIN") or shutil.which("claude") or "claude"

    @property
    def claude_config_dir(self) -> Path:
        configured = os.environ.get("CLAUDE_CONFIG_DIR")
        return Path(configured or Path.home() / ".claude").expanduser()

    @property
    def claude_state_dir(self) -> Path:
        return self.state_dir / "claude-sessions"

    @property
    def antigravity_config_dir(self) -> Path:
        configured = _env("ANTIGRAVITY_CONFIG_DIR")
        return Path(configured or Path.home() / ".gemini" / "config").expanduser()

    @property
    def antigravity_skills_dir(self) -> Path:
        configured = _env("ANTIGRAVITY_SKILLS_DIR")
        return Path(configured or Path.home() / ".agents" / "skills").expanduser()

    @property
    def antigravity_state_dir(self) -> Path:
        return self.state_dir / "antigravity-sessions"

    @property
    def mcp_events_dir(self) -> Path:
        return self.state_dir / "mcp-events"

    @property
    def mcp_events_allow_private_callbacks(self) -> bool:
        return (_env("EVENTS_ALLOW_PRIVATE_CALLBACKS") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
