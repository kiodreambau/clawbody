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


def _backup(path):
    if path.exists():
        suffix = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, path.with_name(path.name + ".backup-" + suffix))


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
    if not python.is_file():
        raise RuntimeError("Runtime Python executable is missing")
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    config_dir = home / ".config/kiohermes"
    config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    desktop_config = config_dir / "desktop.json"
    plist = agents / (LABEL + ".plist")
    if not replace and (plist.exists() or desktop_config.exists()):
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
    # Verify the installed wheel before changing login startup.
    checked = subprocess.run([str(python), "-I", "-m", "kiohermes.cli", "version"], capture_output=True, timeout=10)
    if checked.returncode:
        raise RuntimeError("Selected interpreter cannot run the installed kiohermes wheel")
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
    _backup(desktop_config)
    atomic_json(desktop_config, {"runtime_python": str(python)})
    logs = home / "Library/Logs/KioHermes"
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ["desktop.log", "desktop.err.log", "robot.log", "robot.err.log"]:
        path = logs / name
        if not path.exists():
            path.touch(mode=0o600)
    environment = {
        "PATH": str(home / ".local/bin") + ":/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HF_HUB_OFFLINE": "1",
    }
    jobs = {
        LABEL: {
            "Label": LABEL,
            "ProgramArguments": [str(macos / "kiohermes-desktop")],
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 30,
            "Umask": 0o077,
            "StandardOutPath": str(logs / "desktop.log"),
            "StandardErrorPath": str(logs / "desktop.err.log"),
            "EnvironmentVariables": environment,
        }
    }
    if robot_python:
        jobs[ROBOT_LABEL] = {
            "Label": ROBOT_LABEL,
            "ProgramArguments": [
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
            ],
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 30,
            "Umask": 0o077,
            "StandardOutPath": str(logs / "robot.log"),
            "StandardErrorPath": str(logs / "robot.err.log"),
            "EnvironmentVariables": environment,
        }
    for label, value in jobs.items():
        path = agents / (label + ".plist")
        _backup(path)
        with path.open("wb") as stream:
            plistlib.dump(value, stream)
        os.chmod(path, 0o600)
    if activate:
        # Never kill a desktop-managed robot or a competing service implicitly.
        if robot_python:
            probe = socket.socket()
            probe.settimeout(0.2)
            in_use = probe.connect_ex(("127.0.0.1", 8000)) == 0
            probe.close()
            existing = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{ROBOT_LABEL}"], capture_output=True)
            if in_use and existing.returncode:
                raise RuntimeError(
                    "Robot API port is occupied by another manager; stop it deliberately before activating robot LaunchAgent"
                )
        order = ([ROBOT_LABEL] if robot_python else []) + [LABEL]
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
    return {
        "app": str(app),
        "runtime_python": str(python),
        "launch_agents": [str(agents / (name + ".plist")) for name in jobs],
        "activated": activate,
        "audio_started": False,
        "antenna_control_enabled": False,
    }
