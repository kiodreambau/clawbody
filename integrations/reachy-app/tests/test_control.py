"""Control-plane tests: no audio hardware, playback or OpenAI connections."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from kiohermes.config import Config
from kiohermes.runtime import Runtime, request


class FakeNative:
    def __init__(self):
        self.calls = []
        self.connected = False

    async def connect(self):
        self.connected = True

    async def close(self):
        self.connected = False

    async def rpc(self, method, params, timeout=30):
        self.calls.append((method, params))
        if method == "session.create":
            return {"session_id": "new-native-id"}
        if method == "model.options":
            return {"models": [{"provider": "test", "model": "configured-model"}]}
        if method == "session.list":
            return {
                "sessions": [
                    {"session_id": "fixture-owner", "title": "Fixture", "messages": ["must not expose history"]}
                ]
            }
        return {"session_id": params.get("session_id"), "status": "queued"}

    async def submit_and_wait(self, session_id, text, **kwargs):
        self.calls.append(("submit_and_wait", {"session_id": session_id, "text": text, **kwargs}))
        return {"status": "completed", "text": "fixture result, not a live model response"}


class ControlTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Config(state_dir=Path(self.temp.name) / "state", home=Path(self.temp.name))
        self.native = FakeNative()
        self.voice_factory = Mock(side_effect=AssertionError("Audio must not be constructed by these checks"))
        self.runtime = Runtime(
            self.config,
            native_factory=lambda: self.native,
            voice_factory=self.voice_factory,
            key_loader=lambda: None,
            monitor_device=False,
        )
        await self.runtime.start()
        self.addAsyncCleanup(self.runtime.close)

    async def test_boot_is_off_and_local_socket_is_private(self):
        reply = await request(self.config.socket_path, "status", {})
        self.assertEqual(reply["audio_state"], "off")
        self.assertEqual(reply["version"], "0.2.0rc1")
        self.assertEqual(os.stat(self.config.socket_path).st_mode & 0o777, 0o600)
        self.voice_factory.assert_not_called()
        self.assertFalse(self.native.connected)

    async def test_on_without_key_fails_closed_without_constructing_audio(self):
        await request(self.config.socket_path, "session.bind", {"session_id": "owner-session"})
        with self.assertRaisesRegex(RuntimeError, "needs_openai_key"):
            await request(self.config.socket_path, "on", {})
        self.voice_factory.assert_not_called()
        self.assertEqual(self.runtime.audio_state, "off")

    async def test_submit_uses_bound_native_session_without_auxiliary_voice_model(self):
        await request(self.config.socket_path, "session.bind", {"session_id": "owner-session"})
        await request(self.config.socket_path, "submit", {"text": "fixture command", "submission_id": "stable-test-id"})
        call = [p for method, p in self.native.calls if method == "prompt.submit"][-1]
        self.assertEqual(call["session_id"], "owner-session")
        self.assertEqual(call["submission_id"], "stable-test-id")
        self.assertTrue(call["queued"])
        self.assertNotIn("voice_turn", call)
        self.voice_factory.assert_not_called()

    async def test_session_picker_returns_metadata_without_history(self):
        reply = await request(self.config.socket_path, "session.list", {})
        self.assertEqual(reply["sessions"][0]["session_id"], "fixture-owner")
        self.assertNotIn("messages", reply["sessions"][0])

    async def test_new_session_asks_model_before_creating(self):
        await request(self.config.socket_path, "session.bind", {"session_id": "owner-session"})
        reply = await request(self.config.socket_path, "session.new", {})
        self.assertEqual(reply["status"], "choose_model")
        self.assertFalse(any(method == "session.create" for method, _ in self.native.calls))
        reply = await request(self.config.socket_path, "session.new", {"provider": "test", "model": "configured-model"})
        self.assertEqual(reply["session_id"], "new-native-id")
        payload = [p for method, p in self.native.calls if method == "session.create"][-1]
        self.assertFalse(payload["yolo"])
        self.assertNotIn("toolsets", payload)

    async def test_restart_does_not_restore_listening(self):
        await request(self.config.socket_path, "session.bind", {"session_id": "owner-session"})
        await self.runtime.close()
        self.runtime = Runtime(
            self.config,
            native_factory=lambda: self.native,
            voice_factory=self.voice_factory,
            key_loader=lambda: None,
            monitor_device=False,
        )
        await self.runtime.start()
        self.assertEqual(self.runtime.audio_state, "off")
        self.addAsyncCleanup(self.runtime.close)
        self.assertEqual(self.runtime.session_id, "owner-session")
        self.voice_factory.assert_not_called()

    async def test_duplicate_runtime_and_unknown_command_are_refused(self):
        duplicate = Runtime(self.config, native_factory=lambda: self.native, voice_factory=self.voice_factory)
        with self.assertRaisesRegex(RuntimeError, "already_running"):
            await duplicate.start()
        with self.assertRaisesRegex(RuntimeError, "unknown_method"):
            await request(self.config.socket_path, "execute_raw_shell", {"command": "must not run"})
        self.voice_factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
