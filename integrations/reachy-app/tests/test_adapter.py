"""SDK adapter lifecycle checks with a synthetic subprocess, no robot hardware."""
import os
import importlib.util
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))


@unittest.skipUnless(importlib.util.find_spec('reachy_mini') is not None, 'Optional Reachy SDK is not installed')
class AdapterTest(unittest.TestCase):
    def test_registered_app_requests_no_media_or_web_interface(self):
        from kiohermes.main import KioHermes
        self.assertEqual(KioHermes.request_media_backend, 'no_media')
        self.assertTrue(KioHermes.dont_start_webserver)
        self.assertIsNone(KioHermes.custom_app_url)

    def test_stop_event_reaps_actual_subprocess(self):
        from kiohermes.main import KioHermes
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / 'ready'
            code = f'import os,time; from pathlib import Path; Path({str(ready)!r}).write_text(str(os.getpid())); time.sleep(20)'
            app = object.__new__(KioHermes)
            app.command = lambda: [sys.executable, '-I', '-c', code]
            app.external_runtime_running = lambda: False
            stop = threading.Event()
            thread = threading.Thread(target=app.run, args=(None, stop))
            thread.start()
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(ready.exists())
                pid = int(ready.read_text())
            finally:
                stop.set()
                thread.join(timeout=4)
            self.assertFalse(thread.is_alive())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)


if __name__ == '__main__':
    unittest.main()
