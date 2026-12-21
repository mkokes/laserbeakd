"""Data-root and directory layout resolution (cross-platform via platformdirs)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "laserbeakd"


def default_data_dir(
    system: str | None = None,
    env: dict[str, str] | None = None,
    home: str | os.PathLike | None = None,
) -> Path:
    """Per-OS durable data root, matching platformdirs' documented locations.

    Windows: %LOCALAPPDATA%\\laserbeakd (non-roaming, per-machine).
    Linux:   $XDG_DATA_HOME/laserbeakd or ~/.local/share/laserbeakd.
    macOS:   ~/Library/Application Support/laserbeakd.
    """
    env = dict(os.environ if env is None else env)
    system = system or ("Windows" if os.name == "nt" else "Linux")
    system = {"nt": "Windows", "posix": "Linux", "win32": "Windows"}.get(system, system)
    home_dir = Path(home) if home is not None else Path(
        env.get("USERPROFILE") or env.get("HOME") or str(Path.home())
    )
    if system == "Windows":
        base = env.get("LOCALAPPDATA") or str(home_dir / "AppData" / "Local")
        return Path(base) / APP_NAME
    if system == "Darwin":
        return home_dir / "Library" / "Application Support" / APP_NAME
    base = env.get("XDG_DATA_HOME") or str(home_dir / ".local" / "share")
    return Path(base) / APP_NAME


@dataclass(frozen=True)
class Roots:
    """Resolved data/config roots for one daemon instance."""

    data_dir: Path
    config_dir: Path

    @property
    def machines_dir(self) -> Path:
        return self.config_dir / "machines"

    @property
    def materials_dir(self) -> Path:
        return self.config_dir / "materials"

    @property
    def active_file(self) -> Path:
        return self.config_dir / "active.json"

    @property
    def incoming_dir(self) -> Path:
        return self.data_dir / "incoming"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    def ensure(self) -> Roots:
        for d in (
            self.config_dir,
            self.machines_dir,
            self.materials_dir,
            self.incoming_dir,
            self.jobs_dir,
            self.logs_dir,
            self.tmp_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
        return self


def resolve_roots(
    data_dir: str | os.PathLike | None = None,
    config_dir: str | os.PathLike | None = None,
    env: dict[str, str] | None = None,
    system: str | None = None,
) -> Roots:
    """Resolve data/config roots.

    Precedence for data root: explicit data_dir > LASERBEAKD_HOME > platformdirs default.
    Config root: explicit config_dir > <data root>/config.
    """
    env = dict(os.environ if env is None else env)
    env_home = env.get("LASERBEAKD_HOME", "").strip()
    if data_dir is not None:
        root = Path(data_dir).expanduser()
    elif env_home:
        root = Path(env_home).expanduser()
    else:
        root = default_data_dir(system=system, env=env).expanduser()
    if config_dir is not None:
        cfg = Path(config_dir).expanduser()
    else:
        cfg = root / "config"
    return Roots(data_dir=root, config_dir=cfg)
