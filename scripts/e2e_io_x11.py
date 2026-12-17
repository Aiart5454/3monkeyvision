"""Real X11 e2e (T3): capture, cursor, move, click, indicator, kill switch.

Run on a host with an X11 desktop:  DISPLAY=:99 python3 scripts/e2e_io_x11.py
Exit 0 = every check passed. This is the T3 hardware gate.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from threemonkey.io import factory  # noqa: E402
from threemonkey.io.base import LeaseRevokedError  # noqa: E402

# Indicator overlay: 210x38 at bottom-right, 12px margin, color #C5A059.
_IND_COLOR = (197, 160, 89)
_IND_W, _IND_H, _IND_MARGIN = 210, 38, 12


def indicator_pixels(frame) -> int:
    """Count indicator-colored pixels in the bottom-right search region."""
    x0 = max(0, frame.width - _IND_W - _IND_MARGIN - 24)
    y0 = max(0, frame.height - _IND_H - _IND_MARGIN - 24)
    data, w = frame.data, frame.width
    hits = 0
    for y in range(y0, frame.height):
        row = y * w * 3
        for x in range(x0, frame.width):
            i = row + x * 3
            if (
                abs(data[i] - _IND_COLOR[0]) < 30
                and abs(data[i + 1] - _IND_COLOR[1]) < 30
                and abs(data[i + 2] - _IND_COLOR[2]) < 30
            ):
                hits += 1
    return hits


def main() -> int:
    if not os.environ.get("DISPLAY"):
        print("FAIL: DISPLAY not set")
        return 1

    stop_file = Path(tempfile.gettempdir()) / "3mv-e2e-stop"
    stop_file.unlink(missing_ok=True)

    capture, pointer, gate, hotkey = factory.make_stack(stop_file=stop_file)
    checks: list[tuple[str, bool, str]] = []
    try:
        # 1. displays
        displays = capture.displays()
        checks.append((
            "displays", len(displays) >= 1,
            f"{len(displays)}: {[(d.id, d.width, d.height) for d in displays]}",
        ))
        did = displays[0].id

        # 2. capture: size, byte count, non-uniform content
        frame = capture.grab(did)
        varied = len(set(frame.data[::997])) > 1
        checks.append((
            "capture",
            frame.width > 0 and len(frame.data) == frame.expected_size and varied,
            f"{frame.width}x{frame.height}, {len(frame.data)} bytes, varied={varied}",
        ))

        # 3. cursor read (observation — must work without a lease)
        before = pointer.cursor_position(did)
        checks.append(("cursor_read", True, f"cursor at {before}"))

        # 4. input without lease must be refused
        try:
            pointer.move_to(did, 10, 10)
            refused = False
        except LeaseRevokedError:
            refused = True
        checks.append(("lease_enforced", refused, "move without lease refused"))

        # 5. authorize -> indicator shown, lease active
        gate.authorize()
        checks.append(("lease_granted", gate.lease_active, "lease active"))
        time.sleep(0.4)  # let the overlay map + paint

        # 6. indicator pixels visible in the captured frame
        frame2 = capture.grab(did)
        hits = indicator_pixels(frame2)
        checks.append(("indicator_visible", hits > 50, f"{hits} indicator-colored px"))

        # 7. move -> cursor follows (target away from wherever it started)
        target = (frame.width // 4, frame.height // 4)
        pointer.move_to(did, *target)
        time.sleep(0.15)
        after = pointer.cursor_position(did)
        moved = abs(after[0] - target[0]) <= 2 and abs(after[1] - target[1]) <= 2
        checks.append(("move", moved, f"cursor {before} -> {after}, target {target}"))

        # 8. click (center of an otherwise idle desktop — harmless)
        pointer.click(did, *target)
        checks.append(("click", True, "left click injected at center"))

        # 9. local kill switch: stop file revokes everything
        stop_file.touch()
        try:
            pointer.click(did, 1, 1)
            killed = False
        except LeaseRevokedError:
            killed = True
        checks.append(("kill_switch", killed and gate.stopped, "stop file killed lease"))
    finally:
        gate.stop("e2e_done")
        if hotkey is not None:
            hotkey.stop()
        try:
            pointer.close()
        except Exception:  # noqa: BLE001
            pass
        capture.close()
        stop_file.unlink(missing_ok=True)

    ok = True
    for name, passed, detail in checks:
        print(f"{'PASS' if passed else 'FAIL'} {name}: {detail}")
        ok = ok and passed
    print("E2E_X11", "OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())