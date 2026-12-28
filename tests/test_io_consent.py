"""ConsentGate + GuardedPointer: the security contract for local input.

Covers AGENTS.md non-negotiables: no lease -> no injection; no visible
indicator -> no control; local kill switch wins over authorize().
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from threemonkey.io.base import (
    ConsentError,
    ConsentGate,
    GuardedPointer,
    LeaseRevokedError,
)


class FakeIndicator:
    def __init__(self) -> None:
        self.visible = False
        self.shown = 0
        self.hidden = 0

    def show(self) -> None:
        self.visible = True
        self.shown += 1

    def hide(self) -> None:
        self.visible = False
        self.hidden += 1

    def close(self) -> None:
        pass


class FakePointer:
    def __init__(self) -> None:
        self.moves: list[tuple[str, int, int]] = []
        self.clicks: list[tuple[str, int, int, str]] = []

    def cursor_position(self, display_id: str) -> tuple[int, int]:
        return (10, 20)

    def move_to(self, display_id: str, x: int, y: int) -> None:
        self.moves.append((display_id, x, y))

    def click(self, display_id: str, x: int, y: int, button: str = "left") -> None:
        self.clicks.append((display_id, x, y, button))


class TestConsentGate(unittest.TestCase):
    def test_input_without_lease_is_refused(self) -> None:
        gate = ConsentGate(indicator=FakeIndicator())
        pointer = FakePointer()
        guarded = GuardedPointer(pointer, gate)
        with self.assertRaises(LeaseRevokedError):
            guarded.move_to("screen1", 5, 5)
        with self.assertRaises(LeaseRevokedError):
            guarded.click("screen1", 5, 5)
        self.assertEqual(pointer.moves, [])
        self.assertEqual(pointer.clicks, [])

    def test_cursor_position_is_lease_free(self) -> None:
        gate = ConsentGate(indicator=FakeIndicator())
        guarded = GuardedPointer(FakePointer(), gate)
        self.assertEqual(guarded.cursor_position("screen1"), (10, 20))

    def test_authorize_without_indicator_is_refused(self) -> None:
        gate = ConsentGate(indicator=None)
        with self.assertRaises(ConsentError):
            gate.authorize()
        self.assertFalse(gate.lease_active)

    def test_authorize_shows_indicator_and_grants_lease(self) -> None:
        ind = FakeIndicator()
        gate = ConsentGate(indicator=ind)
        gate.authorize()
        self.assertTrue(gate.lease_active)
        self.assertTrue(ind.visible)
        gate.release()
        self.assertFalse(gate.lease_active)
        self.assertFalse(ind.visible)

    def test_leased_input_passes_through(self) -> None:
        gate = ConsentGate(indicator=FakeIndicator())
        pointer = FakePointer()
        guarded = GuardedPointer(pointer, gate)
        gate.authorize()
        guarded.move_to("screen1", 100, 200)
        guarded.click("screen1", 100, 200, "right")
        self.assertEqual(pointer.moves, [("screen1", 100, 200)])
        self.assertEqual(pointer.clicks, [("screen1", 100, 200, "right")])

    def test_stop_is_irreversible(self) -> None:
        ind = FakeIndicator()
        gate = ConsentGate(indicator=ind)
        gate.authorize()
        gate.stop("test")
        self.assertTrue(gate.stopped)
        self.assertFalse(ind.visible)
        with self.assertRaises(LeaseRevokedError):
            gate.authorize()  # kill switch wins over authorize

    def test_stop_file_kills_and_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stop_file = Path(tmp) / "STOP"
            gate = ConsentGate(indicator=FakeIndicator(), stop_file=stop_file)
            gate.authorize()
            stop_file.touch()
            with self.assertRaises(LeaseRevokedError):
                gate.check()
            self.assertTrue(gate.stopped)  # stop file triggered the kill
            with self.assertRaises(LeaseRevokedError):
                gate.authorize()


class NullIndicatorTests(unittest.TestCase):
    """No Tk -> observe-only host keeps running, control stays refused."""

    def test_gate_refuses_control_with_null_indicator(self):
        from threemonkey.io.indicator import NullIndicator
        gate = ConsentGate(indicator=NullIndicator())
        self.addCleanup(gate.stop)
        with self.assertRaises(ConsentError):
            gate.authorize()
        # the failed authorize must not grant a lease
        with self.assertRaises(LeaseRevokedError):
            gate.check()

    def test_null_indicator_matches_protocol(self):
        from threemonkey.io.base import Indicator
        from threemonkey.io.indicator import NullIndicator
        self.assertIsInstance(NullIndicator(), Indicator)


if __name__ == "__main__":
    unittest.main()
