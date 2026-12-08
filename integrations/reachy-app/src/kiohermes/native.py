"""Private attach-ticket client for the shared native Hermes gateway.

No owner is started/recovered, no prompts are retried, and peer diagnostics are
never interpolated into exceptions. ``runtime`` is the owner's actual contract.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp


class NativeError(RuntimeError):
    """Sanitized local diagnostic (never includes server text or attach secrets)."""

    session_id: str | None = None
    submission_id: str | None = None
    admission_id: str | None = None


class NativeGateway:
    """One native socket. Reconnect explicitly with ``connect`` for a fresh ticket.

    ``events`` is a bounded, best-effort notification queue. RPC responses never
    wait on it. A supplied async ``server_request_handler(method, params)`` must
    explicitly implement approvals; absent a handler no request is approved.
    """

    EVENT_LIMIT: int = 256

    def __init__(
        self,
        hermes_command: str = "hermes",
        server_request_handler: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
    ) -> None:
        self.hermes_command = hermes_command
        self.server_request_handler = server_request_handler
        self.runtime = None
        self.events = asyncio.Queue(maxsize=self.EVENT_LIMIT)
        self.events_dropped = 0
        self._session = None
        self._ws = None
        self._reader = None
        self._pending = {}
        self._handlers = set()
        self._request_tasks = {}
        self._waiters = set()
        self._ready = asyncio.Event()
        self._connect_lock = asyncio.Lock()

    async def __aenter__(self) -> NativeGateway:
        await self.connect()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    async def _bootstrap(self):
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                self.hermes_command,
                "gateway",
                "attach",
                "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=1048576,
            )
            stdout, _ = await asyncio.wait_for(process.communicate(), 15)
            if process.returncode != 0:
                raise NativeError("Native gateway attach failed")
            text = stdout.decode("utf-8")
            # CLI diagnostics may precede the JSON object. Never print either.
            decoder = json.JSONDecoder()
            data = None
            for position, char in enumerate(text):
                if char != "{":
                    continue
                try:
                    candidate, end = decoder.raw_decode(text, position)
                except ValueError:
                    continue
                if isinstance(candidate, dict) and "url" in candidate and not text[end:].strip():
                    data = candidate
                    break
            if data is None:
                raise NativeError("Invalid native gateway attach response")
            url, protocols = data.get("url"), data.get("protocols")
            parts = urlsplit(url) if isinstance(url, str) else None
            if (
                parts is None
                or parts.scheme not in ("ws", "wss")
                or not parts.hostname
                or parts.username
                or parts.password
                or parts.fragment
                or parts.query
            ):
                raise NativeError("Invalid native gateway endpoint")
            # Numeric loopback only: no DNS rebinding or localhost resolution.
            if not ipaddress.ip_address(parts.hostname).is_loopback or not parts.port:
                raise NativeError("Native gateway endpoint must be loopback")
            if (
                not isinstance(protocols, list)
                or len(protocols) != 2
                or protocols[0] != "hermes-gateway-v1"
                or not all(
                    isinstance(p, str) and p and all(c.isalnum() or c in "!#$%&'*+-.^_`|~" for c in p)
                    for p in protocols
                )
            ):
                raise NativeError("Invalid native gateway protocols")
            return url, protocols
        except asyncio.CancelledError:
            raise
        except NativeError:
            raise
        except Exception:
            raise NativeError("Native gateway attach failed") from None
        finally:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()

    async def connect(self) -> NativeGateway:
        """Attach to the existing owner with a fresh private ticket; never recover it."""
        async with self._connect_lock:
            if self._ws is not None and not self._ws.closed:
                return self
            await self.close()
            self._ready.clear()
            try:
                url, protocols = await self._bootstrap()
                trace = aiohttp.TraceConfig()

                async def refuse_redirect(*_):
                    raise NativeError("Native gateway redirects are forbidden")

                trace.on_request_redirect.append(refuse_redirect)
                self._session = aiohttp.ClientSession(
                    trust_env=False, trace_configs=[trace], timeout=aiohttp.ClientTimeout(total=15, connect=10)
                )
                self._ws = await self._session.ws_connect(
                    url,
                    protocols=protocols,
                    timeout=aiohttp.ClientWSTimeout(ws_close=5),
                    max_msg_size=2 * 1024 * 1024,
                    autoping=True,
                )
                if self._ws.protocol != "hermes-gateway-v1":
                    raise NativeError("Native gateway protocol negotiation failed")
                self._reader = asyncio.create_task(self._read())
                await asyncio.wait_for(self._ready.wait(), 10)
                if self.server_request_handler is not None:
                    await self.rpc("client.capabilities", {"server_requests": True})
                self.runtime = await self.rpc("runtime.describe", {})
                return self
            except asyncio.CancelledError:
                await self.close()
                raise
            except Exception:
                await self.close()
                raise NativeError("Native gateway connection failed") from None

    def _fail_pending(self):
        for queue in self._waiters:
            self._deliver(queue, NativeError("Native gateway disconnected; completion is unknown"))
        for future in self._pending.values():
            if not future.done():
                future.set_exception(NativeError("Native gateway disconnected; request outcome may be unknown"))

    async def close(self) -> None:
        """Release this connection and fail pending work without retry or replay."""
        self._fail_pending()
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            self._reader = None
        for task in self._handlers:
            task.cancel()
        if self._handlers:
            await asyncio.gather(*self._handlers, return_exceptions=True)
        self._handlers.clear()
        self._request_tasks.clear()
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        if self._session is not None:
            await self._session.close()
            self._session = None
        self.runtime = None

    async def rpc(self, method: str, params: dict[str, Any], timeout: float = 30) -> Any:
        """Send one native request; an uncertain outcome is never auto-retried."""
        if self._ws is None or self._ws.closed:
            raise NativeError("Native gateway is not connected")
        request_id = str(uuid4())
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._ws.send_json({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        except asyncio.CancelledError:
            raise
        except NativeError:
            raise
        except Exception:
            raise NativeError("Native gateway request failed or timed out; outcome may be unknown") from None
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()

    async def submit_and_wait(
        self,
        session_id: str,
        text: str,
        submission_id: str | None = None,
        surface: str | None = None,
        timeout: float = 180,
    ) -> dict[str, Any]:
        """Subscribe before admission, then await *this* admission's terminal event.

        Returns a dict with text/status, recovery identifiers, terminal_events and
        tool_events (counts of observed matching frames, not tool execution claims).
        A receipt alone is never success. On uncertainty NativeError carries the
        stable submission_id/admission_id for explicit recovery by the caller;
        this client does not reconnect, cancel the turn, or resubmit implicitly.
        """
        submission_id = submission_id if submission_id is not None else str(uuid4())
        admission_id = None
        queue = asyncio.Queue(maxsize=self.EVENT_LIMIT)
        self._waiters.add(queue)
        try:
            async with asyncio.timeout(timeout):
                await self.rpc("session.resume", {"session_id": session_id, "omit_messages": True})
                params = {"session_id": session_id, "submission_id": submission_id, "text": text, "queued": True}
                if surface is not None:
                    params["surface"] = surface
                receipt = await self.rpc("prompt.submit", params)
                if not isinstance(receipt, dict) or not isinstance(receipt.get("admission_id"), str):
                    raise NativeError("Native gateway did not return an admission identifier")
                admission_id = receipt["admission_id"]
                terminal_events = tool_events = 0
                while True:
                    event = await queue.get()
                    if isinstance(event, NativeError):
                        raise event
                    if event.get("session_id") != session_id:
                        continue
                    if event.get("type") == "session.replay_gap":
                        raise NativeError("Native gateway event gap; completion is unknown")
                    payload = event.get("payload", {})
                    if not isinstance(payload, dict):
                        continue
                    # Authority stamps admission_id at the frame level. Some
                    # terminal emitters additionally carry it in the payload.
                    stamped = event.get("admission_id") or payload.get("admission_id")
                    persisted = payload.get("persisted_turn")
                    correlated = stamped == admission_id or (
                        not stamped and isinstance(persisted, dict) and persisted.get("submission_id") == submission_id
                    )
                    if not correlated:
                        continue
                    kind = event.get("type", "")
                    if kind.startswith("tool."):
                        tool_events += 1
                    if kind != "message.complete":
                        continue
                    terminal_events += 1
                    if payload.get("paused"):
                        continue
                    if (
                        payload.get("status") not in (None, "complete")
                        or payload.get("error")
                        or payload.get("failure_reason")
                    ):
                        raise NativeError("Native gateway turn ended unsuccessfully")
                    if not isinstance(payload.get("text"), str):
                        raise NativeError("Native gateway terminal event has no text result")
                    # Normalize only here, after correlation and terminal validation.
                    # prompt.submit receipts must never gain this completion marker.
                    return {
                        "text": payload["text"],
                        "status": "completed",
                        "completed": True,
                        "native_status": payload.get("status"),
                        "session_id": session_id,
                        "submission_id": submission_id,
                        "admission_id": admission_id,
                        "terminal_events": terminal_events,
                        "tool_events": tool_events,
                    }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = NativeError(
                str(exc)
                if isinstance(exc, NativeError)
                else "Native gateway completion timed out or failed; outcome may be unknown"
            )
            error.session_id = session_id
            error.submission_id = submission_id
            error.admission_id = admission_id
            raise error from None
        finally:
            self._waiters.discard(queue)

    async def _server_request(self, frame):
        response = {"jsonrpc": "2.0", "id": frame["id"]}
        try:
            if self.server_request_handler is None:
                raise NotImplementedError
            response["result"] = await asyncio.wait_for(
                self.server_request_handler(frame["method"], frame.get("params", {})), 120
            )
        except NotImplementedError:
            response["error"] = {"code": -32601, "message": "Unsupported client request"}
        except Exception:
            response["error"] = {"code": -32603, "message": "Client request failed"}
        try:
            await self._ws.send_json(response)
        except Exception:
            pass

    @staticmethod
    def _deliver(queue, value):
        if queue.full():
            # Never silently drop a terminal event and later report a false result.
            while not queue.empty():
                queue.get_nowait()
            value = NativeError("Native gateway event backlog overflow; completion is unknown")
        queue.put_nowait(value)

    def _event(self, event):
        if event.get("type") == "gateway.ready":
            self._ready.set()
        if event.get("type") == "request.cancel":
            payload = event.get("payload")
            if isinstance(payload, dict):
                task = self._request_tasks.get(payload.get("id"))
                if task is not None:
                    task.cancel()
        for queue in self._waiters:
            self._deliver(queue, event)
        if self.events.full():
            self.events.get_nowait()
            self.events_dropped += 1
        self.events.put_nowait(event)

    async def _read(self):
        try:
            async for message in self._ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    break
                frame = json.loads(message.data)
                if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                    raise ValueError
                if "method" in frame:
                    if "id" in frame:
                        if len(self._handlers) >= 32:
                            await self._ws.send_json(
                                {
                                    "jsonrpc": "2.0",
                                    "id": frame["id"],
                                    "error": {"code": -32000, "message": "Client request capacity exceeded"},
                                }
                            )
                        else:
                            task = asyncio.create_task(self._server_request(frame))
                            self._handlers.add(task)
                            self._request_tasks[frame["id"]] = task

                            def finished(done, request_id=frame["id"]):
                                self._handlers.discard(done)
                                if self._request_tasks.get(request_id) is done:
                                    self._request_tasks.pop(request_id, None)

                            task.add_done_callback(finished)
                    elif frame["method"] == "event" and isinstance(frame.get("params"), dict):
                        self._event(frame["params"])
                else:
                    future = self._pending.get(frame.get("id"))
                    if future is not None and not future.done():
                        if "error" in frame:
                            future.set_exception(NativeError("Native gateway rejected request"))
                        elif "result" in frame:
                            future.set_result(frame["result"])
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self._fail_pending()
            for task in tuple(self._handlers):
                task.cancel()
            await self._ws.close()
