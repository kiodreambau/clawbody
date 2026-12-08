"""Software-only tests: no PortAudio import, enumeration, or hardware access."""

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def device(name, inputs=0, outputs=0):
    return dict(name=name, max_input_channels=inputs, max_output_channels=outputs)


class FakeStream:
    def __init__(self, **kwargs):
        self.options = kwargs
        self.active = False
        self.closed = False

    def start(self):
        self.active = True

    def abort(self):
        self.active = False

    def close(self):
        self.closed = True


class FakeSoundDevice:
    def __init__(self, devices):
        self.devices = devices
        self.streams = []
        self.checks = []

    def query_devices(self):
        return self.devices

    def check_input_settings(self, **kwargs):
        self.checks.append(("input", kwargs))

    def check_output_settings(self, **kwargs):
        self.checks.append(("output", kwargs))

    def RawInputStream(self, **kwargs):  # noqa: N802 - mirrors sounddevice's API
        stream = FakeStream(**kwargs)
        self.streams.append(stream)
        return stream

    RawOutputStream = RawInputStream


class SelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_directional_selection_and_transient_pcm(self):
        from kiohermes.audio import ReachyAudio

        sd = FakeSoundDevice(
            [device("MacBook", 1, 2), device("Reachy Mini Audio", 1), device("Reachy Mini Audio", outputs=2)]
        )
        received = []

        async def receive(data):
            received.append(data)

        with patch.dict(sys.modules, sounddevice=sd):
            audio = ReachyAudio()
            self.assertEqual(sd.streams, [])
            await audio.start(receive)
            self.assertEqual([x[1]["device"] for x in sd.checks], [1, 2])
            self.assertTrue(all(x[1]["samplerate"] == 24000 for x in sd.checks))
            source, sink = sd.streams
            source.options["callback"](b"\x01\x00" * 480, 480, None, False)
            await asyncio.sleep(0.03)
            self.assertEqual(received, [b"\x01\x00" * 480])
            audio.play(b"\x02\x00" * 480)
            out = bytearray(960)
            sink.options["callback"](out, 480, None, False)
            self.assertEqual(out, b"\x02\x00" * 480)
            self.assertEqual(audio.played_bytes, 960)
            audio.play(b"\x03\x00" * 480)
            audio.clear()
            sink.options["callback"](out, 480, None, False)
            self.assertEqual(out, bytes(960))
            await audio.stop()
            self.assertTrue(all(s.closed for s in sd.streams))
            self.assertFalse(audio.running)

    async def test_missing_or_ambiguous_never_falls_back(self):
        from kiohermes.audio import AudioError, ReachyAudio

        cases = [
            [device("MacBook", 1, 2)],
            [device("Reachy Mini Audio USB", 1, 2)],
            [device("Reachy Mini Audio", 1, 2), device("Reachy Mini Audio", 1, 2)],
        ]
        for devices in cases:
            sd = FakeSoundDevice(devices)
            with patch.dict(sys.modules, sounddevice=sd):
                with self.assertRaises(AudioError):
                    await ReachyAudio().start(lambda data: None)
                self.assertEqual(sd.streams, [])
                self.assertEqual(sd.checks, [])

    async def test_buffers_are_bounded_and_capture_overrun_closes_streams(self):
        from kiohermes.audio import AudioError, ReachyAudio

        sd = FakeSoundDevice([device("Reachy Mini Audio", 1, 2)])
        received = []

        async def receive(data):
            received.append(data)

        with patch.dict(sys.modules, sounddevice=sd):
            audio = ReachyAudio()
            await audio.start(receive)
            audio.play(bytes(audio.MAX_PLAYBACK_BYTES))
            with self.assertRaises(AudioError):
                audio.play(b"\0\0")
            source = sd.streams[0]
            for _ in range(audio.MAX_CAPTURE_BLOCKS + 1):
                source.options["callback"](bytes(960), 480, None, False)
            pump = audio.task
            with self.assertRaises(AudioError):
                await pump
            self.assertFalse(audio.running)
            self.assertEqual(received, [])
            self.assertEqual(audio._capture.qsize(), 0)
            self.assertEqual(len(audio._playback), 0)
            self.assertTrue(all(s.closed for s in sd.streams))

    async def test_partial_stream_open_failure_closes_all_created_streams(self):
        from kiohermes.audio import AudioError, ReachyAudio

        sd = FakeSoundDevice([device("Reachy Mini Audio", 1, 2)])

        def reject_output(**kwargs):
            raise RuntimeError("output unavailable")

        sd.RawOutputStream = reject_output
        with patch.dict(sys.modules, sounddevice=sd):
            audio = ReachyAudio()
            with self.assertRaises(AudioError):
                await audio.start(lambda data: None)
            self.assertFalse(audio.running)
            self.assertEqual(len(sd.streams), 1)
            self.assertTrue(sd.streams[0].closed)

    async def test_unsupported_format_never_opens_stream(self):
        from kiohermes.audio import AudioError, ReachyAudio

        sd = FakeSoundDevice([device("Reachy Mini Audio", 1, 2)])

        def reject(**kwargs):
            raise RuntimeError("host implementation detail")

        sd.check_output_settings = reject
        with patch.dict(sys.modules, sounddevice=sd):
            with self.assertRaisesRegex(AudioError, "24000") as caught:
                await ReachyAudio().start(lambda data: None)
            self.assertIsNone(caught.exception.__cause__)
            self.assertEqual(sd.streams, [])


if __name__ == "__main__":
    unittest.main()
