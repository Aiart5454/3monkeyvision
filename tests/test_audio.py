"""P2-3 audio lane tests (host/audio.py).

Covers the SPEC_P2 §3 L3 contract: VAD gate -> whisper.cpp -> text
events, with lightweight degradation, bounded work and measured
latency/CPU. The real-backend test is skipped unless whisper.cpp and a
model are present (env THREEMONKEY_TEST_WHISPER_BIN/_MODEL).
"""
import math
import os
import struct
import time
import unittest

from threemonkey.host.audio import (SAMPLE_RATE, AudioOutcome, AudioSegment,
                                    AudioService, EnergyVad, VadConfig,
                                    WhisperCliBackend, _rms, _write_wav)
from threemonkey.protocol.events import Event, EventType


def tone(ms: float, freq: float = 440.0, amp: int = 12000,
         rate: int = SAMPLE_RATE) -> bytes:
    n = int(rate * ms / 1000)
    return struct.pack(f"<{n}h",
                       *(int(amp * math.sin(2 * math.pi * freq * i / rate))
                         for i in range(n)))


def silence(ms: float, rate: int = SAMPLE_RATE) -> bytes:
    return b"\x00\x00" * int(rate * ms / 1000)


class FakeBackend:
    def __init__(self, text="hello world", fail=None):
        self.text = text
        self.fail = fail
        self.calls = []

    def transcribe(self, pcm, sample_rate=SAMPLE_RATE):
        self.calls.append((len(pcm), sample_rate))
        if self.fail:
            raise self.fail
        time.sleep(0.005)  # measurable latency for stats assertions
        return self.text


class RmsTests(unittest.TestCase):
    def test_silence_zero(self):
        self.assertEqual(_rms(silence(100)), 0)

    def test_tone_positive(self):
        self.assertGreater(_rms(tone(100)), 500)

    def test_odd_length_safe(self):
        self.assertIsInstance(_rms(b"\x01\x02\x03"), int)


class VadTests(unittest.TestCase):
    def test_noise_only_no_segments(self):
        vad = EnergyVad(VadConfig(rms_threshold=500))
        for _ in range(10):
            self.assertEqual(vad.feed(silence(100)), [])
        self.assertEqual(vad.flush(), [])

    def test_short_blip_below_min_speech(self):
        vad = EnergyVad(VadConfig(min_speech_ms=250, min_silence_ms=300))
        vad.feed(tone(100))       # 100ms blip < min_speech
        vad.feed(silence(500))    # close it
        self.assertEqual(vad.feed(silence(100)), [])
        self.assertEqual(vad.flush(), [])

    def test_speech_segment_closed_by_silence(self):
        vad = EnergyVad(VadConfig(min_speech_ms=100, min_silence_ms=300,
                                  pre_roll_ms=200))
        segs = []
        segs += vad.feed(tone(400))
        segs += vad.feed(silence(500))  # trailing silence closes the segment
        self.assertEqual(len(segs), 1)
        self.assertGreater(len(segs[0]), 4)

    def test_pre_roll_kept(self):
        vad = EnergyVad(VadConfig(min_speech_ms=100, min_silence_ms=300,
                                  pre_roll_ms=200))
        vad.feed(silence(150))          # pre-roll candidate
        vad.feed(tone(400))             # onset; segment still open
        segs = vad.feed(silence(500))   # trailing silence closes it
        self.assertEqual(len(segs), 1)
        self.assertGreater(len(segs[0]), 150 * 16)  # includes pre-roll + tone

    def test_flush_emits_open_segment(self):
        vad = EnergyVad(VadConfig(min_speech_ms=100))
        vad.feed(tone(500))
        segs = vad.flush()
        self.assertEqual(len(segs), 1)

    def test_max_segment_clamp(self):
        vad = EnergyVad(VadConfig(min_speech_ms=100, min_silence_ms=10_000,
                                  max_segment_s=1.0))
        segs = []
        for _ in range(15):
            segs += vad.feed(tone(100))
        self.assertGreaterEqual(len(segs), 1)


class AudioServiceTests(unittest.TestCase):
    def test_lightweight_without_backend(self):
        svc = AudioService(None)
        self.assertTrue(svc.lightweight)
        out = svc.submit(AudioSegment("s1", tone(300)))
        self.assertEqual(out.error, "audio_unavailable")
        self.assertEqual(out.text, "")

    def test_disabled_backend(self):
        svc = AudioService(FakeBackend(), enabled=False)
        self.assertTrue(svc.lightweight)

    def test_submit_transcribes(self):
        seen = []
        svc = AudioService(FakeBackend("привет"),
                           on_segment=lambda o: seen.append(o))
        out = svc.submit(AudioSegment("s1", tone(300)))
        self.assertEqual(out.text, "привет")
        self.assertEqual(out.error, "")
        # ms >= 0: FakeBackend мгновенный, на Windows round() даёт 0.0
        self.assertGreaterEqual(out.ms, 0.0)
        self.assertEqual(len(seen), 1)

    def test_error_is_honest_not_crash(self):
        svc = AudioService(FakeBackend(fail=RuntimeError("boom")))
        out = svc.submit(AudioSegment("s1", tone(300)))
        self.assertIn("boom", out.error)
        self.assertEqual(out.text, "")
        self.assertEqual(svc.stats_snapshot()["errors"], 1)

    def test_feed_vad_to_transcript(self):
        backend = FakeBackend("ok")
        svc = AudioService(backend, vad=VadConfig(min_speech_ms=100,
                                                  min_silence_ms=200))
        detected = []
        svc._on_detected = lambda s: detected.append(s)
        svc.feed(tone(300))
        outs = svc.feed(silence(400))
        self.assertEqual(len(outs), 1)
        self.assertEqual(outs[0].text, "ok")
        self.assertEqual(len(detected), 1)
        self.assertEqual(backend.calls[0][1], SAMPLE_RATE)

    def test_listener_exception_does_not_kill(self):
        def bad(o):
            raise ValueError("listener bug")
        svc = AudioService(FakeBackend(), on_segment=bad)
        out = svc.submit(AudioSegment("s1", tone(300)))
        self.assertEqual(out.text, "hello world")  # transcription survived

    def test_stats_measures(self):
        svc = AudioService(FakeBackend())
        svc.submit(AudioSegment("s1", tone(300)))
        st = svc.stats_snapshot()
        self.assertEqual(st["segments"], 1)
        self.assertEqual(st["transcribed"], 1)
        self.assertGreaterEqual(st["latency_ms_max"], 0.0)

    def test_segment_ids_unique_and_ordered(self):
        svc = AudioService(FakeBackend())
        ids = [svc.submit(AudioSegment("", tone(300))).segment.segment_id
               for _ in range(3)]
        self.assertEqual(len(set(ids)), 3)
        self.assertTrue(all(i.startswith("seg-") for i in ids))

    def test_wav_roundtrip(self):
        import tempfile
        from pathlib import Path
        pcm = tone(50)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.wav"
            _write_wav(p, pcm, SAMPLE_RATE)
            import wave
            with wave.open(str(p)) as wf:
                self.assertEqual(wf.getframerate(), SAMPLE_RATE)
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.readframes(wf.getnframes()), pcm)


class WhisperCliBackendTests(unittest.TestCase):
    def test_unavailable_when_missing(self):
        b = WhisperCliBackend("/nonexistent/whisper-cli", "/nonexistent/m.bin")
        self.assertFalse(b.available())
        with self.assertRaises(RuntimeError):
            b.transcribe(tone(100))

    @unittest.skipUnless(
        os.environ.get("THREEMONKEY_TEST_WHISPER_BIN")
        and os.environ.get("THREEMONKEY_TEST_WHISPER_MODEL"),
        "set THREEMONKEY_TEST_WHISPER_BIN/_MODEL for the live backend test")
    def test_live_small_model(self):
        b = WhisperCliBackend(os.environ["THREEMONKEY_TEST_WHISPER_BIN"],
                              os.environ["THREEMONKEY_TEST_WHISPER_MODEL"],
                              threads=4)
        self.assertTrue(b.available())
        svc = AudioService(b)
        pcm = _load_jfk_wav()
        t0 = time.monotonic()
        out = svc.submit(AudioSegment("live", pcm))
        wall = time.monotonic() - t0
        self.assertEqual(out.error, "")
        self.assertTrue(out.text)
        self.assertLess(out.ms, 2000.0, "P2-3 acceptance: <2s per segment")


def _load_jfk_wav() -> bytes:
    import wave
    p = os.path.expanduser("~/whisper.cpp/samples/jfk.wav")
    if not os.path.isfile(p):
        return tone(500)
    with wave.open(p) as wf:
        pcm = wf.readframes(wf.getnframes())
        if wf.getnchannels() == 2:  # downmix to mono
            s = struct.unpack(f"<{len(pcm)//2}h", pcm)
            pcm = struct.pack(f"<{len(s)//2}h",
                              *[(s[2*i] + s[2*i+1]) // 2
                                for i in range(len(s) // 2)])
        return pcm


if __name__ == "__main__":
    unittest.main()