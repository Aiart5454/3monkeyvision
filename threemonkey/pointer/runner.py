"""Pointer-lane action synthesis: a grounded box -> a Dexter mouse-action chunk.

Row layout (Dexter ActionDim, width 5), played by the client at control_hz:

    x, y    absolute normalized cursor position (0..1) within the capture rect
    left    1.0 while the left button is held down on this row
    right   1.0 while the right button is held down on this row
    scroll  vertical scroll amount for this row (threshold 0.5, gain 1.0)

The chunk shape mirrors what the upstream Dexter-1 server returns: move rows
(ease-out interpolation from the current cursor to the target), a press block
held for click_hold_ms, then a release row. Keyboard/text input is not part of
the VLA server's scope upstream either (the client executes Type/Key locally).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChunkConfig:
    chunk_size: int = 30
    control_hz: int = 30
    click_hold_ms: int = 60


def bbox_center(box: tuple[float, float, float, float]) -> tuple[float, float]:
    """Center of an (x1, y1, x2, y2) box normalized to 0..1."""
    x1, y1, x2, y2 = box
    return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def synthesize_click_chunk(
    cursor: tuple[float, float],
    target: tuple[float, float],
    cfg: ChunkConfig = ChunkConfig(),
) -> tuple[tuple[float, float, float, float, float], ...]:
    """Build exactly cfg.chunk_size rows: move -> press -> release.

    cursor/target are absolute normalized positions (0..1). Values are
    clamped into range. hold frames = click_hold_ms converted at control_hz,
    never less than 1 and never eating the whole chunk.
    """
    cx, cy = _clamp01(cursor[0]), _clamp01(cursor[1])
    tx, ty = _clamp01(target[0]), _clamp01(target[1])
    n = max(3, int(cfg.chunk_size))
    hold = max(1, int(round(cfg.click_hold_ms / 1000.0 * cfg.control_hz)))
    hold = min(hold, n - 2)
    n_move = n - hold - 1
    rows: list[tuple[float, float, float, float, float]] = []
    for i in range(1, n_move + 1):
        t = i / n_move
        ease = 1.0 - (1.0 - t) ** 2  # ease-out: fast start, soft arrival
        rows.append((cx + (tx - cx) * ease, cy + (ty - cy) * ease, 0.0, 0.0, 0.0))
    for _ in range(hold):
        rows.append((tx, ty, 1.0, 0.0, 0.0))
    rows.append((tx, ty, 0.0, 0.0, 0.0))
    return tuple(rows)