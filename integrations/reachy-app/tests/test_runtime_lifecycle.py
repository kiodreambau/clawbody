"""Runtime safety regressions using inert gateway, network and audio fixtures."""

import asyncio
import tempfile
import unittest
from pathlib import Path

from kiohermes.config import Config
from kiohermes.runtime import Runtime, request
from test_control import FakeNative


class ConnectingVoice:
    """Block before acquisition, as a provider waiting for its configuration ACK."""

    def __init__(self, **kwargs):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.running = False
        self.acquisitions = 0

    async def start(self):
        self.entered.set()
        await self.release.wait()
        self.acquisitions += 1
        self.running = True

    async def stop(self):
        self.running = False


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.native = FakeNative()
        self.voices = []

        def factory(**kwargs):
            voice = ConnectingVoice(**kwargs)
            self.voices.append(voice)
            return voice

        self.runtime = Runtime(
            Config(home=Path(self.temp.name), state_dir=Path(self.temp.name) / "state"),
            native_factory=lambda: self.native,
            voice_factory=factory,
            key_loader=lambda: "fixture-key",
            monitor_device=False,
        )
        await self.runtime.start()
        self.addAsyncCleanup(self.runtime.close)
        await self.runtime.handle("session.bind", {"session_id": "fixture-owner"})

    async def connecting(self):
        previous = len(self.voices)
        task = asyncio.create_task(self.runtime.handle("on", {}))
        self.addAsyncCleanup(self.cancel, task)
        while len(self.voices) == previous:
            await asyncio.sleep(0)
        await self.voices[-1].entered.wait()
        return task, self.voices[-1]

    @staticmethod
    async def cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_off_preempts_connecting_and_old_attempt_never_acquires(self):
        task, voice = await self.connecting()
        await asyncio.wait_for(self.runtime.handle("off", {}), 0.2)
        voice.release.set()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(voice.acquisitions, 0)
        self.assertEqual(self.runtime.status()["audio_state"], "off")
        retry, fresh = await self.connecting()
        fresh.release.set()
        await retry
        self.assertEqual(fresh.acquisitions, 1)
        self.assertEqual(voice.acquisitions, 0)

    async def test_ipc_off_closes_real_transport_before_ack_without_constructing_audio(self):
        from unittest.mock import patch

        from kiohermes.realtime import RealtimeVoice
        from test_realtime import FakeSession, FakeWebSocket

        ws = FakeWebSocket(acknowledgment=False)
        self.runtime.voice_factory = RealtimeVoice
        with (
            patch("kiohermes.realtime.aiohttp.ClientSession", return_value=FakeSession(ws)),
            patch(
                "kiohermes.realtime.ReachyAudio",
                side_effect=AssertionError("No acquisition before ACK"),
            ) as adapter,
        ):
            on = asyncio.create_task(request(self.runtime.config.socket_path, "on", {}))
            self.addAsyncCleanup(self.cancel, on)
            await ws.updated.wait()
            await asyncio.wait_for(request(self.runtime.config.socket_path, "off", {}), 0.5)
            with self.assertRaisesRegex(RuntimeError, "voice_activation_cancelled"):
                await asyncio.wait_for(on, 0.5)
            self.assertTrue(ws.closed)
            self.assertEqual(self.runtime.status()["audio_state"], "off")
            adapter.assert_not_called()

    async def test_off_preempts_native_resume_before_voice_construction(self):
        entered = asyncio.Event()
        original = self.native.rpc

        async def rpc(method, params, timeout=30):
            if method == "session.resume":
                entered.set()
                await asyncio.Event().wait()
            return await original(method, params, timeout)

        self.native.rpc = rpc
        task = asyncio.create_task(self.runtime.handle("on", {}))
        self.addAsyncCleanup(self.cancel, task)
        await entered.wait()
        await asyncio.wait_for(self.runtime.handle("off", {}), 0.2)
        self.assertEqual(self.voices, [])
        self.assertEqual(self.runtime.status()["audio_state"], "off")

    async def test_device_loss_preempts_connecting(self):
        task, voice = await self.connecting()
        checked = asyncio.Event()

        async def unavailable(path, body=None):
            checked.set()
            return {"state": "stopped"}

        self.runtime._robot_get = unavailable
        watcher = asyncio.create_task(self.runtime._watch_device())
        self.addAsyncCleanup(self.cancel, watcher)
        await checked.wait()
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(self.runtime.status()["audio_state"], "off")
        voice.release.set()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(voice.acquisitions, 0)

    async def test_new_session_closes_old_voice_context_over_ipc(self):
        task, voice = await self.connecting()
        voice.release.set()
        await task
        result = await request(
            self.runtime.config.socket_path,
            "session.new",
            {
                "provider": "fixture",
                "model": "fixture-model",
            },
        )
        self.assertEqual(result["status"], "created")
        self.assertFalse(voice.running)
        self.assertEqual(self.runtime.status()["audio_state"], "off")
        self.assertEqual(len(self.voices), 1)  # No unsolicited model ping/reconnect.

    async def test_new_session_inside_realtime_callback_closes_context_without_deadlock(self):
        from unittest.mock import patch

        from kiohermes.realtime import RealtimeVoice
        from test_realtime import FakeAudio, FakeSession, FakeWebSocket, RealtimeTests, turns

        sockets = [FakeWebSocket(), FakeWebSocket()]
        audio = [FakeAudio(), FakeAudio()]
        self.runtime.voice_factory = RealtimeVoice
        with (
            patch("kiohermes.realtime.aiohttp.ClientSession", side_effect=[FakeSession(ws) for ws in sockets]),
            patch(
                "kiohermes.realtime.ReachyAudio",
                side_effect=audio,
            ) as adapter,
        ):
            self.runtime.config.device_name = "Fixture Reachy Only"
            await self.runtime.handle("on", {})
            adapter.assert_called_once_with(device_name="Fixture Reachy Only")
            sockets[0].feed(
                RealtimeTests.tool(
                    "new-context",
                    "new_session",
                    {
                        "provider": "fixture",
                        "model": "fixture-model",
                    },
                )
            )
            for _ in range(100):
                await turns()
                if sockets[0].closed:
                    break
            self.assertTrue(sockets[0].closed)
            self.assertFalse(audio[0].running)
            self.assertEqual(self.runtime.session_id, "new-native-id")
            self.assertEqual(self.runtime.status()["audio_state"], "off")
            await asyncio.wait_for(self.runtime.handle("on", {}), 0.5)
            self.assertTrue(audio[1].running)
            self.assertEqual([e["type"] for e in sockets[1].sent], ["session.update"])
            self.assertEqual(sum(m == "session.create" for m, _ in self.native.calls), 1)
            await self.runtime.handle("off", {})

    async def test_bound_and_current_model_follow_native_selection_without_mutation(self):
        selected = {"provider": "fixture-provider", "model": "first-model"}
        original = self.native.rpc

        async def rpc(method, params, timeout=30):
            if method == "model.options":
                self.native.calls.append((method, params))
                return {**selected, "providers": []}
            return await original(method, params, timeout)

        self.native.rpc = rpc
        await self.runtime.handle("session.bind", {"session_id": "fixture-selected"})
        self.assertEqual(self.runtime.status()["model"], "first-model")
        selected["model"] = "desktop-changed-model"
        current = await request(self.runtime.config.socket_path, "session.current", {})
        self.assertEqual(
            current,
            {"session_id": "fixture-selected", "provider": "fixture-provider", "model": "desktop-changed-model"},
        )
        self.assertFalse(any("set" in method or "submit" in method for method, _ in self.native.calls))

    async def test_created_identity_survives_voice_cleanup_failure(self):
        task, voice = await self.connecting()
        voice.release.set()
        await task

        async def failure():
            voice.running = False
            raise RuntimeError("fixture transport cleanup error")

        voice.stop = failure
        result = await request(
            self.runtime.config.socket_path,
            "session.new",
            {
                "provider": "fixture",
                "model": "fixture-model",
            },
        )
        self.assertEqual(result["session_id"], "new-native-id")
        self.assertEqual(result["status"], "created")
        self.assertEqual(self.runtime.session_id, "new-native-id")
        self.assertEqual(self.runtime.status()["audio_state"], "off")
        self.assertEqual(sum(m == "session.create" for m, _ in self.native.calls), 1)
