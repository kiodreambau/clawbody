"""Install the native menu-bar host and explicit, silent-at-boot LaunchAgents."""

import datetime
import importlib.resources
import os
import platform
import plistlib
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import atomic_json

LABEL = "local.kiohermes.desktop"
ROBOT_LABEL = "com.kiyo.reachy"


class ActivationError(RuntimeError):
    """Sanitized failure: files may be installed, but login activation is unconfirmed."""


def _backup(path: Path) -> None:
    if path.exists():
        suffix = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, path.with_name(path.name + ".backup-" + suffix))


def _prepare_installation(
    home: Path, python: Path, replace: bool, robot_python: Path | str | None, serial: str | None
) -> tuple[Path, Path, Path, Path | None]:
    """Validate destinations and interpreter before compiling or changing startup."""
    if not python.is_file():
        raise RuntimeError("Runtime Python executable is missing")
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    config_dir = home / ".config/kiohermes"
    config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not replace and ((agents / (LABEL + ".plist")).exists() or (config_dir / "desktop.json").exists()):
        raise RuntimeError("Existing installation requires --replace")
    app = home / "Applications/kiohermes.app"
    if app.exists() and not replace:
        raise RuntimeError("Existing app requires --replace")
    if bool(robot_python) != bool(serial):
        raise RuntimeError("Provide both --robot-python and --serial")
    if robot_python:
        robot_python = Path(os.path.abspath(os.path.expanduser(str(robot_python))))
        if not robot_python.is_file() or not Path(serial).exists():
            raise RuntimeError("Robot Python and exact serial device must exist")
        if not replace and (agents / (ROBOT_LABEL + ".plist")).exists():
            raise RuntimeError("Existing robot LaunchAgent requires --replace")
    checked = subprocess.run([str(python), "-I", "-m", "kiohermes.cli", "version"], capture_output=True, timeout=10)
    if checked.returncode:
        raise RuntimeError("Selected interpreter cannot run the installed kiohermes wheel")
    return agents, config_dir, app, robot_python or None


def _compile_host(config_dir: Path) -> Path:
    source = importlib.resources.files("kiohermes").joinpath("assets/KioHermesDesktop.swift").read_text()
    build = config_dir / "desktop-build"
    build.mkdir(mode=0o700, exist_ok=True)
    swift = build / "KioHermesDesktop.swift"
    swift.write_text(source)
    binary = build / "kiohermes-desktop"
    arch = "arm64" if platform.machine() == "arm64" else "x86_64"
    subprocess.run(
        ["/usr/bin/swiftc", "-target", arch + "-apple-macos14.0", str(swift), "-o", str(binary)],
        check=True,
        timeout=120,
    )
    return binary


def _install_bundle(app: Path, binary: Path) -> Path:
    contents = app / "Contents"
    macos = contents / "MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    shutil.copy2(binary, macos / "kiohermes-desktop")
    info = {
        "CFBundleExecutable": "kiohermes-desktop",
        "CFBundleIdentifier": "local.kiohermes.desktop",
        "CFBundleName": "kiohermes",
        "CFBundleDisplayName": "kiohermes",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "20001",
        "CFBundleShortVersionString": "0.2.0",
        "LSUIElement": True,
        "LSMinimumSystemVersion": "14.0",
        "NSMicrophoneUsageDescription": "Sprachsteuerung über OpenAI Realtime erst nach bewusstem Einschalten. Beim Start bleibt das Mikrofon aus.",
    }
    with (contents / "Info.plist").open("wb") as stream:
        plistlib.dump(info, stream)
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--sign", "-", str(app)], check=True, capture_output=True, timeout=20
    )
    subprocess.run(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], check=True, capture_output=True, timeout=20
    )
    return macos


def _persist_configuration(home: Path, config_dir: Path, python: Path) -> Path:
    desktop_config = config_dir / "desktop.json"
    _backup(desktop_config)
    atomic_json(desktop_config, {"runtime_python": str(python)})
    logs = home / "Library/Logs/KioHermes"
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ["desktop.log", "desktop.err.log", "robot.log", "robot.err.log"]:
        path = logs / name
        if not path.exists():
            path.touch(mode=0o600)
    return logs


def _launch_agent(
    label: str, arguments: list[str], logs: Path, log_name: str, environment: dict[str, str]
) -> dict[str, Any]:
    """Apply the same quiet-at-boot policy to both managed job definitions."""
    return {
        "Label": label,
        "ProgramArguments": arguments,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "Umask": 0o077,
        "StandardOutPath": str(logs / (log_name + ".log")),
        "StandardErrorPath": str(logs / (log_name + ".err.log")),
        "EnvironmentVariables": environment,
    }


def _build_jobs(
    home: Path, macos: Path, logs: Path, robot_python: Path | None, serial: str | None
) -> dict[str, dict[str, Any]]:
    environment = {
        "PATH": str(home / ".local/bin") + ":/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HF_HUB_OFFLINE": "1",
    }
    jobs = {LABEL: _launch_agent(LABEL, [str(macos / "kiohermes-desktop")], logs, "desktop", environment)}
    if robot_python:
        arguments = [
            str(robot_python),
            "-I",
            "-m",
            "reachy_mini.daemon.app.main",
            "--desktop-app-daemon",
            "--headless",
            "--serialport",
            serial,
            "--fastapi-host",
            "127.0.0.1",
            "--fastapi-port",
            "8000",
            "--no-media",
            "--no-wake-up-on-start",
            "--no-goto-sleep-on-stop",
            "--no-preload-datasets",
            "--dataset-update-interval",
            "0",
        ]
        jobs[ROBOT_LABEL] = _launch_agent(ROBOT_LABEL, arguments, logs, "robot", environment)
    return jobs


def _write_jobs(agents: Path, jobs: dict[str, dict[str, Any]]) -> None:
    for label, value in jobs.items():
        path = agents / (label + ".plist")
        _backup(path)
        with path.open("wb") as stream:
            plistlib.dump(value, stream)
        os.chmod(path, 0o600)


def _check_robot_owner() -> None:
    # Never kill a desktop-managed robot or a competing service implicitly.
    probe = socket.socket()
    probe.settimeout(0.2)
    in_use = probe.connect_ex(("127.0.0.1", 8000)) == 0
    probe.close()
    existing = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{ROBOT_LABEL}"], capture_output=True)
    if in_use and existing.returncode:
        raise RuntimeError(
            "Robot API port is occupied by another manager; stop it deliberately before activating robot LaunchAgent"
        )


def _activate_jobs(agents: Path, has_robot: bool) -> None:
    if has_robot:
        _check_robot_owner()
    order = ([ROBOT_LABEL] if has_robot else []) + [LABEL]
    try:
        for label in order:
            domain = f"gui/{os.getuid()}"
            subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True)
            subprocess.run(["launchctl", "enable", domain + "/" + label], check=True, capture_output=True)
            subprocess.run(
                ["launchctl", "bootstrap", domain, str(agents / (label + ".plist"))],
                check=True,
                capture_output=True,
            )
            subprocess.run(["launchctl", "print", domain + "/" + label], check=True, capture_output=True)
    except (subprocess.CalledProcessError, OSError):
        raise ActivationError(
            "LaunchAgent activation failed or was rejected; files are installed but activation is unconfirmed. "
            "Run the documented installer from the owner's external local shell. "
            "Do not bypass supervision with alternate verbs, wrappers or detached execution."
        ) from None


def install(
    python: Path | str,
    *,
    replace: bool = False,
    activate: bool = False,
    robot_python: Path | str | None = None,
    serial: str | None = None,
) -> dict[str, Any]:
    """Install the native host; activation is explicit and always boots audio off."""
    if sys.platform != "darwin" or os.geteuid() == 0:
        raise RuntimeError("Install as the logged-in macOS user, not root")
    home = Path.home()
    python = Path(os.path.abspath(os.path.expanduser(str(python))))
    agents, config_dir, app, robot_python = _prepare_installation(home, python, replace, robot_python, serial)
    binary = _compile_host(config_dir)
    macos = _install_bundle(app, binary)
    logs = _persist_configuration(home, config_dir, python)
    jobs = _build_jobs(home, macos, logs, robot_python, serial)
    _write_jobs(agents, jobs)
    if activate:
        _activate_jobs(agents, bool(robot_python))
    return {
        "app": str(app),
        "runtime_python": str(python),
        "launch_agents": [str(agents / (name + ".plist")) for name in jobs],
        "activated": activate,
        "audio_started": False,
        "antenna_control_enabled": False,
    }
