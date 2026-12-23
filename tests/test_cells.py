"""Cell grid (P2-2): state machine, event rate-limit, OCR-target gating."""
import unittest


from threemonkey.perception.cells import CellConfig, CellGrid, CellState
from threemonkey.perception.changes import ChangeResult
from threemonkey.protocol.state import Bounds


def change(rois, ratio=0.05, fid="f" * 16) -> ChangeResult:
    return ChangeResult(rois=rois, change_ratio=ratio, frame_hash=fid, took_ms=1.0)


class CellGridTests(unittest.TestCase):
    def setUp(self):
        self.cfg = CellConfig(cols=4, rows=3, event_cooldown_ms=500, quiet_ms=100)
        self.grid = CellGrid(self.cfg)

    def test_tiles_exactly(self):
        self.grid.update(change([]), 480, 640, now=0.0)
        total = 0
        for cell in self.grid.cells.values():
            b = self.grid.cell_bounds(cell)
            self.assertGreater(b.width, 0)
            self.assertGreater(b.height, 0)
            total += b.width * b.height
        self.assertEqual(total, 480 * 640)  # full cover, no gaps/overlap

    def test_changed_cell_emits_event_and_targets(self):
        roi = Bounds(x=0, y=0, width=160, height=240)  # top-left quadrant
        out = self.grid.update(change([roi]), 480, 640, now=1.0)
        self.assertTrue(out.events)
        self.assertEqual(out.events[0]["event"], "cell_changed")
        self.assertTrue(out.targets)
        self.assertEqual(self.grid.cells["r0c0"].state, CellState.EVENT)

    def test_event_cooldown(self):
        roi = Bounds(x=0, y=0, width=100, height=100)
        self.grid.update(change([roi]), 480, 640, now=0.0)
        out2 = self.grid.update(change([roi]), 480, 640, now=0.2)  # 200ms < 500
        self.assertEqual(out2.events, [])
        self.assertEqual(self.grid.cells["r0c0"].state, CellState.DYNAMIC)
        out3 = self.grid.update(change([roi]), 480, 640, now=0.6)  # 600ms > 500
        self.assertEqual(len(out3.events), 1)

    def test_static_cells_go_back_to_static(self):
        roi = Bounds(x=0, y=0, width=100, height=100)
        self.grid.update(change([roi]), 480, 640, now=0.0)
        out = self.grid.update(change([]), 480, 640, now=0.5)  # quiet > 100ms
        self.assertEqual(out.changed, [])
        self.assertEqual(self.grid.cells["r0c0"].state, CellState.STATIC)

    def test_no_change_no_targets(self):
        out = self.grid.update(change([]), 480, 640, now=0.0)
        self.assertEqual(out.targets, [])
        self.assertEqual(out.events, [])

    def test_max_event_cap(self):
        rois = [Bounds(x=0, y=0, width=640, height=480)]
        out = self.grid.update(change(rois), 480, 640, now=0.0)
        self.assertLessEqual(len(out.events), self.cfg.max_event_cells)

    def test_resize_resets_grid(self):
        self.grid.update(change([Bounds(0, 0, 50, 50)]), 480, 640, now=0.0)
        self.grid.update(change([]), 720, 1280, now=1.0)
        self.assertEqual(len(self.grid.cells), self.cfg.cols * self.cfg.rows)

    def test_invalid_config_rejected(self):
        with self.assertRaises(ValueError):
            CellGrid(CellConfig(cols=0))


if __name__ == "__main__":
    unittest.main()