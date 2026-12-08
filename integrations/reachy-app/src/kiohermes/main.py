"""Reachy SDK lifecycle wrapper around the existing Kiyo privacy supervisor."""
import os
import signal
import subprocess
import sys
import json
import socket
from pathlib import Path

from reachy_mini import ReachyMiniApp


class KioHermes(ReachyMiniApp):
    request_media_backend = 'no_media'
    dont_start_webserver = True
    custom_app_url = None

    @staticmethod
    def command():
        return [sys.executable, '-I', '-m', 'kiohermes.cli', 'serve']

    @staticmethod
    def external_runtime_running():
        path=Path.home()/'.local/state/kiohermes/control.sock'
        try:
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(.3)
                client.connect(str(path))
                client.sendall(b'{"method":"status","params":{}}\n')
                value=json.loads(client.recv(16384))
                return value.get('ok') is True
        except (OSError,ValueError):
            return False

    def run(self, reachy_mini, stop_event):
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
        env.pop('PYTHONPATH', None)
        env.pop('PYTHONHOME', None)
        env['KIYO_SUPERVISOR_FD'] = str(reader)
        try:
            process = subprocess.Popen(
                self.command(), stdin=subprocess.DEVNULL, env=env,
                pass_fds=(reader,), start_new_session=True,
            )
            os.close(reader)
            reader = None
            while not stop_event.wait(.1):
                result = process.poll()
                if result is not None:
                    if result:
                        raise RuntimeError(f'Kio-Hermes supervisor exited with code {result}')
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


if __name__ == '__main__':
    app = KioHermes()
    try:
        app.wrapped_run()
    except KeyboardInterrupt:
        app.stop()
