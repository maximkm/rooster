"""Read-only runtime view of the executable adapter allowlist."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

import tomllib

ADAPTER_NAME_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,63}")
ENV_NAME_PATTERN = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")


@dataclass(frozen=True)
class AdapterEntry:
    name: str
    executable: Path
    sha256: str
    allowed_cwd_roots: tuple[Path, ...]
    env_vars: tuple[str, ...]

    def verify(self, cwd: Path) -> tuple[Path, Path]:
        executable = self.executable.expanduser().resolve(strict=True)
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError(
                f"adapter {self.name!r} executable is not an executable file"
            )
        actual_hash = sha256_file(executable)
        if actual_hash != self.sha256:
            raise ValueError(
                f"adapter {self.name!r} executable hash changed; re-register it explicitly"
            )
        resolved_cwd = cwd.expanduser().resolve(strict=True)
        if not resolved_cwd.is_dir():
            raise ValueError("monitor cwd is not a directory")
        if not any(
            resolved_cwd == root or resolved_cwd.is_relative_to(root)
            for root in self.allowed_cwd_roots
        ):
            raise ValueError(
                f"monitor cwd is outside adapter {self.name!r} allowed roots"
            )
        return executable, resolved_cwd


def sha256_file(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class AdapterRegistry:
    def __init__(self, registry_file: Path) -> None:
        self.registry_file = registry_file

    def read(self) -> dict[str, AdapterEntry]:
        if not self.registry_file.exists():
            raise ValueError(f"adapter registry is missing: {self.registry_file}")
        with self.registry_file.open("rb") as stream:
            data = tomllib.load(stream)
        if data.get("schema_version") != 1:
            raise ValueError("adapter registry schema_version must be 1")
        raw_adapters = data.get("adapters")
        if not isinstance(raw_adapters, dict):
            raise ValueError("adapter registry must contain an [adapters] table")
        entries: dict[str, AdapterEntry] = {}
        for name, raw in raw_adapters.items():
            if not ADAPTER_NAME_PATTERN.fullmatch(name) or not isinstance(raw, dict):
                raise ValueError(f"invalid adapter registry entry {name!r}")
            executable_raw = raw.get("executable")
            sha256 = raw.get("sha256")
            roots_raw = raw.get("allowed_cwd_roots")
            env_raw = raw.get("env_vars", [])
            if not isinstance(executable_raw, str) or not isinstance(sha256, str):
                raise ValueError(
                    f"adapter {name!r} needs executable and sha256 strings"
                )
            if not re.fullmatch(r"[0-9a-f]{64}", sha256):
                raise ValueError(
                    f"adapter {name!r} sha256 must be 64 lowercase hex characters"
                )
            if (
                not isinstance(roots_raw, list)
                or not roots_raw
                or not all(isinstance(item, str) for item in roots_raw)
            ):
                raise ValueError(f"adapter {name!r} needs non-empty allowed_cwd_roots")
            if not isinstance(env_raw, list) or not all(
                isinstance(item, str) and ENV_NAME_PATTERN.fullmatch(item)
                for item in env_raw
            ):
                raise ValueError(f"adapter {name!r} has invalid env_vars")
            entries[name] = AdapterEntry(
                name=name,
                executable=Path(executable_raw),
                sha256=sha256,
                allowed_cwd_roots=tuple(
                    Path(item).expanduser().resolve() for item in roots_raw
                ),
                env_vars=tuple(env_raw),
            )
        return entries

    def get(self, name: str) -> AdapterEntry:
        if not ADAPTER_NAME_PATTERN.fullmatch(name):
            raise ValueError("adapter_name must match [a-z][a-z0-9-]{0,63}")
        entries = self.read()
        try:
            return entries[name]
        except KeyError as exc:
            raise ValueError(f"adapter {name!r} is not registered") from exc
