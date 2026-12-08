"""Protocol fixtures only. Fake websocket + fake audio; never provider/hardware."""

import asyncio
import base64
import copy
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


class FakeAudio:
    def __init__(self):
        self.running = False
        self.starts = 0
        self.stops = 0
        self.clears = 0
        self.played_bytes = 0
        self.pcm = []

    async def start(self, callback):
        self.starts += 1
        self.callback = callback
        self.running = True

    async def stop(self):
        self.stops += 1
        self.running = False
        self.pcm.clear()

    def clear(self):
        self.clears += 1
        self.pcm.clear()

    def play(self, pcm):
        self.pcm.append(pcm)


class FakeWebSocket:
    def __init__(self, acknowledgment=True, denied=False):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.closed = False
        self.acknowledgment = acknowledgment
        self.denied = denied
        self.updated = asyncio.Event()
        self.feed({"type": "session.created"})

    def feed(self, event):
        self.incoming.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps(event), ""))

    async def receive(self):
        return await self.incoming.get()

    async def send_json(self, event):
        self.sent.append(copy.deepcopy(event))
        if event["type"] == "session.update":
            self.updated.set()
            if self.denied:
                self.feed({"type": "error", "error": {"message": "denied sk-fixture-secret"}})
            elif self.acknowledgment:
                self.feed({"type": "session.updated", "session": event["session"]})

    async def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, ws):
        self.ws = ws
        self.closed = False
        self.connect = None

    async def ws_connect(self, url, **kwargs):
        self.connect = (url, kwargs)
        return self.ws

    async def close(self):
        self.closed = True


async def turns(count=12):
    for _ in range(count):
        await asyncio.sleep(0)


class RealtimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from kiohermes.realtime import RealtimeVoice

        self.ws = FakeWebSocket()
        self.session = FakeSession(self.ws)
        self.audio = FakeAudio()
        self.calls = []

        async def execute(operation, arguments):
            self.calls.append((operation, arguments))
            return {"status": "queued", "job_id": "job-1"}

        self.voice = RealtimeVoice("sk-fixture-secret", execute=execute, audio_factory=lambda: self.audio)
        self.patch = patch("kiohermes.realtime.aiohttp.ClientSession", return_value=self.session)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addAsyncCleanup(self.voice.stop)

    async def test_config_ack_precedes_audio_and_native_pcm_streaming(self):
        self.ws.acknowledgment = False
        start = asyncio.create_task(self.voice.start())
        await self.ws.updated.wait()
        self.assertEqual(self.audio.starts, 0)
        config = self.ws.sent[0]["session"]
        self.assertEqual(config["model"], "gpt-realtime-2.1")
        self.assertEqual(config["audio"]["output"]["voice"], "marin")
        self.assertEqual(config["audio"]["input"]["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertNotIn("transcription", config["audio"]["input"])
        self.assertTrue(config["audio"]["input"]["turn_detection"]["interrupt_response"])
        self.ws.feed({"type": "session.updated", "session": config})
        await start
        self.assertTrue(self.voice.running)
        await self.audio.callback(b"\x01\x00" * 480)
        self.assertEqual(self.ws.sent[-1]["type"], "input_audio_buffer.append")
        self.assertEqual(base64.b64decode(self.ws.sent[-1]["audio"]), b"\x01\x00" * 480)
        self.assertNotIn("sk-fixture-secret", repr(self.voice))
        self.assertEqual(self.session.connect[1]["headers"]["Authorization"], "Bearer sk-fixture-secret")

    async def test_denial_never_opens_audio_or_exposes_error_body(self):
        from kiohermes.realtime import RealtimeError

        self.ws.denied = True
        with self.assertRaises(RealtimeError) as caught:
            await self.voice.start()
        self.assertNotIn("sk-fixture-secret", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual(self.audio.starts, 0)
        self.assertTrue(self.ws.closed)
        self.assertTrue(self.session.closed)

    async def test_stop_during_startup_cancels_wait_and_never_opens_audio(self):
        self.ws.acknowledgment = False
        task = asyncio.create_task(self.voice.start())
        await self.ws.updated.wait()
        await self.voice.stop()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.audio.starts, 0)
        self.assertTrue(self.ws.closed)
        self.assertFalse(self.voice.running)

    async def test_cancelled_start_cleans_network(self):
        self.ws.acknowledgment = False
        task = asyncio.create_task(self.voice.start())
        await self.ws.updated.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.ws.closed)
        self.assertTrue(self.session.closed)
        self.assertEqual(self.audio.starts, 0)

    async def test_stop_clears_audio_and_cancels_pending_tools(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def execute(operation, arguments):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.voice.execute = execute
        await self.voice.start()
        self.ws.feed(self.tool("pending"))
        await entered.wait()
        self.audio.play(b"\0\0")
        await self.voice.stop()
        self.assertTrue(cancelled.is_set())
        self.assertFalse(self.audio.running)
        self.assertEqual(self.audio.pcm, [])
        self.assertTrue(self.ws.closed)
        self.assertFalse(self.voice.running)

    @staticmethod
    def tool(call_id="call-1", name="agent_task", arguments=None):
        return {
            "type": "response.output_item.done",
            "response_id": "r1",
            "item": {
                "type": "function_call",
                "status": "completed",
                "call_id": call_id,
                "name": name,
                "arguments": json.dumps({"text": "do work"} if arguments is None else arguments),
            },
        }

    async def test_duplicate_tool_guard_and_truthful_queued_continuation(self):
        await self.voice.start()
        self.ws.feed({"type": "response.created", "response": {"id": "r1"}})
        self.ws.feed(self.tool())
        self.ws.feed(self.tool())
        await turns()
        self.assertEqual(self.calls, [("agent_task", {"text": "do work"})])
        results = [e for e in self.ws.sent if e["type"] == "conversation.item.create"]
        self.assertEqual(len(results), 1)
        self.assertEqual(json.loads(results[0]["item"]["output"])["status"], "queued")
        self.assertNotIn("response.create", [e["type"] for e in self.ws.sent])
        self.ws.feed({"type": "response.done", "response": {"id": "r1", "status": "completed"}})
        await turns()
        self.assertEqual([e["type"] for e in self.ws.sent].count("response.create"), 1)

    async def test_cancelled_function_arguments_do_not_execute_side_effects(self):
        await self.voice.start()
        self.ws.feed(
            {
                "type": "response.function_call_arguments.done",
                "response_id": "cancelled-r",
                "call_id": "cancelled-call",
                "name": "agent_task",
                "arguments": '{"text":"do not execute"}',
            }
        )
        self.ws.feed({"type": "response.done", "response": {"id": "cancelled-r", "status": "cancelled", "output": []}})
        await turns()
        self.assertEqual(self.calls, [])

    async def test_new_session_missing_model_delegated_without_invention(self):
        await self.voice.start()
        self.ws.feed(self.tool(name="new_session", arguments={}))
        await turns()
        self.assertEqual(self.calls, [("new_session", {})])

    async def test_immediate_stop_reaps_unstarted_tool_coroutine(self):
        import gc
        import warnings

        await self.voice.start()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.ws.feed(self.tool("cancel-before-start"))
            await asyncio.sleep(0)
            await self.voice.stop()
            await turns()
            gc.collect()
        self.assertEqual([str(w.message) for w in caught], [])
        self.assertEqual(self.calls, [])

    async def test_mismatched_ack_never_opens_audio(self):
        from kiohermes.realtime import RealtimeError

        self.ws.acknowledgment = False
        task = asyncio.create_task(self.voice.start())
        await self.ws.updated.wait()
        config = copy.deepcopy(self.ws.sent[0]["session"])
        config["audio"]["output"]["format"]["rate"] = 48000
        self.ws.feed({"type": "session.updated", "session": config})
        with self.assertRaises(RealtimeError):
            await task
        self.assertEqual(self.audio.starts, 0)
        self.assertTrue(self.session.closed)

    async def test_startup_timeout_is_sanitized_and_closes_connection(self):
        from kiohermes.realtime import RealtimeError

        self.ws.acknowledgment = False
        self.voice.START_TIMEOUT = 0.01
        with self.assertRaises(RealtimeError):
            await self.voice.start()
        self.assertEqual(self.audio.starts, 0)
        self.assertTrue(self.ws.closed)

    async def test_connection_loss_stops_audio_and_clears_pcm(self):
        await self.voice.start()
        self.audio.play(b"\0\0")
        self.ws.incoming.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, ""))
        await turns()
        self.assertFalse(self.voice.running)
        self.assertFalse(self.audio.running)
        self.assertEqual(self.audio.pcm, [])
        self.assertTrue(self.session.closed)
        self.assertIsNotNone(self.voice.last_error)

    async def test_tools_validate_allowlist_and_never_report_unconfirmed_completion(self):
        async def execute(operation, arguments):
            self.calls.append((operation, arguments))
            return "Finished the task"  # A string alone is not a completion receipt.

        self.voice.execute = execute
        await self.voice.start()
        self.ws.feed(self.tool("bad", name="exec_shell", arguments={"text": "ls"}))
        self.ws.feed(self.tool("string"))
        await turns()
        self.assertEqual(self.calls, [("agent_task", {"text": "do work"})])
        results = [json.loads(e["item"]["output"]) for e in self.ws.sent if e["type"] == "conversation.item.create"]
        self.assertEqual([r["status"] for r in results], ["error", "queued"])

    async def test_tool_validation_uses_the_advertised_allowed_and_required_fields(self):
        from kiohermes.realtime import TOOLS

        definitions = copy.deepcopy(TOOLS)
        definitions[0]["parameters"]["properties"]["purpose"] = {"type": "string"}
        definitions[1]["parameters"]["required"] = ["provider"]
        with patch("kiohermes.realtime.TOOLS", definitions):
            await self.voice.start()
            self.ws.feed(self.tool("allowed", arguments={"text": "fixture task", "purpose": "fixture"}))
            self.ws.feed(self.tool("missing-required", name="new_session", arguments={}))
            self.ws.feed(self.tool("invalid-type", arguments={"text": "fixture task", "purpose": 3}))
            self.ws.feed(self.tool("unknown-field", arguments={"text": "fixture task", "unadvertised": "fixture"}))
            await turns(30)
        self.assertEqual(self.calls, [("agent_task", {"text": "fixture task", "purpose": "fixture"})])
        outputs = {
            e["item"]["call_id"]: json.loads(e["item"]["output"])["status"]
            for e in self.ws.sent
            if e["type"] == "conversation.item.create"
        }
        self.assertEqual(
            outputs,
            {"allowed": "queued", "missing-required": "error", "invalid-type": "error", "unknown-field": "error"},
        )

    async def test_completed_callback_receipt_and_response_done_deduplicate(self):
        async def execute(operation, arguments):
            self.calls.append((operation, arguments))
            return {"completed": True, "result": "fixture complete"}

        self.voice.execute = execute
        await self.voice.start()
        self.ws.feed({"type": "response.created", "response": {"id": "r1"}})
        tool = self.tool()
        self.ws.feed(tool)
        self.ws.feed(
            {"type": "response.done", "response": {"id": "r1", "status": "completed", "output": [tool["item"]]}}
        )
        await turns()
        results = [json.loads(e["item"]["output"]) for e in self.ws.sent if e["type"] == "conversation.item.create"]
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(results[0]["status"], "completed")

    async def test_failed_or_retried_tool_never_repeats_callback(self):
        async def execute(operation, arguments):
            self.calls.append((operation, arguments))
            raise RuntimeError("sk-fixture-secret provider detail")

        self.voice.execute = execute
        await self.voice.start()
        self.ws.feed(self.tool())
        await turns()
        self.ws.feed(self.tool())
        await turns()
        self.assertEqual(len(self.calls), 1)
        results = [e for e in self.ws.sent if e["type"] == "conversation.item.create"]
        self.assertEqual(len(results), 1)
        self.assertNotIn("sk-fixture-secret", results[0]["item"]["output"])
        self.assertEqual(json.loads(results[0]["item"]["output"])["status"], "error")

    async def test_call_dedupe_survives_explicit_stop_start_same_instance(self):
        await self.voice.start()
        self.ws.feed(self.tool())
        await turns()
        await self.voice.stop()
        await self.voice.stop()
        self.ws = FakeWebSocket()
        self.session = FakeSession(self.ws)
        with patch("kiohermes.realtime.aiohttp.ClientSession", return_value=self.session):
            await self.voice.start()
            self.ws.feed(self.tool())
            await turns()
            self.assertEqual(len(self.calls), 1)

    async def test_barge_in_discards_pcm_and_truncates_to_heard_audio(self):
        await self.voice.start()
        self.ws.feed({"type": "response.created", "response": {"id": "r1"}})
        delta = {
            "type": "response.output_audio.delta",
            "response_id": "r1",
            "item_id": "item1",
            "content_index": 0,
            "delta": base64.b64encode(bytes(9600)).decode(),
        }
        self.ws.feed(delta)
        await turns()
        self.assertEqual(len(self.audio.pcm), 1)
        self.audio.played_bytes = 4800
        self.ws.feed({"type": "input_audio_buffer.speech_started"})
        self.ws.feed(delta)  # Already-in-flight old chunks must not resume playback.
        await turns()
        self.assertEqual(self.audio.pcm, [])
        truncate = [e for e in self.ws.sent if e["type"] == "conversation.item.truncate"]
        self.assertEqual(
            truncate,
            [{"type": "conversation.item.truncate", "item_id": "item1", "content_index": 0, "audio_end_ms": 100}],
        )
        # interrupt_response=true means VAD cancels server-side, not double cancel.
        self.assertNotIn("response.cancel", [e["type"] for e in self.ws.sent])


if __name__ == "__main__":
    unittest.main()
