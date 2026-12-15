"""Mock desktop policy, dedup and lifecycle tests."""
import unittest

from threemonkey.engine import MockDesktop
from threemonkey.protocol import (
    Bounds,
    Command,
    CommandStatus,
    CommandTarget,
    Element,
    EventType,
    Operation,
)


def retry():
    return Element("retry", "button", "Retry", Bounds(0, 0, 100, 30),
                   display_id="d1", source="mock")


def click(cmd_id, revision, element_id="retry"):
    return Command(operation=Operation.CLICK,
                   target=CommandTarget(revision=revision, element_id=element_id),
                   idempotency_key=cmd_id)


class MockDesktopTests(unittest.TestCase):
    def setUp(self):
        self.d = MockDesktop()
        self.d.update_elements([retry()])

    def test_denied_without_lease(self):
        self.assertEqual(self.d.execute(click("a", 1)).reason, "not_authorized")

    def test_verified_click(self):
        self.d.authorize()
        r = self.d.execute(click("a", 1))
        self.assertEqual(r.status, CommandStatus.SUCCEEDED)
        self.assertEqual(r.verification, {"injected": True, "observed": True})
        self.assertEqual(self.d.snapshot().elements_by_id()["status"].label, "Connected")

    def test_duplicate_command(self):
        self.d.authorize()
        self.d.execute(click("a", 1))
        r = self.d.execute(click("a", 2))  # same idempotency key
        self.assertEqual(r.reason, "duplicate_command")

    def test_stale_revision(self):
        self.d.authorize()
        r = self.d.execute(click("a", 0))
        self.assertEqual(r.reason, "refresh_required")

    def test_unknown_target(self):
        self.d.authorize()
        r = self.d.execute(click("a", 1, element_id="ghost"))
        self.assertEqual(r.reason, "target_unavailable")

    def test_unknown_effect(self):
        self.d.authorize()
        self.d.update_elements([Element("other", "button", "Other", Bounds(0, 0, 5, 5))])
        r = self.d.execute(click("a", 2, element_id="other"))
        self.assertEqual(r.status, CommandStatus.UNKNOWN)
        assert r.verification is not None
        self.assertIsNone(r.verification["observed"])  # explicit unknown, not fabricated

    def test_stop_blocks(self):
        self.d.authorize()
        self.d.stop()
        self.d.authorize()  # kill switch wins
        self.assertEqual(self.d.execute(click("a", 1)).reason, "not_authorized")

    def test_stop_via_command(self):
        self.d.authorize()
        r = self.d.execute(Command(operation=Operation.STOP))
        self.assertEqual(r.status, CommandStatus.SUCCEEDED)
        self.assertTrue(self.d.stopped)
        self.assertFalse(self.d.lease)

    def test_disconnect_releases_keys(self):
        self.d.authorize()
        self.d._pressed.update({"ctrl", "x"})
        self.d.disconnect()
        self.assertEqual(self.d._pressed, set())
        self.assertFalse(self.d.lease)
        last = self.d.events_since(0)
        kinds = [e.event for e in last["events"]]
        self.assertIn(EventType.CONNECTION_LOST, kinds)

    def test_observe(self):
        self.d.authorize()
        r = self.d.execute(Command(operation=Operation.OBSERVE))
        self.assertEqual(r.status, CommandStatus.SUCCEEDED)

    def test_unsupported_is_honest(self):
        self.d.authorize()
        r = self.d.execute(Command(operation=Operation.WATCH))
        self.assertEqual(r.reason, "unsupported_in_mock")
        self.assertNotEqual(r.status, CommandStatus.SUCCEEDED)

    def test_events_and_resync(self):
        kinds = [e.event for e in self.d.events_since(0)["events"]]
        self.assertIn(EventType.ELEMENT_ADDED, kinds)  # retry element was added
        for i in range(200):
            self.d._emit(EventType.TEXT_CHANGED, i=i)
        self.assertTrue(self.d.events_since(0)["resync_required"])

    def test_type_and_hotkey_inject(self):
        self.d.authorize()
        r = self.d.execute(Command(operation=Operation.TYPE, arguments={"text": "hi"},
                                   idempotency_key="t1"))
        assert r.verification is not None
        self.assertEqual(r.verification["injected"], True)
        r = self.d.execute(Command(operation=Operation.HOTKEY, arguments={"keys": ["ctrl", "s"]},
                                   idempotency_key="h1"))
        assert r.verification is not None
        self.assertEqual(r.verification["injected"], True)

    def test_session_scoped_ids(self):
        d2 = MockDesktop()
        self.assertNotEqual(self.d.session_id, d2.session_id)


if __name__ == "__main__":
    unittest.main()