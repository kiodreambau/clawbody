"""Private local control plane. Boot is silent/off; voice is explicit and optional."""

from __future__ import annotations

import asyncio
import fcntl
import json
import math
import os
import signal
import stat
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp

from .config import Config, atomic_json, load_openai_key, read_json

if TYPE_CHECKING:
    from .native import NativeGateway
    from .realtime import RealtimeVoice

VERSION = "0.2.0rc1"


class ControlError(RuntimeError):
    """Sanitized local control failure safe to send over private IPC."""


class Runtime:
    """Single-owner private controller; activation never survives explicit off."""

    def __init__(
        self,
        config: Config | None = None,
        *,
        native_factory: Callable[[], NativeGateway] | None = None,
        voice_factory: Callable[..., RealtimeVoice] | None = None,
        key_loader: Callable[[], str | None] | None = None,
        monitor_device: bool = True,
    ) -> None:
        self.config = config or Config.load()
        self.native_factory = native_factory
        self.voice_factory = voice_factory
        self.key_loader = key_loader or (lambda: load_openai_key(self.config))
        self.monitor_device = monitor_device
        self.native = None
        self.voice = None
        self.audio_state = "off"
        self.last_error = None
        self.session_id = None
        self.provider = None
        self.model = None
        self.server = None
        self.lock = None
        self.watcher = None
        self.http = None
        self.started = time.time()
        self.device_state = {"reachable": False, "ready": False}
        self._closed = False
        self._voice_lock = asyncio.Lock()
        self._activation = None
        self._native_lock = asyncio.Lock()
        path = self.config.state_dir / "session.json"
        if path.exists():
            value = read_json(path)
            if isinstance(value, dict):
                self.session_id = value.get("session_id")
                self.provider = value.get("provider")
                self.model = value.get("model")

    async def start(self) -> Runtime:
        """Own private IPC and optional device monitoring, with voice still off."""
        self.config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = self.config.state_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ControlError("unsafe_state_directory")
        os.chmod(self.config.state_dir, 0o700)
        self.lock = open(self.config.state_dir / "runtime.lock", "a+")
        os.chmod(self.config.state_dir / "runtime.lock", 0o600)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            self.lock = None
            raise ControlError("already_running") from None
        self._closed = False
        path = self.config.socket_path
        if path.exists():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                self.lock.close()
                self.lock = None
                raise ControlError("unsafe_socket_path")
            path.unlink()
        self.server = await asyncio.start_unix_server(self._client, path=str(path), limit=65536)
        os.chmod(path, 0o600)
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=0.8), trust_env=False)
        if self.monitor_device:
            self.watcher = asyncio.create_task(self._watch_device())
        self._publish()
        return self

    def status(self) -> dict[str, Any]:
        """Return metadata only, never secrets, audio or conversation contents."""
        return {
            "version": VERSION,
            "pid": os.getpid(),
            "uptime_seconds": round(time.time() - self.started, 1),
            "audio_state": self.audio_state,
            "last_error": self.last_error,
            "session_id": self.session_id,
            "provider": self.provider,
            "model": self.model,
            "device": self.device_state,
            "socket": str(self.config.socket_path),
            "realtime_model": self.config.realtime_model,
            "voice": self.config.realtime_voice,
            "physical_button_event": "not_exposed_on_detected_lite_sdk",
            "antenna_activation": False,
        }

    def _publish(self):
        atomic_json(self.config.state_dir / "status.json", self.status())

    async def _client(self, reader, writer):
        response = {"ok": False, "error": "invalid_request"}
        try:
            data = await asyncio.wait_for(reader.readline(), timeout=10)
            if not data or len(data) > 65536:
                raise ControlError("invalid_request")
            item = json.loads(data)
            if not isinstance(item, dict) or not isinstance(item.get("params", {}), dict):
                raise ControlError("invalid_request")
            result = await self.handle(item.get("method"), item.get("params", {}))
            response = {"ok": True, "result": result}
        except ControlError as error:
            response = {"ok": False, "error": str(error)}
        except Exception:
            response = {"ok": False, "error": "operation_failed_see_local_status"}
        try:
            writer.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def _gateway(self):
        async with self._native_lock:
            if self.native is None:
                if self.native_factory:
                    candidate = self.native_factory()
                else:
                    from .native import NativeGateway

                    candidate = NativeGateway(hermes_command=self.config.hermes_command)
                await candidate.connect()
                self.native = candidate
        return self.native

    def _save_session(self):
        atomic_json(
            self.config.state_dir / "session.json",
            {"session_id": self.session_id, "provider": self.provider, "model": self.model},
        )

    async def _resume(self):
        if not self.session_id:
            raise ControlError("session_not_bound")
        gateway = await self._gateway()
        await gateway.rpc("session.resume", {"session_id": self.session_id, "omit_messages": True})
        return gateway

    async def handle(self, method: str, params: dict[str, Any]) -> Any:
        """Dispatch a bounded local request without enabling media implicitly."""
        if method in ("status", "ping"):
            return self.status()
        if method == "off":
            await self._off()
            return {"audio_state": "off"}
        if method == "on":
            return await self._on()
        if method == "session.current":
            if self.session_id:
                await self._session_models()
            return {"session_id": self.session_id, "provider": self.provider, "model": self.model}
        if method == "session.list":
            return await self._list_sessions()
        if method == "session.bind":
            return await self._bind_session(params)
        if method == "session.models":
            return await self._session_models()
        if method == "session.new":
            return await self._new_session(params)
        if method in ("submit", "agent_task"):
            return await self._submit(method, params)
        if method == "devices":
            return {
                "robot": await self._robot_get("/api/daemon/status"),
                "button": "No programmable Lite physical-button event exposed; use software on/off. Power return does not grant recording permission.",
            }
        if method == "head.nudge":
            return await self._head_nudge(params)
        raise ControlError("unknown_method")

    async def _list_sessions(self):
        gateway = await self._gateway()
        result = await gateway.rpc("session.list", {"scope": "live", "limit": 200})
        rows = result.get("sessions", result.get("data", [])) if isinstance(result, dict) else result
        if not isinstance(rows, list):
            raise ControlError("invalid_native_session_list")
        allowed = {"session_id", "id", "title", "model", "provider", "cwd", "source", "busy"}
        return {
            "sessions": [
                {key: value for key, value in row.items() if key in allowed} for row in rows if isinstance(row, dict)
            ]
        }

    async def _bind_session(self, params):
        value = params.get("session_id")
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ControlError("invalid_session_id")
        gateway = await self._gateway()
        await gateway.rpc("session.resume", {"session_id": value, "omit_messages": True})
        self.session_id = value
        self.provider = None
        self.model = None
        await self._session_models()
        self._save_session()
        self._publish()
        return {"session_id": value, "status": "bound"}

    async def _session_models(self):
        gateway = await self._resume()
        session_id = self.session_id
        result = await gateway.rpc("model.options", {"session_id": session_id, "include_unconfigured": False})
        if self.session_id == session_id and isinstance(result, dict):
            self.provider = result.get("provider") if isinstance(result.get("provider"), str) else None
            self.model = result.get("model") if isinstance(result.get("model"), str) else None
            self._save_session()
            self._publish()
        return result

    async def _new_session(self, params):
        if not params.get("provider") or not params.get("model"):
            choices = await self.handle("session.models", {}) if self.session_id else []
            return {"status": "choose_model", "question": "Welches Modell möchtest du verwenden?", "options": choices}
        provider, model = params["provider"], params["model"]
        if not all(isinstance(value, str) and value.strip() and len(value) <= 256 for value in [provider, model]):
            raise ControlError("invalid_model_selection")
        cwd = str(Path(params.get("cwd", str(self.config.home))).expanduser().resolve())
        if not Path(cwd).is_dir():
            raise ControlError("invalid_working_directory")
        gateway = await self._gateway()
        result = await gateway.rpc(
            "session.create",
            {
                "request_id": params.get("request_id") or uuid.uuid4().hex,
                "source": "gui",
                "cwd": cwd,
                "provider": provider,
                "model": model,
                "yolo": False,
            },
        )
        session_id = result.get("session_id") if isinstance(result, dict) else None
        if not session_id and isinstance(result, dict):
            snapshot = result.get("snapshot", {})
            if isinstance(snapshot, dict):
                session_id = snapshot.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise ControlError("native_session_creation_missing_id")
        self.session_id = session_id
        self.provider = provider
        self.model = model
        self._save_session()
        self._publish()
        # Close the actual provider context. Explicit on creates a fresh voice;
        # no old conversation, callbacks, replay or unsolicited startup ping.
        try:
            await self._off()
        except Exception:
            self.last_error = "voice_context_close_failed"
            self._publish()
        return {"session_id": session_id, "provider": provider, "model": model, "status": "created"}

    async def _submit(self, method, params):
        text = params.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 32000:
            raise ControlError("invalid_task_text")
        gateway = await self._resume()
        submission = params.get("submission_id") or uuid.uuid4().hex
        if not isinstance(submission, str) or not 1 <= len(submission) <= 256:
            raise ControlError("invalid_submission_id")
        session_id = self.session_id
        if method == "agent_task" or params.get("wait") is True:
            return await gateway.submit_and_wait(
                session_id, text, submission_id=submission, surface="voice-live" if method == "agent_task" else None
            )
        result = await gateway.rpc(
            "prompt.submit", {"session_id": session_id, "submission_id": submission, "text": text, "queued": True}
        )
        return {"status": "queued", "session_id": session_id, "submission_id": submission, "receipt": result}

    async def _voice_execute(self, operation, arguments):
        mapping = {
            "agent_task": "agent_task",
            "new_session": "session.new",
            "session_models": "session.models",
            "session_current": "session.current",
        }
        if operation not in mapping:
            raise ControlError("unknown_voice_operation")
        return await self.handle(mapping[operation], arguments)

    async def _on(self):
        # Reserve a cancellable attempt BEFORE native attach, key lookup or audio.
        async with self._voice_lock:
            if self.voice is not None and self.voice.running and self.audio_state == "on":
                return {"audio_state": "on"}
            if self._activation is None:
                self.audio_state = "connecting"
                self._publish()
                self._activation = asyncio.create_task(self._activate())
            activation = self._activation
        try:
            return await asyncio.shield(activation)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                await self._off()
                raise
            raise ControlError("voice_activation_cancelled") from None

    async def _activate(self):
        voice = None
        try:
            await self._resume()
            if self._activation is not asyncio.current_task():
                raise asyncio.CancelledError
            key = await asyncio.to_thread(self.key_loader)
            if not key:
                raise ControlError("needs_openai_key")
            factory = self.voice_factory
            if factory is None:
                from .realtime import RealtimeVoice

                factory = RealtimeVoice
            voice = factory(
                api_key=key,
                model=self.config.realtime_model,
                voice=self.config.realtime_voice,
                execute=self._voice_execute,
                device_name=self.config.device_name,
            )
            self.voice = voice
            await voice.start()
            if self._activation is not asyncio.current_task():
                raise asyncio.CancelledError
            self.audio_state = "on"
            self.last_error = None
            self._publish()
            return {"audio_state": "on", "model": self.config.realtime_model}
        except BaseException as error:
            if voice is not None:
                await voice.stop()
            if self._activation is asyncio.current_task():
                self.voice = None
                self.audio_state = "off"
                self.last_error = str(error) if isinstance(error, ControlError) else "realtime_start_failed"
                self._publish()
            if isinstance(error, (asyncio.CancelledError, ControlError)):
                raise
            raise ControlError("realtime_start_failed_no_local_fallback") from None
        finally:
            if self._activation is asyncio.current_task():
                self._activation = None

    async def _off(self):
        async with self._voice_lock:
            activation, self._activation = self._activation, None
            voice, self.voice = self.voice, None
            self.audio_state = "off"
            if self.server:
                self._publish()
            if activation is not None:
                activation.cancel()
                await asyncio.gather(activation, return_exceptions=True)
            if voice is not None:
                await voice.stop()

    async def _robot_get(self, path, body=None):
        if self.http is None:
            raise ControlError("runtime_not_started")
        method = "GET" if body is None else "POST"
        async with self.http.request(
            method, self.config.daemon_url + path, json=body, allow_redirects=False
        ) as response:
            if response.status != 200:
                raise ControlError("robot_api_unavailable")
            raw = await response.content.read(65537)
            if len(raw) > 65536:
                raise ControlError("robot_response_too_large")
            return json.loads(raw)

    async def _watch_device(self):
        last_start = 0.0
        while True:
            try:
                value = await self._robot_get("/api/daemon/status")
                backend = value.get("backend_status") or {}
                alive = backend.get("last_alive")
                fresh = (
                    isinstance(alive, (int, float)) and not isinstance(alive, bool) and -0.5 <= time.time() - alive <= 2
                )
                errors = (backend.get("control_loop_stats") or {}).get("nb_error", 0)
                ready = (
                    value.get("state") == "running"
                    and backend.get("ready") is True
                    and not backend.get("error")
                    and not value.get("error")
                    and fresh
                    and errors == 0
                )
                self.device_state = {
                    "reachable": True,
                    "ready": ready,
                    "state": value.get("state"),
                    "motors": backend.get("motor_control_mode"),
                    "wireless": value.get("wireless_version"),
                }
                if not ready and self.audio_state in ("on", "connecting"):
                    await self._off()
                if self.voice is not None and not self.voice.running and self.audio_state == "on":
                    await self._off()
                if (
                    self.config.manage_robot
                    and value.get("state") in ["stopped", "error", "not_running"]
                    and time.monotonic() - last_start >= 10
                ):
                    last_start = time.monotonic()
                    await self._robot_get("/api/daemon/start?wake_up=false", {})
            except asyncio.CancelledError:
                raise
            except Exception:
                self.device_state = {"reachable": False, "ready": False}
                if self.audio_state in ("on", "connecting"):
                    await self._off()
            await asyncio.sleep(2)

    async def _head_nudge(self, params):
        amount = params.get("yaw_degrees")
        if (
            isinstance(amount, bool)
            or not isinstance(amount, (int, float))
            or not math.isfinite(amount)
            or not 0 < abs(amount) <= 5
        ):
            raise ControlError("head_yaw_must_be_nonzero_and_at_most_five_degrees")
        motors = await self._robot_get("/api/motors/status")
        if motors.get("mode") != "enabled":
            raise ControlError("motors_disabled_no_implicit_enable")
        original = await self._robot_get("/api/state/present_head_pose?use_pose_matrix=false")
        body = await self._robot_get("/api/state/present_body_yaw")
        target = {**original, "yaw": original["yaw"] + math.radians(amount)}

        async def move(pose):
            job = await self._robot_get(
                "/api/move/goto", {"head_pose": pose, "body_yaw": body, "duration": 1.5, "interpolation": "minjerk"}
            )
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                running = await self._robot_get("/api/move/running")
                if job["uuid"] not in {entry["uuid"] for entry in running}:
                    await asyncio.sleep(0.6)
                    return await self._robot_get("/api/state/present_head_pose?use_pose_matrix=false")
                await asyncio.sleep(0.1)
            raise ControlError("head_trajectory_timeout")

        result = {"requested_yaw_degrees": amount, "original": original, "antenna_commands_sent": False}
        try:
            result["outbound"] = await move(target)
            result["measured_yaw_delta_degrees"] = math.degrees(result["outbound"]["yaw"] - original["yaw"])
        finally:
            result["returned"] = await move(original)
            result["return_error_degrees"] = math.degrees(result["returned"]["yaw"] - original["yaw"])
        return result

    async def close(self) -> None:
        """Close voice, native transport and private IPC owned by this runtime."""
        if self._closed:
            return
        self._closed = True
        if self.watcher:
            self.watcher.cancel()
            await asyncio.gather(self.watcher, return_exceptions=True)
            self.watcher = None
        await self._off()
        if self.native is not None:
            await self.native.close()
            self.native = None
        if self.http:
            await self.http.close()
            self.http = None
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
            self.config.socket_path.unlink(missing_ok=True)
        if self.lock:
            self.lock.close()
            self.lock = None


async def request(path: Path | str, method: str, params: dict[str, Any] | None = None, timeout: float = 195) -> Any:
    """Send a single bounded private IPC request without implicit daemon startup."""
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(path), limit=2 * 1024 * 1024), timeout=3)
    try:
        writer.write(json.dumps({"method": method, "params": params or {}}).encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        value = json.loads(line)
        if not value.get("ok"):
            raise ControlError(value.get("error", "request_failed"))
        return value["result"]
    finally:
        writer.close()
        await writer.wait_closed()


async def serve(config: Config) -> None:
    """Run silently off until a signal or the owning supervisor pipe closes."""
    runtime = Runtime(config)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in [signal.SIGTERM, signal.SIGINT]:
        loop.add_signal_handler(number, stop.set)
    parent_fd = None
    raw = os.environ.pop("KIYO_SUPERVISOR_FD", None)
    if raw is not None:
        parent_fd = int(raw)
        if not stat.S_ISFIFO(os.fstat(parent_fd).st_mode):
            raise ControlError("invalid_parent_lifetime_pipe")
        os.set_inheritable(parent_fd, False)

        def parent_event():
            try:
                if not os.read(parent_fd, 1):
                    stop.set()
            except OSError:
                stop.set()

        loop.add_reader(parent_fd, parent_event)
    try:
        await runtime.start()
        print(json.dumps({"event": "runtime_ready", "version": VERSION, "audio_state": "off"}), flush=True)
        await stop.wait()
    finally:
        await runtime.close()
        if parent_fd is not None:
            loop.remove_reader(parent_fd)
            os.close(parent_fd)
