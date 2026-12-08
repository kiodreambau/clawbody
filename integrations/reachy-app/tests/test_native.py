"""Native protocol tests using ONLY a loopback test fixture, never a live owner."""

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


class NativeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.frames = []
        self.sockets = []
        self.extra = None
        self.protocols = []
        self.headers = []

        async def socket(request):
            self.headers.append(dict(request.headers))
            self.protocols.append(request.headers.get("Sec-WebSocket-Protocol"))
            ws = web.WebSocketResponse(protocols=["hermes-gateway-v1"])
            await ws.prepare(request)
            self.sockets.append(ws)
            await ws.send_json(
                {"jsonrpc": "2.0", "method": "event", "params": {"type": "gateway.ready", "payload": {}}}
            )
            async for msg in ws:
                frame = json.loads(msg.data)
                self.frames.append(frame)
                if "method" not in frame:
                    continue
                if self.extra and await self.extra(ws, frame):
                    continue
                result = (
                    {"capabilities": ["durable-admission-v1", "event-replay-v1"]}
                    if frame["method"] == "runtime.describe"
                    else {}
                )
                await ws.send_json({"jsonrpc": "2.0", "id": frame["id"], "result": result})
            return ws

        app = web.Application()

        async def redirect(request):
            raise web.HTTPFound("/api/ws")

        app.router.add_get("/api/ws", socket)
        app.router.add_get("/redirect", redirect)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await self.site.start()
        port = self.site._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/api/ws"
        self.process = AsyncMock()
        self.process.returncode = 0
        self.process.communicate.return_value = (
            b"warning: test fixture\n"
            + json.dumps({"url": self.url, "protocols": ["hermes-gateway-v1", "test-ticket-SECRET"]}).encode(),
            b"",
        )
        self.spawn = patch("asyncio.create_subprocess_exec", AsyncMock(return_value=self.process))
        self.mock_spawn = self.spawn.start()
        self.addCleanup(self.spawn.stop)
        self.addAsyncCleanup(self.runner.cleanup)

    async def test_connect_context_cleanup_and_safe_capabilities(self):
        from kiohermes.native import NativeGateway

        async with NativeGateway() as gateway:
            self.assertEqual(await gateway.rpc("test.echo", {}), {})
            self.assertIn("durable-admission-v1", gateway.runtime["capabilities"])
            self.assertFalse(any(f.get("params", {}).get("server_requests") for f in self.frames))
            self.assertNotIn("Origin", self.headers[0])
        self.mock_spawn.assert_awaited_once_with(
            "hermes",
            "gateway",
            "attach",
            "--json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=1048576,
        )
        self.assertTrue(self.sockets[0].closed)

    async def event(self, ws, kind, admission="test-admission", payload=None, session="test-session"):
        await ws.send_json(
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {"type": kind, "session_id": session, "admission_id": admission, "payload": payload or {}},
            }
        )

    async def test_submit_waits_for_correlated_terminal_not_receipt(self):
        from kiohermes.native import NativeGateway

        release = asyncio.Event()

        async def extra(ws, frame):
            if frame["method"] != "prompt.submit":
                return False
            await self.event(ws, "message.complete", "previous-admission", {"text": "WRONG"})
            await self.event(ws, "tool.start")
            await self.event(ws, "tool.complete")
            await ws.send_json(
                {"jsonrpc": "2.0", "id": frame["id"], "result": {"admission_id": "test-admission", "status": "queued"}}
            )
            await release.wait()
            await self.event(
                ws, "message.complete", payload={"text": "test fixture actual final", "status": "complete"}
            )
            return True

        self.extra = extra
        async with NativeGateway() as gateway:
            task = asyncio.create_task(
                gateway.submit_and_wait(
                    "test-session", "test fixture prompt", submission_id="test-stable-id", surface="voice-live"
                )
            )
            await asyncio.sleep(0.03)
            self.assertFalse(task.done(), "Admission is not completion")
            release.set()
            result = await task
            self.assertEqual(result["text"], "test fixture actual final")
            self.assertEqual(result["status"], "completed")
            self.assertIs(result["completed"], True)
            self.assertEqual(result["native_status"], "complete")
            self.assertEqual(result["terminal_events"], 1)
            self.assertEqual(result["tool_events"], 2)
            calls = [f for f in self.frames if f.get("method") in ("session.resume", "prompt.submit")]
            self.assertEqual(calls[0]["params"], {"session_id": "test-session", "omit_messages": True})
            self.assertEqual(
                calls[1]["params"],
                {
                    "session_id": "test-session",
                    "submission_id": "test-stable-id",
                    "text": "test fixture prompt",
                    "queued": True,
                    "surface": "voice-live",
                },
            )

    async def test_completion_before_admission_ack(self):
        from kiohermes.native import NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "prompt.submit":
                await self.event(
                    ws, "message.complete", payload={"text": "test fixture raced result", "status": "complete"}
                )
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {"admission_id": "test-admission", "status": "terminal"},
                    }
                )
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            result = await gateway.submit_and_wait("test-session", "fixture", timeout=1)
            self.assertEqual(result["text"], "test fixture raced result")

    async def test_disconnect_never_resubmits_and_preserves_recovery_id(self):
        from kiohermes.native import NativeError, NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "prompt.submit":
                await ws.close()
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            with self.assertRaises(NativeError) as caught:
                await gateway.submit_and_wait("test-session", "fixture", submission_id="test-recover-id", timeout=1)
            self.assertEqual(caught.exception.submission_id, "test-recover-id")
            self.assertEqual(sum(f.get("method") == "prompt.submit" for f in self.frames), 1)

    async def test_rpc_demultiplexes_out_of_order(self):
        from kiohermes.native import NativeGateway

        held = []

        async def extra(ws, frame):
            if frame["method"] != "test.order":
                return False
            held.append(frame)
            if len(held) == 2:
                for item in reversed(held):
                    await ws.send_json({"jsonrpc": "2.0", "id": item["id"], "result": item["params"]})
            return True

        self.extra = extra
        async with NativeGateway() as gateway:
            self.assertEqual(
                await asyncio.gather(gateway.rpc("test.order", {"n": 1}), gateway.rpc("test.order", {"n": 2})),
                [{"n": 1}, {"n": 2}],
            )

    async def test_server_requests_fail_fast_without_handler(self):
        from kiohermes.native import NativeGateway

        async with NativeGateway():
            await self.sockets[0].send_json(
                {"jsonrpc": "2.0", "id": "srq-test", "method": "approval", "params": {"command": "fixture only"}}
            )
            for _ in range(100):
                matches = [f for f in self.frames if f.get("id") == "srq-test"]
                if matches:
                    break
                await asyncio.sleep(0.001)
            self.assertEqual(matches[0]["error"]["code"], -32601)
            self.assertNotIn("result", matches[0])

    async def test_server_handler_can_rpc_without_reader_deadlock(self):
        from kiohermes.native import NativeGateway

        seen = asyncio.Event()

        async def handler(method, params):
            self.assertEqual(method, "test.question")
            await gateway.rpc("test.nested", {})
            seen.set()
            return {"value": "test fixture answer"}

        async with NativeGateway(server_request_handler=handler) as gateway:
            self.assertTrue(any(f.get("params") == {"server_requests": True} for f in self.frames))
            await self.sockets[0].send_json(
                {"jsonrpc": "2.0", "id": "srq-test", "method": "test.question", "params": {}}
            )
            await asyncio.wait_for(seen.wait(), 1)
            await asyncio.sleep(0.01)
            self.assertEqual(
                next(f for f in self.frames if f.get("id") == "srq-test")["result"], {"value": "test fixture answer"}
            )

    async def test_errors_do_not_leak_peer_text_or_tickets(self):
        import traceback

        from kiohermes.native import NativeError, NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "test.error":
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "error": {
                            "code": -32000,
                            "message": "test-ticket-SECRET",
                            "data": {"secret": "test-ticket-SECRET"},
                        },
                    }
                )
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            with self.assertRaises(NativeError) as caught:
                await gateway.rpc("test.error", {})
            self.assertNotIn("test-ticket-SECRET", "".join(traceback.format_exception(caught.exception)))

    async def test_malformed_bootstrap_and_nonloopback_are_refused(self):
        from kiohermes.native import NativeError, NativeGateway

        bad_values = [
            b"test-ticket-SECRET not json",
            json.dumps(
                {"url": "ws://203.0.113.1/api/ws", "protocols": ["hermes-gateway-v1", "test-ticket-SECRET"]}
            ).encode(),
            json.dumps({"url": self.url, "protocols": ["wrong", "test-ticket-SECRET"]}).encode(),
            json.dumps(
                {
                    "url": self.url + "?ticket=test-ticket-SECRET",
                    "protocols": ["hermes-gateway-v1", "test-ticket-SECRET"],
                }
            ).encode(),
        ]
        for value in bad_values:
            with self.subTest(value="test fixture invalid attach"):
                self.process.communicate.return_value = (value, b"test-ticket-SECRET")
                with self.assertRaises(NativeError) as caught:
                    await NativeGateway().connect()
                self.assertNotIn("test-ticket-SECRET", str(caught.exception))
        self.assertEqual(self.sockets, [])

    async def test_fresh_ticket_on_explicit_reconnect(self):
        from kiohermes.native import NativeGateway

        gateway = NativeGateway()
        await gateway.connect()
        await gateway.close()
        self.process.communicate.return_value = (
            json.dumps({"url": self.url, "protocols": ["hermes-gateway-v1", "test-ticket-FRESH"]}).encode(),
            b"",
        )
        await gateway.connect()
        await gateway.close()
        self.assertEqual(self.mock_spawn.await_count, 2)
        self.assertIn("test-ticket-FRESH", self.protocols[1])

    async def test_bounded_event_queue_does_not_block_rpc(self):
        from kiohermes.native import NativeGateway

        async with NativeGateway() as gateway:
            for n in range(gateway.EVENT_LIMIT + 10):
                await self.event(self.sockets[0], "message.delta", payload={"text": "test fixture"})
            await gateway.rpc("test.barrier", {})
            self.assertEqual(gateway.events.qsize(), gateway.EVENT_LIMIT)
            self.assertGreater(gateway.events_dropped, 0)

    async def test_no_terminal_event_times_out_without_cancelling_or_retry(self):
        from kiohermes.native import NativeError, NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "prompt.submit":
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {"admission_id": "test-admission", "status": "queued"},
                    }
                )
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            with self.assertRaises(NativeError) as caught:
                await gateway.submit_and_wait("test-session", "fixture", timeout=0.03)
            self.assertEqual(caught.exception.admission_id, "test-admission")
            self.assertEqual(sum(f.get("method") == "prompt.submit" for f in self.frames), 1)
            self.assertFalse(any(f.get("method") == "prompt.cancel" for f in self.frames))
            self.assertEqual(len(gateway._waiters), 0)

    async def test_waiter_overflow_is_sticky_and_never_false_success(self):
        from kiohermes.native import NativeError, NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "prompt.submit":
                for _ in range(20):
                    await self.event(ws, "tool.start")
                await self.event(ws, "message.complete", payload={"text": "unsafe after gap", "status": "complete"})
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {"admission_id": "test-admission", "status": "terminal"},
                    }
                )
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            gateway.EVENT_LIMIT = 4
            with self.assertRaisesRegex(NativeError, "overflow"):
                await gateway.submit_and_wait("test-session", "fixture", timeout=0.2)

    async def test_exact_status_errors_are_not_success(self):
        from kiohermes.native import NativeError, NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "prompt.submit":
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {"admission_id": "test-admission", "status": "started"},
                    }
                )
                await self.event(
                    ws,
                    "message.complete",
                    payload={"text": "fixture partial", "status": "interrupted", "error": "test-ticket-SECRET"},
                )
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            with self.assertRaisesRegex(NativeError, "unsuccessfully") as caught:
                await gateway.submit_and_wait("test-session", "fixture")
            self.assertNotIn("test-ticket-SECRET", str(caught.exception))

    async def test_redirect_is_refused_without_replaying_ticket(self):
        from kiohermes.native import NativeError, NativeGateway

        self.process.communicate.return_value = (
            json.dumps(
                {
                    "url": self.url.replace("/api/ws", "/redirect"),
                    "protocols": ["hermes-gateway-v1", "test-ticket-SECRET"],
                }
            ).encode(),
            b"",
        )
        gateway = NativeGateway()
        try:
            with self.assertRaises(NativeError):
                await gateway.connect()
            self.assertEqual(self.sockets, [], "Ticket must not be forwarded to redirect target")
        finally:
            await gateway.close()

    async def test_request_cancel_cancels_matching_handler(self):
        from kiohermes.native import NativeGateway

        started, stopped = asyncio.Event(), asyncio.Event()

        async def handler(method, params):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async with NativeGateway(server_request_handler=handler):
            await self.sockets[0].send_json({"jsonrpc": "2.0", "id": "srq-test", "method": "approval", "params": {}})
            await asyncio.wait_for(started.wait(), 1)
            await self.event(
                self.sockets[0],
                "request.cancel",
                payload={"id": "srq-test", "method": "approval", "reason": "test fixture withdrew"},
            )
            await asyncio.wait_for(stopped.wait(), 0.1)
            self.assertFalse(any(f.get("id") == "srq-test" for f in self.frames))

    async def test_cancelled_attach_reaps_bootstrap_child(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from kiohermes.native import NativeGateway

        entered = asyncio.Event()

        async def communicate():
            entered.set()
            await asyncio.Event().wait()

        child = SimpleNamespace(returncode=None, communicate=communicate, kill=Mock(), wait=AsyncMock())
        self.mock_spawn.return_value = child
        gateway = NativeGateway()
        task = asyncio.create_task(gateway.connect())
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        child.kill.assert_called_once()
        child.wait.assert_awaited_once()
        self.assertIsNone(gateway._session)

    async def test_rpc_deadline_and_close_release_pending_requests(self):
        from kiohermes.native import NativeError, NativeGateway

        async def extra(ws, frame):
            return frame["method"] == "test.never"

        self.extra = extra
        gateway = NativeGateway()
        await gateway.connect()
        with self.assertRaises(NativeError):
            await gateway.rpc("test.never", {}, timeout=0.01)
        self.assertFalse(gateway._pending)
        task = asyncio.create_task(gateway.rpc("test.never", {}))
        await asyncio.sleep(0.01)
        await gateway.close()
        with self.assertRaises(NativeError):
            await task
        self.assertFalse(gateway._pending)
        self.assertIsNone(gateway._reader)

    async def test_persisted_submission_id_can_correlate_terminal(self):
        from kiohermes.native import NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "prompt.submit":
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {"admission_id": "test-admission", "status": "queued"},
                    }
                )
                await self.event(
                    ws,
                    "message.complete",
                    admission=None,
                    payload={
                        "text": "test fixture persisted",
                        "persisted_turn": {"submission_id": frame["params"]["submission_id"]},
                    },
                )
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            result = await gateway.submit_and_wait("test-session", "fixture")
            self.assertEqual(result["text"], "test fixture persisted")
            self.assertEqual(result["status"], "completed")
            self.assertIs(result["completed"], True)
            self.assertIsNone(result["native_status"])

    async def test_unknown_terminal_status_is_not_success(self):
        from kiohermes.native import NativeError, NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "prompt.submit":
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {"admission_id": "test-admission", "status": "started"},
                    }
                )
                await self.event(
                    ws, "message.complete", payload={"text": "test fixture not proven", "status": "unknown"}
                )
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            with self.assertRaises(NativeError):
                await gateway.submit_and_wait("test-session", "fixture")

    async def test_disconnect_cancels_outstanding_server_request(self):
        from kiohermes.native import NativeGateway

        started, stopped = asyncio.Event(), asyncio.Event()

        async def handler(method, params):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async with NativeGateway(server_request_handler=handler):
            await self.sockets[0].send_json({"jsonrpc": "2.0", "id": "srq-test", "method": "approval", "params": {}})
            await asyncio.wait_for(started.wait(), 1)
            await self.sockets[0].close()
            await asyncio.wait_for(stopped.wait(), 0.1)

    async def test_malformed_websocket_frame_fails_pending_safely(self):
        from kiohermes.native import NativeError, NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "test.malformed":
                await ws.send_str("test-ticket-SECRET malformed JSON")
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            with self.assertRaises(NativeError) as caught:
                await gateway.rpc("test.malformed", {}, timeout=1)
            self.assertNotIn("test-ticket-SECRET", str(caught.exception))

    async def test_replay_gap_never_reports_later_completion_as_success(self):
        from kiohermes.native import NativeError, NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "prompt.submit":
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {"admission_id": "test-admission", "status": "queued"},
                    }
                )
                await self.event(ws, "session.replay_gap")
                await self.event(ws, "message.complete", payload={"text": "test fixture after gap"})
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            with self.assertRaisesRegex(NativeError, "gap"):
                await gateway.submit_and_wait("test-session", "fixture")

    async def test_paused_terminal_is_not_finished(self):
        from kiohermes.native import NativeGateway

        async def extra(ws, frame):
            if frame["method"] == "prompt.submit":
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {"admission_id": "test-admission", "status": "started"},
                    }
                )
                await self.event(
                    ws,
                    "message.complete",
                    payload={"text": "test fixture paused", "status": "interrupted", "paused": True},
                )
                await self.event(
                    ws, "message.complete", payload={"text": "test fixture continued", "status": "complete"}
                )
                return True
            return False

        self.extra = extra
        async with NativeGateway() as gateway:
            result = await gateway.submit_and_wait("test-session", "fixture")
            self.assertEqual(result["text"], "test fixture continued")
            self.assertEqual(result["terminal_events"], 2)

    async def test_attach_process_errors_never_expose_diagnostics(self):
        import traceback

        from kiohermes.native import NativeError, NativeGateway

        self.mock_spawn.side_effect = OSError("test-ticket-SECRET")
        with self.assertRaises(NativeError) as caught:
            await NativeGateway().connect()
        self.assertNotIn("test-ticket-SECRET", "".join(traceback.format_exception(caught.exception)))
        self.mock_spawn.side_effect = None
        self.process.returncode = 1
        self.process.communicate.return_value = (b"test-ticket-SECRET", b"test-ticket-SECRET")
        with self.assertRaises(NativeError) as caught:
            await NativeGateway().connect()
        self.assertNotIn("test-ticket-SECRET", "".join(traceback.format_exception(caught.exception)))

    async def test_handler_exception_is_sanitized_in_response(self):
        from kiohermes.native import NativeGateway

        async def handler(method, params):
            raise RuntimeError("test-ticket-SECRET")

        async with NativeGateway(server_request_handler=handler):
            await self.sockets[0].send_json(
                {"jsonrpc": "2.0", "id": "srq-test", "method": "test.question", "params": {}}
            )
            matches = []
            for _ in range(100):
                matches = [f for f in self.frames if f.get("id") == "srq-test"]
                if matches:
                    break
                await asyncio.sleep(0.001)
            self.assertEqual(matches[0]["error"]["code"], -32603)
            self.assertNotIn("test-ticket-SECRET", json.dumps(matches))


if __name__ == "__main__":
    unittest.main()
