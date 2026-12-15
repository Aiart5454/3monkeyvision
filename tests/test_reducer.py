"""Reducer, ID matching and sequence-gap tests."""
import unittest

from threemonkey.engine import EventBuffer, ReducerError, RevisionGap, StateReducer, diff_snapshots
from threemonkey.protocol import Bounds, Display, Element, StateDelta, StateSnapshot


def snap(rev, elements=(), **kw):
    return StateSnapshot(revision=rev,
                         displays=(Display("d1", 1920, 1080, 1.0, 0, 0),),
                         active_window=kw.get("active_window", "app"),
                         elements=tuple(elements),
                         capture_timestamp=float(rev))


def el(id, label="x", **kw):
    return Element(id=id, role="button", label=label, bounds=Bounds(0, 0, 10, 10), **kw)


class DiffTests(unittest.TestCase):
    def test_add_remove_update(self):
        old = snap(1, [el("a", "1"), el("b", "2")])
        new = snap(2, [el("a", "1"), el("b", "changed"), el("c", "3")])
        delta = diff_snapshots(old, new)
        self.assertEqual([e.id for e in delta.added], ["c"])
        self.assertEqual([e.id for e in delta.updated], ["b"])
        self.assertEqual(list(delta.removed), [])

    def test_removed(self):
        old = snap(1, [el("a"), el("b")])
        new = snap(2, [el("a")])
        delta = diff_snapshots(old, new)
        self.assertEqual(list(delta.removed), ["b"])

    def test_non_monotonic(self):
        with self.assertRaises(ReducerError):
            diff_snapshots(snap(2), snap(2))


class ReducerTests(unittest.TestCase):
    def test_apply_delta(self):
        r = StateReducer()
        r.apply_snapshot(snap(1, [el("a")]))
        delta = StateDelta(base_revision=1, revision=2, added=(el("b"),), removed=("a",))
        out = r.apply_delta(delta)
        self.assertEqual([e.id for e in out.elements], ["b"])
        self.assertEqual(out.revision, 2)

    def test_delta_without_state(self):
        r = StateReducer()
        with self.assertRaises(RevisionGap):
            r.apply_delta(StateDelta(base_revision=0, revision=1))

    def test_base_mismatch(self):
        r = StateReducer()
        r.apply_snapshot(snap(5))
        with self.assertRaises(RevisionGap):
            r.apply_delta(StateDelta(base_revision=4, revision=6))

    def test_backwards_snapshot(self):
        r = StateReducer()
        r.apply_snapshot(snap(5))
        with self.assertRaises(RevisionGap):
            r.apply_snapshot(snap(3))

    def test_update_unknown_id(self):
        r = StateReducer()
        r.apply_snapshot(snap(1, [el("a")]))
        with self.assertRaises(ReducerError):
            r.apply_delta(StateDelta(base_revision=1, revision=2, updated=(el("zzz"),)))

    def test_roundtrip_diff_apply(self):
        r = StateReducer()
        s1 = snap(1, [el("a"), el("b")])
        r.apply_snapshot(s1)
        s2 = snap(2, [el("a", "moved"), el("c")])
        delta = diff_snapshots(s1, s2)
        out = r.apply_delta(delta)
        self.assertEqual(out.elements_by_id().keys(), s2.elements_by_id().keys())
        self.assertEqual(out.elements_by_id()["a"].label, "moved")


class BufferTests(unittest.TestCase):
    def ev(self, eid, **kw):
        from threemonkey.protocol import Event, EventType
        return Event.make(EventType.ELEMENT_CHANGED, revision=1, event_id=eid, **kw)

    def test_push_and_since(self):
        b = EventBuffer(capacity=10)
        self.assertTrue(b.push(self.ev("1")))
        self.assertTrue(b.push(self.ev("2")))
        out = b.since(0)
        self.assertFalse(out["resync_required"])
        self.assertEqual(len(out["events"]), 2)

    def test_dedup(self):
        b = EventBuffer(capacity=10)
        b.push(self.ev("same"))
        self.assertFalse(b.push(self.ev("same")))

    def test_gap_after_eviction(self):
        b = EventBuffer(capacity=4)
        for i in range(10):
            b.push(self.ev(str(i)))
        out = b.since(0)  # sequences 1..6 evicted
        self.assertTrue(out["resync_required"])

    def test_ahead_sequence(self):
        b = EventBuffer(capacity=10)
        b.push(self.ev("1"))
        self.assertTrue(b.since(99)["resync_required"])

    def test_exact_resume(self):
        b = EventBuffer(capacity=10)
        b.push(self.ev("1"))
        b.push(self.ev("2"))
        out = b.since(1)
        self.assertFalse(out["resync_required"])
        self.assertEqual([e.event_id for e in out["events"]], ["2"])


if __name__ == "__main__":
    unittest.main()