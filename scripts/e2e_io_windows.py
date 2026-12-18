"""Real Windows e2e (T2): capture, cursor, move, click, indicator, kill switches.

Run on the Windows host:  python %USERPROFILE%\\3mv\\scripts\\e2e_io_windows.py
Exit 0 = every check passed. This is the T2 hardware gate.

Kill-switch check sends a real Ctrl+Alt+Esc via SendInput so the
RegisterHotKey pump must fire gate.stop() — end-to-end, no mocks.
"""
from __future__ import annotations

import ctypes
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from threemonkey.io import factory  # noqa: E402
from threemonkey.io.base import LeaseRevokedError  # noqa: E402

_IND_COLOR = (197, 160, 89)
_IND_W, _IND_H, _IND_MARGIN = 210, 38, 12

VK_CONTROL, VK_MENU, VK_ESCAPE = 0x11, 0x12, 0x1B
KEYEVENTF_KEYUP = 0x0002


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _KBU(ctypes.Union):
    # The union MUST include the largest INPUT member (MOUSEINPUT):
    # SendInput validates cbSize against native sizeof(INPUT), and a
    # keyboard-only union is 8 bytes short on x64 -> every call is
    # rejected with ERROR_INVALID_PARAMETER (87).
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class KBDINPUT_INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _KBU)]


def send_ctrl_alt_esc() -> None:
    """Inject a real Ctrl+Alt+Esc chord through SendInput.

    Diagnostics: a harmless tap first isolates 'keyboard injection blocked
    in this session' from 'the chord itself is rejected'; GetLastError on
    failure; one retry after a short pause.
    """
    user32 = getattr(ctypes, "windll").user32  # Windows-only script
    kernel32 = getattr(ctypes, "windll").kernel32
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(KBDINPUT_INPUT), ctypes.c_int]
    events = [
        (VK_CONTROL, 0), (VK_MENU, 0), (VK_ESCAPE, 0),
        (VK_ESCAPE, KEYEVENTF_KEYUP), (VK_MENU, KEYEVENTF_KEYUP),
        (VK_CONTROL, KEYEVENTF_KEYUP),
    ]

    def inject(vk, flags):
        inp = KBDINPUT_INPUT(type=1)  # INPUT_KEYBOARD
        inp.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)
        return user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(KBDINPUT_INPUT))

    # harmless probe key (F15 does nothing on a plain desktop)
    probe = inject(0x7E, 0)
    inject(0x7E, KEYEVENTF_KEYUP)
    if probe != 1:
        err = kernel32.GetLastError()
        print(f"DIAG probe-key SendInput failed ({probe}/1) lasterr={err}", flush=True)
    for vk, flags in events:
        sent = inject(vk, flags)
        if sent != 1:
            err = kernel32.GetLastError()
            print(f"DIAG chord SendInput vk={vk} flags={flags} sent={sent} lasterr={err}",
                  flush=True)
            time.sleep(0.3)
            sent = inject(vk, flags)
            if sent != 1:
                err = kernel32.GetLastError()
                raise RuntimeError(
                    f"SendInput keyboard failed ({sent}/1) lasterr={err} "
                    f"probe={probe} vk={hex(vk)} flags={flags}")


def indicator_pixels(frame) -> int:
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


def save_evidence(frame, path: Path) -> str:
    """Save the leased frame as PNG (cv2 if present) — indicator evidence."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return "cv2/numpy unavailable — pixel-count check only"
    arr = np.frombuffer(frame.data, dtype=np.uint8).reshape(frame.height, frame.width, 3)
    cv2.imwrite(str(path), cv2.cvtColor(arr, cv2.COLOR_RGB2BGR))
    return f"saved {path}"


def main() -> int:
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

        # 2. capture
        frame = capture.grab(did)
        varied = len(set(frame.data[::997])) > 1
        checks.append((
            "capture",
            frame.width > 0 and len(frame.data) == frame.expected_size and varied,
            f"{frame.width}x{frame.height}, {len(frame.data)} bytes, varied={varied}",
        ))

        # 3. cursor read (observation — no lease needed)
        before = pointer.cursor_position(did)
        checks.append(("cursor_read", True, f"cursor at {before}"))

        # 4. input without lease refused
        try:
            pointer.move_to(did, 10, 10)
            refused = False
        except LeaseRevokedError:
            refused = True
        checks.append(("lease_enforced", refused, "move without lease refused"))

        # 5. authorize -> indicator
        gate.authorize()
        checks.append(("lease_granted", gate.lease_active, "lease active"))
        time.sleep(0.6)  # overlay map + paint

        # 6. indicator visible in frame (+ evidence PNG next to the snapshot)
        frame2 = capture.grab(did)
        hits = indicator_pixels(frame2)
        evidence = save_evidence(
            frame2, Path(__file__).resolve().parents[1] / "e2e_t2_indicator.png"
        )
        checks.append(("indicator_visible", hits > 50, f"{hits} indicator px; {evidence}"))

        # 7. move -> cursor follows (target away from start)
        target = (frame.width // 4, frame.height // 4)
        pointer.move_to(did, *target)
        time.sleep(0.2)
        after = pointer.cursor_position(did)
        moved = abs(after[0] - target[0]) <= 2 and abs(after[1] - target[1]) <= 2
        checks.append(("move", moved, f"cursor {before} -> {after}, target {target}"))

        # 8. click (idle desktop center — harmless)
        pointer.click(did, frame.width // 2, frame.height // 2)
        checks.append(("click", True, "left click injected"))

        # 9. hotkey kill switch: real Ctrl+Alt+Esc -> gate.stop()
        send_ctrl_alt_esc()
        time.sleep(0.6)
        checks.append((
            "hotkey_kill", gate.stopped,
            "Ctrl+Alt+Esc fired gate.stop()" if gate.stopped else "hotkey did NOT kill",
        ))

        # 10. after kill, input refused
        try:
            pointer.click(did, 1, 1)
            blocked = False
        except LeaseRevokedError:
            blocked = True
        checks.append(("post_kill_refused", blocked, "input refused after kill"))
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
    print("E2E_WINDOWS", "OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())