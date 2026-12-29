"""Task B (P2-3): AudioService recognition serialization.

One service instance = one active engine call across ALL paths. Live mode
keeps a single pending segment (latest wins, "replaced" counted); sync paths
keep every segment in order. Stop is idempotent, cancels the owned engine
process and drops late results via the generation counter.

Synchronization uses threading.Event with bounded waits — no fixed sleeps.
Run from repository root: python -m unittest discover -s tests
"""
import threading
import unittest

from threemonkey.host.audio import AudioService, AudioSegment


def wait_until(predicate, timeout=5.0, interval=0.005):
    """Bounded poll on an Event/predicate — never a bare sleep."""
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class GatedBackend:
    """Fake engine: first call blocks on `gate`; tracks max concurrency."""

    def __init__(self):
        self.calls = 0
        self.max_active = 0
        self._active = 0
        self._lk = threading.Lock()
        self.started = threading.Event()
        self.gate = threading.Event()
        self.cancelled = threading.Event()

    def available(self):
        return True

    def cancel(self):
        self.cancelled.set()
        self.gate.set()  # unblock a hung call like terminate() would

    def transcribe(self, pcm, sample_rate=16000):
        with self._lk:
            self.calls += 1
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            self.started.set()
            self.gate.wait(timeout=10)
            return f"text-{len(pcm)}"
        finally:
            with self._lk:
                self._active -= 1


class FastBackend:
    def __init__(self):
        self.calls = 0
        self.max_active = 0
        self._active = 0
        self._lk = threading.Lock()

    def available(self):
        return True

    def transcribe(self, pcm, sample_rate=16000):
        with self._lk:
            self.calls += 1
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            return "ok"
        finally:
            with self._lk:
                self._active -= 1


def seg(i):
    return AudioSegment(segment_id=f"s{i}", pcm=b"\x00\x10" * 1600)


class SerializationTests(unittest.TestCase):
    def test_one_active_call_latest_wins(self):
        """Block A inside the engine, offer B then C: expect A and C
        published, replaced=1, max one active engine call at any time."""
        backend = GatedBackend()
        outcomes = []
        svc = AudioService(backend, on_segment=outcomes.append,
                           engine_timeout_s=10)
        svc.start_worker()
        try:
            result_a = {}

            def run_a():
                result_a["out"] = svc.submit(seg(1))

            thread = threading.Thread(target=run_a, daemon=True)
            thread.start()
            self.assertTrue(backend.started.wait(timeout=5))
            # B and C arrive while A is inside the engine
            self.assertTrue(svc.offer(seg(2)))
            self.assertTrue(svc.offer(seg(3)))  # replaces pending B
            backend.gate.set()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            # worker picks up C after A releases the engine slot
            self.assertTrue(wait_until(
                lambda: any(o.segment.segment_id == "s3" for o in outcomes)))
            ids = [o.segment.segment_id for o in outcomes]
            self.assertIn("s1", ids)
            self.assertIn("s3", ids)
            self.assertNotIn("s2", ids)          # replaced, never transcribed
            self.assertEqual(backend.calls, 2)   # A and C only
            self.assertEqual(backend.max_active, 1)
            self.assertEqual(svc.stats_snapshot()["replaced"], 1)
        finally:
            svc.stop(timeout=5)

    def test_concurrent_submits_no_loss(self):
        """Two threads submit at once: every outcome lands, engine stays
        single-active."""
        backend = FastBackend()
        svc = AudioService(backend, engine_timeout_s=10)
        results = []
        barrier = threading.Barrier(2)

        def run(i):
            barrier.wait(timeout=5)
            results.append(svc.submit(seg(i)))

        threads = [threading.Thread(target=run, args=(i,), daemon=True)
                   for i in (10, 11)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            self.assertFalse(t.is_alive())
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.error == "" for r in results))
        self.assertEqual(backend.calls, 2)
        self.assertEqual(backend.max_active, 1)

    def test_listener_reentry_no_deadlock(self):
        """on_segment may call back into the service (stats, snapshot)."""
        backend = FastBackend()
        svc = AudioService(backend)
        seen = []

        def listener(outcome):
            seen.append(outcome.segment.segment_id)
            svc.stats_snapshot()  # re-entrant read while lane is live

        svc._on_segment = listener
        done = threading.Event()

        def run():
            svc.submit(seg(1))
            done.set()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.assertTrue(done.wait(timeout=5))
        self.assertEqual(seen, ["s1"])

    def test_stop_with_hung_engine(self):
        """Stop while the engine is hung: cancel fires, worker exits within
        the bound, nothing is published afterwards."""
        backend = GatedBackend()
        outcomes = []
        svc = AudioService(backend, on_segment=outcomes.append,
                           engine_timeout_s=10)
        svc.start_worker()
        svc.offer(seg(1))
        self.assertTrue(backend.started.wait(timeout=5))
        svc.stop(timeout=5)  # idempotent: call twice
        svc.stop(timeout=5)
        worker = svc._worker
        self.assertTrue(backend.cancelled.wait(timeout=5))
        # late result (gate opened by cancel) must NOT be published
        backend.gate.set()
        self.assertTrue(wait_until(
            lambda: not (worker and worker.is_alive()), timeout=5))
        self.assertEqual(outcomes, [])
        self.assertTrue(wait_until(lambda: backend.cancelled.is_set()))

    def test_no_events_after_stop(self):
        """Offers after stop are refused; a fresh session publishes again."""
        backend = FastBackend()
        outcomes = []
        svc = AudioService(backend, on_segment=outcomes.append)
        svc.start_worker()
        svc.offer(seg(1))
        self.assertTrue(wait_until(lambda: len(outcomes) == 1))
        svc.stop(timeout=5)
        self.assertFalse(svc.offer(seg(2)))  # refused while stopping
        self.assertEqual(len(outcomes), 1)
        # restart works (generation bumped, old results dropped)
        svc.start_worker()
        svc.offer(seg(3))
        self.assertTrue(wait_until(lambda: len(outcomes) == 2))
        self.assertEqual(outcomes[-1].segment.segment_id, "s3")
        svc.stop(timeout=5)

    def test_sync_feed_keeps_all_segments_in_order(self):
        """Synchronous contract: every VAD segment transcribed, in order."""
        backend = FastBackend()
        svc = AudioService(backend, engine_timeout_s=10)
        # 4 x 300 ms tone blocks with 400 ms silence gaps -> 4 segments
        tone = b"\x00\x40" * 4800   # 300 ms @16k
        silence = bytes(4800 * 8)   # 400 ms @16k
        got = []
        for _ in range(4):
            got += svc.feed(tone)
            got += svc.feed(silence)
        got += svc.flush()
        self.assertEqual(len(got), 4)
        self.assertEqual([o.segment.segment_id for o in got],
                         ["seg-1", "seg-2", "seg-3", "seg-4"])
        self.assertTrue(all(o.error == "" for o in got))
        self.assertEqual(backend.calls, 4)
        self.assertEqual(backend.max_active, 1)

    def test_e2e_and_cpu_flags(self):
        """e2e_ms measured from last voiced block; cpu_measured False when
        the usage reader is unavailable (Windows: no resource module)."""
        clock = [1000.0]

        def fake_clock():
            return clock[0]

        backend = FastBackend()
        svc = AudioService(backend, clock=fake_clock, usage_reader=lambda: None)
        tone = b"\x00\x40" * 4800
        silence = bytes(4800 * 8)
        outcomes = []
        svc._on_segment = outcomes.append
        svc.feed(tone)          # voiced block at clock=1000.0
        clock[0] += 0.3
        svc.feed(silence)       # closes the segment (silence >= min_silence)
        clock[0] += 0.4
        outcomes += svc.flush()
        self.assertEqual(len(outcomes), 1)
        o = outcomes[0]
        self.assertFalse(o.cpu_measured)   # usage_reader -> None = no data
        self.assertGreater(o.e2e_ms, 0.0)  # voiced block -> publish


if __name__ == "__main__":
    unittest.main()