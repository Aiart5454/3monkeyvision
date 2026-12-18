"""P0-2 policy tests: lease with expiry, consent, kill switch, target
freshness (owner §4/§6: no stale coordinates, no riding expired leases)."""
import unittest

from threemonkey.host.mocks import FakeIndicator
from threemonkey.host.policy import (
    ControlPolicy, LeaseExpiredError, SceneView, StaleTargetError, TargetResolver,
)
from threemonkey.io.base import ConsentError, LeaseRevokedError
from threemonkey.protocol.commands import CommandTarget
from threemonkey.protocol.state import Bounds, Display, Element


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def make_view(revision=3, epoch=1, elements=(), displays=None):
    return SceneView(
        revision=revision,
        geometry_epoch=epoch,
        elements=tuple(elements),
        displays=tuple(displays if displays is not None else
                       [Display("screen1", 640, 360, 1.0, 0, 0)]),
    )


def make_element(eid="e1", x=10, y=10, w=50, h=20, uncertain=False,
                 visible=True, enabled=True):
    return Element(id=eid, role="ui_element", label="btn",
                   bounds=Bounds(x, y, w, h), display_id="screen1",
                   uncertain=uncertain, visible=visible, enabled=enabled)


class ControlPolicyTests(unittest.TestCase):
    def test_acquire_requires_visible_indicator(self):
        policy = ControlPolicy(indicator=None)
        with self.assertRaises(ConsentError):
            policy.acquire("agent1")

    def test_lease_lifecycle_with_expiry(self):
        clock = FakeClock()
        policy = ControlPolicy(lease_seconds=10, indicator=FakeIndicator(), clock=clock)
        policy.acquire("agent1")
        self.assertTrue(policy.lease_active())
        policy.check()  # no raise while lease is alive
        clock.advance(11)
        with self.assertRaises(LeaseExpiredError):
            policy.check()
        self.assertFalse(policy.lease_active())  # auto-released on expiry
        self.assertIsNone(policy.session)
        # an expired lease cannot be resurrected by renew()
        with self.assertRaises(LeaseExpiredError):
            policy.renew()

    def test_renew_extends_lease(self):
        clock = FakeClock()
        policy = ControlPolicy(lease_seconds=10, indicator=FakeIndicator(), clock=clock)
        policy.acquire("agent1")
        clock.advance(8)
        policy.renew()
        clock.advance(8)
        policy.check()  # would have expired at t+10 without renewal

    def test_stop_is_irreversible(self):
        policy = ControlPolicy(indicator=FakeIndicator())
        policy.acquire("agent1")
        policy.stop("test")
        self.assertTrue(policy.stopped)
        with self.assertRaises(LeaseRevokedError):
            policy.acquire("agent2")
        with self.assertRaises(LeaseRevokedError):
            policy.check()

    def test_stop_file_kills_control(self):
        import tempfile, os
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            stop_file = Path(td) / "STOP"
            policy = ControlPolicy(indicator=FakeIndicator(), stop_file=stop_file)
            policy.acquire("agent1")
            stop_file.write_text("1")
            with self.assertRaises(LeaseRevokedError):
                policy.check()
            self.assertTrue(policy.stopped)
            os.unlink(stop_file)


    def test_shared_gate_sees_the_lease_authorized_by_the_policy(self):
        # build_runtime passes ONE ConsentGate to pointer, motor and policy:
        # a lease granted on a different gate instance is invisible to
        # gate.check() (the real host then answers lease_unavailable).
        from threemonkey.io.base import ConsentGate
        gate = ConsentGate(indicator=FakeIndicator())
        policy = ControlPolicy(lease_seconds=60, gate=gate)
        policy.acquire("agent1")
        self.assertTrue(gate.lease_active)
        gate.check()  # what pointer/motor call before every injection
        policy.release()
        self.assertFalse(gate.lease_active)

class TargetResolverTests(unittest.TestCase):
    def setUp(self):
        self.view = make_view(revision=3, elements=[make_element()])
        self.resolver = TargetResolver(lambda: self.view)

    def test_element_target_resolves_to_center(self):
        target = CommandTarget(revision=3, element_id="e1")
        resolved = self.resolver.resolve(target)
        self.assertEqual((resolved.display_id, resolved.x, resolved.y), ("screen1", 35, 20))
        el = resolved.element
        assert el is not None
        self.assertEqual(el.id, "e1")

    def test_stale_revision_is_rejected(self):
        # scene moved on since the command was issued
        with self.assertRaises(StaleTargetError):
            self.resolver.resolve(CommandTarget(revision=2, element_id="e1"))
        with self.assertRaises(StaleTargetError):
            self.resolver.resolve(CommandTarget(revision=4, element_id="e1"))

    def test_missing_element_is_rejected(self):
        with self.assertRaises(StaleTargetError):
            self.resolver.resolve(CommandTarget(revision=3, element_id="gone"))

    def test_uncertain_element_is_not_actionable(self):
        self.view = make_view(revision=3, elements=[make_element(uncertain=True)])
        resolver = TargetResolver(lambda: self.view)
        with self.assertRaises(StaleTargetError):
            resolver.resolve(CommandTarget(revision=3, element_id="e1"))

    def test_invisible_element_is_not_actionable(self):
        self.view = make_view(revision=3, elements=[make_element(visible=False)])
        resolver = TargetResolver(lambda: self.view)
        with self.assertRaises(StaleTargetError):
            resolver.resolve(CommandTarget(revision=3, element_id="e1"))

    def test_coordinate_target_bounds_and_display(self):
        ok = self.resolver.resolve(CommandTarget(revision=3, x=100, y=50, display_id="screen1"))
        self.assertEqual((ok.x, ok.y), (100, 50))
        with self.assertRaises(StaleTargetError):
            self.resolver.resolve(CommandTarget(revision=3, x=9999, y=50, display_id="screen1"))
        with self.assertRaises(StaleTargetError):
            self.resolver.resolve(CommandTarget(revision=3, x=10, y=10, display_id="screenX"))


if __name__ == "__main__":
    unittest.main()