"""Local configuration and credential loading; secrets never enter status output."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


@dataclass
class Config:
    """Loopback-only runtime settings; construction never opens media."""

    home: Path = field(default_factory=Path.home)
    state_dir: Path = field(default_factory=lambda: Path.home() / ".local/state/kiohermes")
    hermes_command: str = "hermes"
    daemon_url: str = "http://127.0.0.1:8000"
    realtime_model: str = "gpt-realtime-2.1"
    realtime_voice: str = "marin"
    device_name: str = "Reachy Mini Audio"
    manage_robot: bool = False

    def __post_init__(self) -> None:
        self.home = Path(self.home).expanduser().resolve()
        self.state_dir = Path(self.state_dir or self.home / ".local/state/kiohermes").expanduser().resolve()
        parsed = urlparse(self.daemon_url)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in ["127.0.0.1", "localhost", "::1"]
            or parsed.username
            or parsed.password
            or parsed.path not in ["", "/"]
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Robot API must be a plain loopback HTTP endpoint")
        self.daemon_url = self.daemon_url.rstrip("/")

    @property
    def socket_path(self) -> Path:
        """Return the private runtime socket path."""
        return self.state_dir / "control.sock"

    @property
    def secrets_file(self) -> Path:
        """Return the optional owner-only credential file path."""
        return self.home / ".config/kiohermes/secrets.env"

    @classmethod
    def load(cls, path: Path | str | None = None, state_dir: Path | str | None = None) -> Config:
        """Load supported settings without reading credentials or opening audio."""
        home = Path.home()
        path = Path(path or home / ".config/kiohermes/config.json").expanduser()
        values = {}
        if path.exists():
            values = read_json(path)
            if not isinstance(values, dict):
                raise ValueError("Configuration must be an object")
        allowed = {"hermes_command", "daemon_url", "realtime_model", "realtime_voice", "device_name", "manage_robot"}
        unknown = set(values) - allowed - {"state_dir"}
        if unknown:
            raise ValueError("Unsupported configuration keys: " + ",".join(sorted(unknown)))
        selected_state = state_dir or values.pop("state_dir", None)
        if selected_state is not None:
            values["state_dir"] = Path(selected_state)
        return cls(home=home, **values)


def read_json(path: Path | str) -> Any:
    """Read a bounded regular JSON file without following a symlink."""
    info = Path(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
        raise ValueError("Expected a bounded regular JSON file")
    return json.loads(Path(path).read_text())


def atomic_json(path: Path | str, value: Any) -> None:
    """Atomically replace owner-only JSON state without following a temp symlink."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(path.name + ".new")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def load_openai_key(config: Config) -> str | None:
    """Read an explicitly configured key, never exposing it in status."""
    for name in ["OPENAI_REALTIME_API_KEY", "OPENAI_API_KEY"]:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    path = config.secrets_file
    if path.exists():
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 16384
        ):
            raise ValueError("Credential file must be owned, regular and mode 0600")
        for line in path.read_text().splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() in ["OPENAI_REALTIME_API_KEY", "OPENAI_API_KEY"]:
                value = value.strip().strip("\"'")
                if value:
                    return value
    if os.uname().sysname == "Darwin":
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", "local.kiohermes.openai", "-w"],
            capture_output=True,
            timeout=5,
        )
        if result.returncode == 0:
            value = result.stdout.decode().strip()
            if value:
                return value
    return None
