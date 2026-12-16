"""Offline tests for threemonkey/pointer/runner.py (pure synthesis, no model)."""
import unittest

from threemonkey.pointer.runner import ChunkConfig, bbox_center, synthesize_click_chunk


class TestBboxCenter(unittest.TestCase):
    def test_center(self):
        self.assertAlmostEqual(bbox_center((0.2, 0.4, 0.6, 0.8))[0], 0.4)
        self.assertAlmostEqual(bbox_center((0.2, 0.4, 0.6, 0.8))[1], 0.6)

    def test_full_frame(self):
        cx, cy = bbox_center((0.0, 0.0, 1.0, 1.0))
        self.assertAlmostEqual(cx, 0.5)
        self.assertAlmostEqual(cy, 0.5)


class TestSynthesizeClickChunk(unittest.TestCase):
    CFG = ChunkConfig(chunk_size=30, control_hz=30, click_hold_ms=60)

    def test_exact_length(self):
        rows = synthesize_click_chunk((0.1, 0.1), (0.9, 0.9), self.CFG)
        self.assertEqual(len(rows), 30)
        for row in rows:
            self.assertEqual(len(row), 5)

    def test_press_release_layout(self):
        rows = synthesize_click_chunk((0.1, 0.1), (0.9, 0.9), self.CFG)
        pressed = [r for r in rows if r[2] == 1.0]
        # 60 ms at 30 Hz -> 2 press rows, then release
        self.assertEqual(len(pressed), 2)
        self.assertEqual(rows[-1][2], 0.0)  # chunk ends released
        # press rows sit exactly on the target
        for r in pressed:
            self.assertAlmostEqual(r[0], 0.9)
            self.assertAlmostEqual(r[1], 0.9)
        # no right-button or scroll noise
        for r in rows:
            self.assertEqual(r[3], 0.0)
            self.assertEqual(r[4], 0.0)

    def test_move_rows_approach_target(self):
        rows = synthesize_click_chunk((0.0, 0.0), (1.0, 1.0), self.CFG)
        move = [r for r in rows if r[2] == 0.0][:-1]  # move rows (drop final release)
        self.assertGreater(len(move), 0)
        # monotone approach, ends on target, starts near cursor
        self.assertLess(move[0][0], move[-1][0])
        self.assertAlmostEqual(move[-1][0], 1.0)
        self.assertAlmostEqual(move[-1][1], 1.0)
        for a, b in zip(move, move[1:]):
            self.assertGreaterEqual(b[0], a[0] - 1e-9)
            self.assertGreaterEqual(b[1], a[1] - 1e-9)

    def test_already_at_target_still_clicks(self):
        rows = synthesize_click_chunk((0.5, 0.5), (0.5, 0.5), self.CFG)
        self.assertEqual(len(rows), 30)
        self.assertTrue(any(r[2] == 1.0 for r in rows))
        for r in rows:
            self.assertAlmostEqual(r[0], 0.5)
            self.assertAlmostEqual(r[1], 0.5)

    def test_small_chunk_edge(self):
        rows = synthesize_click_chunk((0.0, 0.0), (1.0, 1.0), ChunkConfig(chunk_size=3))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][2], 0.0)  # one move row
        self.assertEqual(rows[1][2], 1.0)  # press
        self.assertEqual(rows[2][2], 0.0)  # release

    def test_out_of_range_targets_clamped(self):
        rows = synthesize_click_chunk((0.5, 0.5), (1.7, -0.3), self.CFG)
        pressed = [r for r in rows if r[2] == 1.0]
        for r in pressed:
            self.assertAlmostEqual(r[0], 1.0)
            self.assertAlmostEqual(r[1], 0.0)


if __name__ == "__main__":
    unittest.main()