"""P0-1 async contour tests (MASTER_SPEC_v2 §6): latest-wins queue,
single OCR worker, stale rejection, honest failure, bounded shutdown.

No display, no models: a stub backend that records calls.
"""
from __future__ import annotations

import asyncio
import unittest

from threemonkey.perception.workers import (LatestQueue, OcrJob,
                                            make_is_current, ocr_worker,
                                            shutdown_worker)


def job(job_id="j1", epoch=1, revision=3, image=b"crop-bytes"):
    return OcrJob(job_id=job_id, frame_id="f-" + job_id, geometry_epoch=epoch,
                  scene_revision=revision, content_hash="h", region=(0, 0, 10, 10),
                  image=image)


class StubBackend:
    name = "stub"

    def __init__(self, result=None, explode=False, delay=0.0):
        self.result = result if result is not None else ["text"]
        self.explode = explode
        self.delay = delay
        self.calls = 0

    def recognize(self, image):
        self.calls += 1
        if self.delay:
            import time
            time.sleep(self.delay)
        if self.explode:
            raise RuntimeError("backend crashed")
        return self.result


class FlakyBackend(StubBackend):
    """Fails the first call, then succeeds — worker must survive."""

    def __init__(self):
        super().__init__(result=["ok"])
        self.n = 0

    def recognize(self, image):
        self.n += 1
        if self.n == 1:
            raise RuntimeError("first call fails")
        return self.result


class LatestQueueTests(unittest.TestCase):
    def test_capacity_is_one_by_contract(self):
        with self.assertRaises(ValueError):
            LatestQueue(capacity=4)

    def test_latest_wins_overwrites_pending(self):
        async def run():
            q = LatestQueue()
            q.put(job("j1"))
            q.put(job("j2"))
            q.put(job("j3"))
            self.assertEqual(q.qsize(), 1)
            got = await asyncio.wait_for(q.get(), 1)
            self.assertEqual(got.job_id, "j3")
        asyncio.run(run())


class OcrWorkerTests(unittest.TestCase):
    def _run_worker(self, backend, jobs, is_current=None, publish=None):
        """Start the worker, feed jobs, wait until the backend finished all
        calls (+ grace for publishing), then bounded shutdown."""
        published = publish if publish is not None else []

        async def run():
            q = LatestQueue()
            task = asyncio.create_task(
                ocr_worker(q, backend,
                           lambda j, res: _append(published, (j, res)),
                           is_current or (lambda j: True)))
            await asyncio.sleep(0)  # let the worker start
            for j in jobs:
                q.put(j)
            for _ in range(300):  # <=3s: backend did the work + publish grace
                await asyncio.sleep(0.01)
                if backend.calls >= len(jobs):
                    await asyncio.sleep(0.05)
                    break
            await asyncio.wait_for(shutdown_worker(task, q, 2.0), 5)
        asyncio.run(run())
        return published

    def test_worker_processes_and_publishes(self):
        backend = StubBackend(result=["блок"])
        published = self._run_worker(backend, [job("j1")])
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0][0].job_id, "j1")
        self.assertEqual(published[0][1], ["блок"])
        self.assertEqual(backend.calls, 1)

    def test_stale_result_is_dropped_not_published(self):
        backend = StubBackend()
        # Job belongs to an old epoch/revision — result must not reach the scene.
        published = self._run_worker(
            backend, [job("j1", epoch=0, revision=1)],
            is_current=make_is_current(frame_epoch=1, scene_revision=3))
        self.assertEqual(published, [])
        self.assertEqual(backend.calls, 1, "work was done, result rejected")

    def test_backend_failure_publishes_none_not_absence(self):
        backend = StubBackend(explode=True)
        published = self._run_worker(backend, [job("j1")])
        self.assertEqual(len(published), 1)
        self.assertIsNone(published[0][1])

    def test_worker_survives_failure_and_processes_next(self):
        backend = FlakyBackend()
        published: list = []

        async def run():
            q = LatestQueue()
            task = asyncio.create_task(
                ocr_worker(q, backend, lambda j, r: _append(published, (j, r)),
                           lambda j: True))
            await asyncio.sleep(0)
            # Feed sequentially: latest-wins would otherwise drop j1 (by design).
            q.put(job("j1"))
            await _wait_until(lambda: backend.n >= 1)
            q.put(job("j2"))
            await _wait_until(lambda: backend.n >= 2)
            await asyncio.sleep(0.05)
            await asyncio.wait_for(shutdown_worker(task, q, 2.0), 5)
        asyncio.run(run())
        self.assertEqual([(p[0].job_id, p[1]) for p in published],
                         [("j1", None), ("j2", ["ok"])])

    def test_bounded_shutdown_with_sentinel(self):
        async def run():
            q = LatestQueue()
            backend = StubBackend(delay=0.05)
            task = asyncio.create_task(
                ocr_worker(q, backend, lambda j, r: _noop(), lambda j: True))
            await asyncio.sleep(0)
            await asyncio.wait_for(shutdown_worker(task, q, timeout=2.0), 5)
            self.assertTrue(task.done())
        asyncio.run(run())

    def test_timing_accounting(self):
        async def run():
            q = LatestQueue()
            timing: dict = {}
            backend = StubBackend()
            task = asyncio.create_task(
                ocr_worker(q, backend, lambda j, r: _noop(),
                           lambda j: True, timing=timing))
            await asyncio.sleep(0)
            q.put(job("j1"))
            for _ in range(300):
                await asyncio.sleep(0.01)
                if backend.calls >= 1:
                    await asyncio.sleep(0.05)
                    break
            await asyncio.wait_for(shutdown_worker(task, q, 2.0), 5)
            self.assertEqual(timing["count"], 1)
            self.assertGreaterEqual(timing["last_ms"], 0.0)
        asyncio.run(run())


async def _append(lst, item):
    lst.append(item)


async def _noop():
    return None


async def _wait_until(pred, timeout: float = 3.0) -> None:
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timeout waiting for condition")


if __name__ == "__main__":
    unittest.main()