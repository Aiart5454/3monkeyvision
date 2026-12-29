"""P2-5 wakeup policy tests (integrations/wakeup.py + bridge wiring).

Covers the TRIGGERS.md contract: actionable-only matching, rate limiting
(global interval + per-type burst), self-trigger suppression via
correlation IDs, and honest error handling (a broken notifier must not
break the event lane).
"""
import unittest

from threemonkey.integrations.wakeup import WakeupPolicy, default_matcher


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


def ev(event="dialog_opened", cid=None, **extra):
    d = {"event": event, "event_id": "e1", "revision": 1, "timestamp": 1.0}
    if cid:
        d["command_id"] = cid
    d.update(extra)
    return d


class DefaultMatcherTests(unittest.TestCase):
    def test_actionable_set(self):
        for et in ("dialog_opened", "error_detected", "permission_revoked",
                   "human_takeover", "connection_lost", "resync_required",
                   "speech_transcript", "cell_described"):
            self.assertTrue(default_matcher(ev(event=et)), et)

    def test_bulk_noise_ignored(self):
        for et in ("cell_changed", "element_changed", "text_changed",
                   "focus_changed", "window_opened"):
            self.assertFalse(default_matcher(ev(event=et)), et)


class WakeupPolicyTests(unittest.TestCase):
    def _make(self, **kw):
        self.woken = []
        clock = FakeClock()
        pol = WakeupPolicy(lambda p: self.woken.append(p), clock=clock, **kw)
        return pol, clock

    def test_matching_event_wakes(self):
        pol, _ = self._make()
        self.assertTrue(pol.on_event(ev()))
        self.assertEqual(len(self.woken), 1)
        self.assertEqual(self.woken[0]["event"], "dialog_opened")

    def test_non_matching_ignored(self):
        pol, _ = self._make()
        self.assertFalse(pol.on_event(ev(event="cell_changed")))
        self.assertEqual(self.woken, [])
        self.assertEqual(pol.stats["seen"], 1)
        self.assertEqual(pol.stats["matched"], 0)

    def test_min_interval_throttles(self):
        pol, clock = self._make(min_interval_s=10.0)
        self.assertTrue(pol.on_event(ev()))
        clock.advance(1.0)
        self.assertFalse(pol.on_event(ev()))
        self.assertEqual(pol.stats["throttled_interval"], 1)
        clock.advance(20.0)
        self.assertTrue(pol.on_event(ev()))
        self.assertEqual(pol.stats["woke"], 2)

    def test_burst_cap_per_type(self):
        # min_interval=0 so only the burst bucket throttles
        pol, clock = self._make(min_interval_s=0.0, burst=3,
                                burst_window_s=60.0)
        for _ in range(5):
            pol.on_event(ev())
            clock.advance(0.5)
        self.assertEqual(pol.stats["woke"], 3)
        self.assertEqual(pol.stats["throttled_burst"], 2)
        # after the window expires, grants refresh
        clock.advance(61.0)
        self.assertTrue(pol.on_event(ev()))

    def test_burst_is_per_type(self):
        pol, clock = self._make(min_interval_s=0.0, burst=1,
                                burst_window_s=60.0)
        self.assertTrue(pol.on_event(ev(event="dialog_opened")))
        self.assertTrue(pol.on_event(ev(event="error_detected")))
        self.assertFalse(pol.on_event(ev(event="dialog_opened")))
        self.assertEqual(pol.stats["woke"], 2)

    def test_self_trigger_suppressed(self):
        pol, _ = self._make()
        pol.note_command("cmd_42")
        self.assertFalse(pol.on_event(ev(cid="cmd_42")))
        self.assertEqual(pol.stats["self_suppressed"], 1)
        self.assertEqual(self.woken, [])
        # a different command's echo still wakes
        self.assertTrue(pol.on_event(ev(cid="cmd_99")))

    def test_self_window_expires(self):
        pol, clock = self._make(self_trigger_window_s=30.0)
        pol.note_command("cmd_1")
        clock.advance(31.0)
        self.assertTrue(pol.on_event(ev(cid="cmd_1")))

    def test_command_map_bounded(self):
        pol, _ = self._make()
        for i in range(400):
            pol.note_command(f"c{i}")
        self.assertLessEqual(len(pol._own_commands), 256)

    def test_notifier_error_counted_not_raised(self):
        def bad(p):
            raise RuntimeError("notifier down")
        pol = WakeupPolicy(bad, clock=FakeClock())
        self.assertFalse(pol.on_event(ev()))
        self.assertEqual(pol.stats["errors"], 1)

    def test_payload_is_small_and_frameless(self):
        pol, _ = self._make()
        pol.on_event(ev(big="x" * 10_000))
        self.assertEqual(len(self.woken), 1)
        self.assertNotIn("big", self.woken[0])  # no untrusted payload passthrough
        self.assertEqual(set(self.woken[0]), {"event", "event_id",
                                              "revision", "timestamp"})

    def test_custom_matcher(self):
        pol, _ = self._make(matcher=lambda e: e.get("event") == "text_changed")
        self.assertFalse(pol.on_event(ev(event="dialog_opened")))
        self.assertTrue(pol.on_event(ev(event="text_changed")))


class BridgeWiringTests(unittest.TestCase):
    def test_bridge_feeds_wakeup_and_buffer(self):
        from threemonkey.integrations.mcp_bridge import Bridge

        class FakeClient:
            def __init__(self):
                self.on_event = None
                self.on_snapshot = None

        client = FakeClient()
        woken = []
        pol = WakeupPolicy(lambda p: woken.append(p), clock=FakeClock())
        bridge = Bridge(client, wakeup=pol)
        client.on_event(ev())
        self.assertEqual(len(bridge._events), 1)  # buffer still fed
        self.assertEqual(len(woken), 1)           # and wakeup fired

    def test_bridge_without_wakeup(self):
        from threemonkey.integrations.mcp_bridge import Bridge

        class FakeClient:
            def __init__(self):
                self.on_event = None
                self.on_snapshot = None

        client = FakeClient()
        bridge = Bridge(client)
        client.on_event(ev())
        self.assertEqual(len(bridge._events), 1)
        self.assertIsNone(bridge.wakeup)


if __name__ == "__main__":
    unittest.main()