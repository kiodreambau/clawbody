"""SDK adapter lifecycle checks with a synthetic subprocess, no robot hardware."""

import importlib.util
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


@unittest.skipUnless(importlib.util.find_spec("reachy_mini") is not None, "Optional Reachy SDK is not installed")
class AdapterTest(unittest.TestCase):
    def test_registered_app_requests_no_media_or_web_interface(self):
        from kiohermes.main import KioHermes

        self.assertEqual(KioHermes.request_media_backend, "no_media")
        self.assertTrue(KioHermes.dont_start_webserver)
        self.assertIsNone(KioHermes.custom_app_url)

    def test_stop_event_reaps_actual_subprocess(self):
        from kiohermes.main import KioHermes

        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "ready"
            code = f"import os,time; from pathlib import Path; Path({str(ready)!r}).write_text(str(os.getpid())); time.sleep(20)"
            app = object.__new__(KioHermes)
            app.command = lambda: [sys.executable, "-I", "-c", code]
            app.external_runtime_running = lambda: False
            stop = threading.Event()
            thread = threading.Thread(target=app.run, args=(None, stop))
            thread.start()
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                pid = int(ready.read_text())
            finally:
                stop.set()
                thread.join(timeout=4)
            self.assertFalse(thread.is_alive())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)


class InterpreterSelectionTest(unittest.TestCase):
    """The SDK environment need not carry the runtime's modern dependencies."""

    def test_existing_desktop_configuration_selects_versioned_runtime(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        path = Path(__file__).resolve().parents[1] / "src/kiohermes/main.py"
        spec = importlib.util.spec_from_file_location("fixture_adapter", path)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"reachy_mini": SimpleNamespace(ReachyMiniApp=object)}):
            spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            interpreter = home / "versioned-runtime/bin/python"
            interpreter.parent.mkdir(parents=True)
            interpreter.touch(mode=0o700)
            config = home / ".config/kiohermes/desktop.json"
            config.parent.mkdir(parents=True)
            config.write_text(__import__("json").dumps({"runtime_python": str(interpreter)}))
            with patch.object(module.Path, "home", return_value=home):
                self.assertEqual(module.KioHermes.command(), [str(interpreter), "-I", "-m", "kiohermes.cli", "serve"])
                config.unlink()
                self.assertEqual(module.KioHermes.command()[0], sys.executable)


if __name__ == "__main__":
    unittest.main()
