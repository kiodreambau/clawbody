"""Strict Reachy PCM adapter. Import/construction never touch PortAudio.

Only start() enumerates/validates devices. No default-device or local voice
fallback. PCM is transient signed little-endian 16-bit, mono, 24 kHz.
"""

import asyncio
import queue
import sys
import threading
from collections.abc import Awaitable, Callable


class AudioError(RuntimeError):
    """Actionable, non-provider error safe to display to the operator."""


class ReachyAudio:
    """Bounded PCM transport requiring an exact, unambiguous Reachy device."""

    SAMPLE_RATE = 24000
    BLOCK_FRAMES = 480
    MAX_CAPTURE_BLOCKS = 25  # 500 ms; never retain an unbounded room recording.
    MAX_PLAYBACK_BYTES = 24000 * 2 * 15  # Bounded burst allowance; overflow fails closed.

    def __init__(self, device_name: str = "Reachy Mini Audio") -> None:
        self.device_name = device_name
        self._running = False
        self._input = self._output = self._pump = None
        self._capture = queue.Queue(maxsize=self.MAX_CAPTURE_BLOCKS)
        self._playback = bytearray()
        self._lock = threading.Lock()
        self._played = 0
        self._fault = False

    @property
    def running(self) -> bool:
        """Whether the explicitly opened audio streams are active."""
        return self._running

    @property
    def played_bytes(self) -> int:
        """Return PCM bytes submitted to the device, within one block accuracy."""
        # Submitted to the output device (accuracy limited to one 20 ms block).
        with self._lock:
            return self._played

    def _select(self, devices, direction):
        key = "max_input_channels" if direction == "input" else "max_output_channels"
        matches = [i for i, d in enumerate(devices) if d["name"] == self.device_name and d.get(key, 0) >= 1]
        if len(matches) != 1:
            raise AudioError(
                f"Connect exactly one {self.device_name!r} {direction} device; "
                "no Mac/default-device fallback is allowed."
            )
        return matches[0]

    async def start(self, on_audio_bytes: Callable[[bytes], Awaitable[None]]) -> None:
        """Validate both exact devices before opening transient PCM streams."""
        if self.running:
            return
        if sys.byteorder != "little":
            raise AudioError("Reachy PCM16 requires a little-endian host.")
        try:
            import sounddevice as sd
        except ImportError:
            raise AudioError("Install sounddevice and PortAudio before enabling Reachy voice.") from None
        try:
            devices = sd.query_devices()
            source = self._select(devices, "input")
            sink = self._select(devices, "output")
            fmt = dict(channels=1, dtype="int16", samplerate=self.SAMPLE_RATE)
            # Validate BOTH directions before either stream opens.
            sd.check_input_settings(device=source, **fmt)
            sd.check_output_settings(device=sink, **fmt)
            self._fault = False
            self._input = sd.RawInputStream(
                device=source, blocksize=self.BLOCK_FRAMES, callback=self._capture_audio, **fmt
            )
            self._output = sd.RawOutputStream(
                device=sink, blocksize=self.BLOCK_FRAMES, callback=self._render_audio, **fmt
            )
            self._running = True
            self._output.start()
            self._input.start()
            self._pump = asyncio.create_task(self._send_capture(on_audio_bytes))
        except AudioError:
            await self.stop()
            raise
        except Exception:
            await self.stop()
            raise AudioError(
                "Reachy Mini Audio must support 24000 Hz mono PCM16 input and output. "
                "Check its connection and CoreAudio format, then enable voice again."
            ) from None

    def _capture_audio(self, indata, frames, timing, status):
        if not self.running:
            return
        if status:
            self._fault = True
            return
        try:
            self._capture.put_nowait(bytes(indata))
        except queue.Full:
            # Fail closed instead of silently forwarding old room audio later.
            self._fault = True

    def _render_audio(self, outdata, frames, timing, status):
        size = len(outdata)
        with self._lock:
            count = min(size, len(self._playback)) if self.running else 0
            outdata[:] = bytes(self._playback[:count]) + bytes(size - count)
            del self._playback[:count]
            self._played += count
        if status:
            self._fault = True

    async def _send_capture(self, callback):
        try:
            while self.running:
                if self._fault:
                    raise AudioError("Reachy audio overrun/underrun. Disable voice and check the audio connection.")
                try:
                    data = self._capture.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.005)
                    continue
                await callback(data)
                data = None
        finally:
            # The transport monitors this task, but safety does not depend on it.
            if self.running:
                await self.stop()

    @property
    def task(self) -> asyncio.Task | None:
        """Transport may monitor capture failure without polling device state."""
        return self._pump

    def play(self, pcm: bytes) -> None:
        """Queue bounded PCM playback, failing closed on invalid or excess data."""
        if not self.running:
            return
        if len(pcm) % 2:
            raise AudioError("Invalid PCM16 playback frame.")
        with self._lock:
            if len(self._playback) + len(pcm) > self.MAX_PLAYBACK_BYTES:
                raise AudioError("Reachy playback buffer full; disable voice and retry.")
            self._playback.extend(pcm)

    def clear(self) -> None:
        """Drop pending playback, including PortAudio output already queued."""
        with self._lock:
            self._playback.clear()
        if self._output is not None and self.running:
            # Abort drops PortAudio's queued output as well as our own PCM.
            try:
                self._output.abort()
                self._output.start()
            except Exception:
                self._fault = True

    async def stop(self) -> None:
        """Stop both devices and clear all transient capture and playback buffers."""
        self._running = False
        # No await before hardware stops and queues clear.
        for stream in (self._input, self._output):
            if stream is not None:
                try:
                    stream.abort()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
        self._input = self._output = None
        with self._lock:
            self._playback.clear()
        while True:
            try:
                self._capture.get_nowait()
            except queue.Empty:
                break
        task, self._pump = self._pump, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
