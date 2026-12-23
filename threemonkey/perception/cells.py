"""Cell grid (L1, SPEC_P2 §3): screen split into cells with per-cell state.

Rule of attention: OCR/detection runs ONLY on changed cells. A static cell
costs 0 tokens and 0 CPU. Cell states: static | dynamic | event.

The grid is a thin layer over ChangeDetector output: diff ROIs are mapped to
the cells they touch; changed cells become the OCR targets and emit
rate-limited ``cell_changed`` events. No new pixel processing of its own.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from threemonkey.perception.changes import ChangeResult
from threemonkey.protocol.state import Bounds


class CellState(str, Enum):
    STATIC = "static"
    DYNAMIC = "dynamic"
    EVENT = "event"


@dataclass(frozen=True)
class CellConfig:
    cols: int = 12                 # SPEC_P2: default 12x10, configurable
    rows: int = 10
    event_cooldown_ms: float = 1000.0  # min interval between cell_changed for one cell
    quiet_ms: float = 2000.0           # dynamic -> static after this quiet period
    max_event_cells: int = 24          # bound events per frame

    def validate(self) -> None:
        if self.cols < 1 or self.rows < 1:
            raise ValueError("grid must be at least 1x1")
        if self.event_cooldown_ms < 0:
            raise ValueError("event_cooldown_ms must be >= 0")
        if self.quiet_ms < 0:
            raise ValueError("quiet_ms must be >= 0")
        if self.max_event_cells < 1:
            raise ValueError("max_event_cells too small")


@dataclass
class Cell:
    row: int
    col: int
    state: CellState = CellState.STATIC
    last_changed: float = 0.0
    last_event: float = 0.0
    changes: int = 0

    @property
    def cell_id(self) -> str:
        return f"r{self.row}c{self.col}"


@dataclass
class CellUpdate:
    changed: list[Cell] = field(default_factory=list)   # cells touched this frame
    events: list[dict[str, Any]] = field(default_factory=list)  # protocol-shaped
    targets: list[Bounds] = field(default_factory=list)  # changed-cell boxes for OCR


class CellGrid:
    """Tracks per-cell state and maps diff ROIs onto the grid."""

    def __init__(self, config: CellConfig | None = None):
        self.cfg = config or CellConfig()
        self.cfg.validate()
        self.cells: dict[str, Cell] = {}
        self._size: tuple[int, int] | None = None  # (h, w) in real pixels

    def reset(self) -> None:
        self.cells.clear()
        self._size = None

    def _ensure(self, height: int, width: int) -> None:
        if self._size != (height, width):
            self.cells.clear()
            self._size = (height, width)
            for r in range(self.cfg.rows):
                for c in range(self.cfg.cols):
                    self.cells[f"r{r}c{c}"] = Cell(r, c)

    def cell_bounds(self, cell: Cell) -> Bounds:
        height, width = self._size or (0, 0)
        x = width * cell.col // self.cfg.cols
        y = height * cell.row // self.cfg.rows
        # last col/row absorb the remainder so cells tile the screen exactly
        x2 = width * (cell.col + 1) // self.cfg.cols
        y2 = height * (cell.row + 1) // self.cfg.rows
        return Bounds(x=x, y=y, width=x2 - x, height=y2 - y)

    def update(self, change: ChangeResult, height: int, width: int,
               now: float | None = None) -> CellUpdate:
        now = time.monotonic() if now is None else now
        self._ensure(height, width)
        out = CellUpdate()

        # map each diff ROI to the cells it overlaps
        touched: set[str] = set()
        for roi in change.rois:
            c0 = min(self.cfg.cols - 1, roi.x * self.cfg.cols // max(1, width))
            c1 = min(self.cfg.cols - 1, (roi.x + roi.width - 1) * self.cfg.cols // max(1, width))
            r0 = min(self.cfg.rows - 1, roi.y * self.cfg.rows // max(1, height))
            r1 = min(self.cfg.rows - 1, (roi.y + roi.height - 1) * self.cfg.rows // max(1, height))
            for r in range(r0, r1 + 1):
                for c in range(c0, c1 + 1):
                    touched.add(f"r{r}c{c}")

        for cid in sorted(touched):
            cell = self.cells[cid]
            cell.state = CellState.DYNAMIC
            cell.last_changed = now
            cell.changes += 1
            out.changed.append(cell)
            if (now - cell.last_event) * 1000 >= self.cfg.event_cooldown_ms:
                cell.state = CellState.EVENT
                cell.last_event = now
                if len(out.events) < self.cfg.max_event_cells:
                    out.events.append({
                        "event": "cell_changed",
                        "cell_id": cid,
                        "row": cell.row,
                        "col": cell.col,
                        "bounds": self.cell_bounds(cell).to_dict(),
                        "change_ratio": change.change_ratio,
                        "frame_id": change.frame_hash[:16],
                    })

        # decay: quiet cells go back to static
        for cell in self.cells.values():
            if (cell.state is not CellState.STATIC
                    and cell.cell_id not in touched
                    and (now - cell.last_changed) * 1000 >= self.cfg.quiet_ms):
                cell.state = CellState.STATIC

        # OCR targets: bounding boxes of changed cells (largest first, capped)
        boxes = [self.cell_bounds(self.cells[cid]) for cid in touched]
        boxes.sort(key=lambda b: -(b.width * b.height))
        out.targets = boxes[: self.cfg.cols * self.cfg.rows]
        return out