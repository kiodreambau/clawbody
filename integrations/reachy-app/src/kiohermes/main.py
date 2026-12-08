"""Reachy SDK lifecycle wrapper around the existing Kiyo privacy supervisor."""

import json
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
from threading import Event
from typing import Any

from reachy_mini import ReachyMiniApp


class KioHermes(ReachyMiniApp):
    """No-media SDK view that defers to the installed runtime owner."""

    request_media_backend = "no_media"
    dont_start_webserver = True
    custom_app_url = None

    @staticmethod
    def command() -> list[str]:
        """Prefer the explicitly installed runtime rather than the SDK apps venv."""
        path = Path.home() / ".config/kiohermes/desktop.json"
        python = sys.executable
        if path.exists():
            value = json.loads(path.read_text())
            selected = value.get("runtime_python") if isinstance(value, dict) else None
            if not isinstance(selected, str) or not Path(selected).is_absolute() or not os.access(selected, os.X_OK):
                raise RuntimeError("Configured runtime interpreter is missing or not executable")
            python = selected
        return [python, "-I", "-m", "kiohermes.cli", "serve"]

    @staticmethod
    def external_runtime_running() -> bool:
        """Check only private IPC; never acquire media or start a competing owner."""
        path = Path.home() / ".local/state/kiohermes/control.sock"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(0.3)
                client.connect(str(path))
                client.sendall(b'{"method":"status","params":{}}\n')
                value = json.loads(client.recv(16384))
                return value.get("ok") is True
        except (OSError, ValueError):
            return False

    def run(self, reachy_mini: Any, stop_event: Event) -> None:
        """Supervise only a child we own and reap it when the SDK view stops."""
        if stop_event.is_set():
            return
        if self.external_runtime_running():
            # A login-started runtime owns the device lifecycle. This SDK view
            # must neither launch a duplicate nor stop that independent owner.
            while not stop_event.wait(2):
                if not self.external_runtime_running():
                    return
            return
        reader, writer = os.pipe()
        process = None
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        env["KIYO_SUPERVISOR_FD"] = str(reader)
        try:
            process = subprocess.Popen(
                self.command(),
                stdin=subprocess.DEVNULL,
                env=env,
                pass_fds=(reader,),
                start_new_session=True,
            )
            os.close(reader)
            reader = None
            while not stop_event.wait(0.1):
                result = process.poll()
                if result is not None:
                    if result:
                        raise RuntimeError(f"Kio-Hermes supervisor exited with code {result}")
                    break
        finally:
            os.close(writer)
            if reader is not None:
                os.close(reader)
            if process is not None:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=2)


if __name__ == "__main__":
    app = KioHermes()
    try:
        app.wrapped_run()
    except KeyboardInterrupt:
        app.stop()
