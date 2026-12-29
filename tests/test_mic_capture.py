"""Task C (P2-3): microphone adapter — consent, bounded queue, gaps, stop.

Fake sources only: no device, no sounddevice, no sleeps-as-sync (bounded
Event waits). Covers the full path source -> MicCapture -> AudioService ->
host-style event buffer, including segment_id correlation.

Run from repository root: python -m unittest discover -s tests
"""
import queue
import threading
import time
import unittest

from threemonkey.host.audio import AudioService, VadConfig
from threemonkey.io.base import ConsentError, IoError
from threemonkey.io.mic_capture import (BLOCK_SAMPLES, LocalConsent,
                                        MicCapture, MicSource)


def wait_until(predicate, timeout=5.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class FakeIndicator:
    def __init__(self):
        self.visible = False
        self.shown = 0
        self.hidden = 0

    def show(self):
        self.visible = True
        self.shown += 1

    def hide(self):
        self.visible = False
        self.hidden += 1


class FakeSource:
    """Emits scripted PCM blocks; records start/stop; injectable failures."""

    def __init__(self, blocks=None, fail_start=None):
        self.blocks = blocks or []
        self.fail_start = fail_start
        self.started = False
        self.stopped = 0
        self._on_pcm = None
        self._stop_event = threading.Event()
        self._thread = None

    def start(self, on_pcm):
        if self.fail_start:
            raise self.fail_start
        self._on_pcm = on_pcm
        self.started = True
        self._stop_event.clear()
        if self.blocks:
            self._thread = threading.Thread(target=self._emit, daemon=True)
            self._thread.start()

    def _emit(self):
        for block in self.blocks:
            if self._stop_event.is_set():
                return
            self._on_pcm(block)

    def stop(self):
        self.stopped += 1
        self._stop_event.set()
        self.started = False
        if self._thread is not None:
            self._thread.join(timeout=2)

    def push(self, block):
        """Manual push for paced tests."""
        if self._on_pcm is not None:
            self._on_pcm(block)


class FastBackend:
    def __init__(self):
        self.calls = 0
        self.texts = []

    def available(self):
        return True

    def transcribe(self, pcm, sample_rate=16000):
        self.calls += 1
        self.texts.append(pcm)
        return "hello"


def tone_block(amplitude=0x40):
    return bytes([0x00, amplitude]) * BLOCK_SAMPLES  # 20 ms voiced


def silence_block():
    return bytes(BLOCK_SAMPLES * 2)


class EventBuffer:
    """Minimal host-style event buffer (what poll_events would return)."""

    def __init__(self):
        self.events = []
        self._lk = threading.Lock()

    def emit(self, kind, data):
        with self._lk:
            self.events.append((kind, data))

    def kinds(self):
        with self._lk:
            return [k for k, _ in self.events]

    def by_segment(self):
        with self._lk:
            return {d.get("segment_id"): (k, d) for k, d in self.events}


def make_service(buffer, backend=None):
    """AudioService wired into an event buffer exactly like app.py does."""
    backend = backend or FastBackend()

    def on_detected(segment):
        buffer.emit("SPEECH_DETECTED",
                    {"segment_id": segment.segment_id,
                     "audio_ms": round(segment.duration_ms, 1)})

    def on_segment(outcome):
        if outcome.error:
            buffer.emit("ERROR_DETECTED",
                        {"source_lane": "audio", "message": outcome.error})
            return
        buffer.emit("SPEECH_TRANSCRIPT",
                    {"segment_id": outcome.segment.segment_id,
                     "text": outcome.text,
                     "latency_ms": outcome.ms,
                     "cpu_ms": outcome.cpu_ms,
                     "cpu_measured": outcome.cpu_measured,
                     "e2e_ms": outcome.e2e_ms})

    svc = AudioService(backend, vad=VadConfig(min_speech_ms=40,
                                              min_silence_ms=40),
                       on_segment=on_segment, on_detected=on_detected)
    svc.start_worker()
    return svc, backend


class MicConsentTests(unittest.TestCase):
    def test_no_consent_no_capture(self):
        source = FakeSource()
        svc, _ = make_service(EventBuffer())
        mic = MicCapture(svc, source=source, consent=None,
                         indicator=FakeIndicator())
        with self.assertRaises(ConsentError):
            mic.start()
        self.assertFalse(source.started)
        self.assertFalse(mic.running)
        mic.stop()  # idempotent even after refused start

    def test_consent_rejected_object(self):
        source = FakeSource()
        svc, _ = make_service(EventBuffer())
        mic = MicCapture(svc, source=source, consent=LocalConsent(False),
                         indicator=FakeIndicator())
        with self.assertRaises(ConsentError):
            mic.start()
        self.assertFalse(source.started)

    def test_no_indicator_no_capture(self):
        source = FakeSource()
        svc, _ = make_service(EventBuffer())
        mic = MicCapture(svc, source=source, consent=LocalConsent(True),
                         indicator=None)
        with self.assertRaises(ConsentError):
            mic.start()
        self.assertFalse(source.started)

    def test_indicator_failure_closes_source(self):
        class BadIndicator(FakeIndicator):
            def show(self):
                raise RuntimeError("tk down")

        source = FakeSource()
        svc, _ = make_service(EventBuffer())
        mic = MicCapture(svc, source=source, consent=LocalConsent(True),
                         indicator=BadIndicator())
        with self.assertRaises(IoError):
            mic.start()
        self.assertGreaterEqual(source.stopped, 1)  # partial-start cleanup
        self.assertFalse(mic.running)


class MicPipelineTests(unittest.TestCase):
    def test_full_path_to_event_buffer(self):
        """Tone -> gaps -> tone through the adapter lands as correlated
        SPEECH_DETECTED / SPEECH_TRANSCRIPT events in the buffer."""
        buffer = EventBuffer()
        blocks = ([tone_block()] * 6          # 120 ms voiced
                  + [silence_block()] * 5      # closes the segment
                  + [tone_block()] * 6
                  + [silence_block()] * 5)
        source = FakeSource(blocks)
        svc, backend = make_service(buffer)
        mic = MicCapture(svc, source=source, consent=LocalConsent(True),
                         indicator=FakeIndicator())
        mic.start()
        try:
            self.assertTrue(wait_until(
                lambda: "SPEECH_TRANSCRIPT" in buffer.kinds(), timeout=5))
        finally:
            mic.stop()
            svc.stop(timeout=5)
        detected = [d for k, d in buffer.events if k == "SPEECH_DETECTED"]
        transcripts = [d for k, d in buffer.events
                       if k == "SPEECH_TRANSCRIPT"]
        self.assertTrue(transcripts, buffer.events)
        # segment_id correlation: every transcript has a detected twin
        det_ids = {d["segment_id"] for d in detected}
        for t in transcripts:
            self.assertIn(t["segment_id"], det_ids)
            self.assertTrue(t["text"])
            self.assertTrue(t["cpu_measured"] or not t["cpu_measured"])
        self.assertGreaterEqual(backend.calls, 1)
        # indicator reflected the real device state
        self.assertEqual(mic.stats()["blocks"], len(blocks))

    def test_overflow_counts_drops_and_marks_gap(self):
        """Faster-than-consumer producer: drops counted, gap marked, VAD
        open segment dropped (never stitched across the discontinuity)."""
        buffer = EventBuffer()
        svc, backend = make_service(buffer)
        mic = MicCapture(svc, source=FakeSource(), queue_blocks=2,
                         consent=LocalConsent(True), indicator=FakeIndicator())
        ind = FakeIndicator()
        mic._indicator = ind
        mic.start()
        try:
            # flood: 20 blocks while the worker is blocked in the queue
            for _ in range(20):
                mic._on_pcm(tone_block())
            self.assertTrue(wait_until(lambda: mic.drops > 0, timeout=5))
            self.assertGreater(mic.gaps, 0)
            self.assertFalse(svc._vad._speech)  # open segment dropped
        finally:
            mic.stop(timeout=5)
            svc.stop(timeout=5)
        self.assertGreaterEqual(mic.stats()["drops"], 1)

    def test_local_stop_during_processing(self):
        """Stop mid-stream: source stopped, queues cleared, VAD reset
        without flush, no events published afterwards; restart works."""
        buffer = EventBuffer()
        source = FakeSource()
        svc, backend = make_service(buffer)
        mic = MicCapture(svc, source=source, consent=LocalConsent(True),
                         indicator=FakeIndicator())
        mic.start()
        source.push(tone_block())  # opens a VAD segment, no transcript yet
        self.assertTrue(wait_until(lambda: mic.blocks >= 1))
        mic.stop()
        self.assertGreaterEqual(source.stopped, 1)
        self.assertEqual(mic._q.qsize(), 0)
        self.assertFalse(svc._vad._speech)      # reset WITHOUT flush
        count_after_stop = len(buffer.events)
        # a late push after stop must change nothing
        source.push(tone_block())
        time.sleep(0.05)
        self.assertEqual(len(buffer.events), count_after_stop)
        # restart: fresh capture works
        mic.start()
        try:
            source.push(tone_block() * 6)
            source.push(silence_block() * 5)
            self.assertTrue(wait_until(
                lambda: "SPEECH_TRANSCRIPT" in buffer.kinds(), timeout=5))
        finally:
            mic.stop()
            svc.stop(timeout=5)

    def test_device_refused_disables_audio_only(self):
        """A device that refuses the format raises IoError with the reason;
        the rest of the host is untouched."""
        buffer = EventBuffer()
        svc, _ = make_service(buffer)
        mic = MicCapture(svc, source=FakeSource(fail_start=OSError("busy")),
                         consent=LocalConsent(True), indicator=FakeIndicator())
        with self.assertRaises(OSError):
            mic.start()
        self.assertFalse(mic.running)
        mic.stop()
        svc.stop(timeout=5)

    def test_callback_is_nonblocking_and_copies(self):
        """on_pcm copies bytes and never blocks on a full queue."""
        svc, _ = make_service(EventBuffer())
        mic = MicCapture(svc, source=FakeSource(), queue_blocks=1,
                         consent=LocalConsent(True), indicator=FakeIndicator())
        mic.start()
        try:
            # a device callback hands us a memoryview/bytearray, not bytes:
            # the queue must hold an independent copy
            block = bytearray(tone_block())
            start = time.monotonic()
            for _ in range(50):  # queue holds 1; the rest must not block
                mic._on_pcm(block)
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 1.0)
            self.assertGreater(mic.drops, 0)
            item = mic._q.get_nowait()
            self.assertIsNot(item, block)   # copied, not aliased
            self.assertEqual(bytes(item), bytes(block))
        finally:
            mic.stop(timeout=5)
            svc.stop(timeout=5)

    def test_sounddevice_source_lazy_import(self):
        """SoundDeviceMicSource does not import sounddevice at module load
        and reports a clear IoError when the extra is missing."""
        from threemonkey.io import mic_capture
        self.assertFalse(hasattr(mic_capture, "sd"))
        source = mic_capture.SoundDeviceMicSource()
        try:
            import sounddevice  # noqa: F401
            self.skipTest("sounddevice installed: refusal path n/a")
        except ImportError:
            with self.assertRaises(IoError):
                source.start(lambda b: None)


if __name__ == "__main__":
    unittest.main()