"""Diagnostics text helpers (task F) — importable WITHOUT tkinter.

Kept out of desktop/main_window.py so the formatting is testable on
headless machines and in CI matrices without a display.
"""
from __future__ import annotations

import math
import os


def load_text(unavailable: str) -> str:
    """Diagnostics CPU cell.

    Unix: 1-minute load average, formatted with two decimals.
    Windows: os.getloadavg does not exist -> the localized `unavailable`
    text is returned instead of a fake "nan" (the old code printed nan,
    which read as a broken measurement). NaN/inf load also maps to
    `unavailable`. Never present a Unix load value as a percentage.
    """
    try:
        value = os.getloadavg()[0]
    except (AttributeError, OSError):
        return unavailable
    return f"{value:.2f}" if math.isfinite(value) else unavailable


def ram_text(unavailable: str, status_fn=None) -> str:
    """RAM cell: "used / total" in MiB (Linux /proc) or GiB (Windows).

    status_fn: injectable GlobalMemoryStatusEx probe (returns an object
    with ullTotalPhys/ullAvailPhys or None on WinAPI failure) — kept
    out of the helper so tests never need ctypes.windll.
    On any failure the localized `unavailable` text is returned; the
    WinAPI BOOL return code is checked BEFORE reading the struct.
    """
    try:
        with open("/proc/meminfo") as fh:
            mem = {k.split(":")[0]: int(k.split(":")[1]) for k in
                   (line.strip() for line in fh) if ":" in line}
        return (f"{(mem['MemTotal'] - mem['MemAvailable']) // 1024} / "
                f"{mem['MemTotal'] // 1024} MiB")
    except Exception:  # noqa: BLE001 - Windows path below
        pass
    if status_fn is None:
        status_fn = _win_global_memory_status
    try:
        msx = status_fn()
    except Exception:  # noqa: BLE001 - WinAPI absent/failed
        return unavailable
    if msx is None:
        return unavailable  # GlobalMemoryStatusEx returned FALSE
    try:
        gib = 1024 ** 3
        return (f"{(msx.ullTotalPhys - msx.ullAvailPhys) // gib} / "
                f"{msx.ullTotalPhys // gib} GiB")
    except Exception:  # noqa: BLE001
        return unavailable


def _win_global_memory_status():
    """GlobalMemoryStatusEx with the BOOL return code checked (task F)."""
    import ctypes

    class _MSX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    msx = _MSX()
    msx.dwLength = ctypes.sizeof(_MSX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(msx)):
        return None
    return msx