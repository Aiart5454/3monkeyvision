"""Run from repository root with unittest discover. No device or model needed."""
import io
import tempfile
import unittest
import wave
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import live_audio_test as smoke
from threemonkey.host.audio import AudioService, AudioSegment, VadConfig


class Stub:
    def __init__(self, text="hello"):
        self.calls = 0
        self.text = text

    def available(self):
        return True

    def transcribe(self, pcm, sample_rate):
        self.calls += 1
        return self.text


def fixture(path, rate, channels=1):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((channels, 2, rate, 0, "NONE", "NONE"))
        stream.writeframes(b"\x00\x10" * rate * channels)


class ReviewTests(unittest.TestCase):
    def test_duration(self):
        svc = AudioService(Stub())
        svc.submit(AudioSegment("a", bytes(32000)))
        self.assertAlmostEqual(svc.stats_snapshot()["audio_ms_total"], 1000)
        svc.submit(AudioSegment("b", bytes(8000), sample_rate=8000))
        self.assertAlmostEqual(svc.stats_snapshot()["audio_ms_total"], 1500)

    def test_disabled_stream(self):
        for backend in (None, Stub()):
            with self.subTest(backend=backend):
                events = []
                svc = AudioService(backend, enabled=False,
                                   vad=VadConfig(min_speech_ms=100, min_silence_ms=200),
                                   on_segment=events.append, on_detected=events.append)
                before = svc.stats_snapshot()
                tone = b"\x00\x10" * 4800
                outcomes = svc.feed(tone) + svc.feed(bytes(12800))
                outcomes += svc.feed(tone) + svc.flush()
                if backend is not None:
                    self.assertEqual(backend.calls, 0)
                self.assertEqual(events, [])
                self.assertEqual(outcomes, [])
                self.assertEqual(svc.stats_snapshot(), before)
                self.assertEqual(svc.submit(AudioSegment("x", tone)).error,
                                 "audio_unavailable")

    def test_wav_rates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.wav"
            for rate in (8000, 16000, 44100, 48000):
                for channels in (1, 2):
                    with self.subTest(rate=rate, channels=channels):
                        fixture(path, rate, channels)
                        pcm = smoke.load_wav_mono16k(str(path))
                        self.assertEqual(len(pcm), 32000)
                        self.assertTrue(any(pcm))

    def test_smoke_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.wav"
            fixture(path, 16000)
            for value, expected in (("", 1), ("   ", 1), ("hello", 0)):
                with self.subTest(value=value):
                    out = io.StringIO()
                    backend = Stub(value)
                    with patch.multiple(smoke, MODEL=str(path), WAV=str(path)), \
                            patch.object(smoke, "WhisperCliBackend", return_value=backend), \
                            redirect_stdout(out):
                        rc = smoke.main()
                    self.assertGreater(backend.calls, 0)
                    self.assertEqual(rc, expected, out.getvalue())
                    self.assertEqual("P2-3_ACCEPTANCE_OK" in out.getvalue(), rc == 0)
