"""Local I/O adapters (T2 Windows, T3 Ubuntu X11): capture, pointer, consent.

Security model in base.py: control requires a lease + visible indicator;
the kill switch is local and irreversible.
"""
from .base import (
    CapturedFrame,
    ConsentError,
    ConsentGate,
    DisplayGeometry,
    GuardedPointer,
    Indicator,
    IoError,
    LeaseRevokedError,
    PointerInput,
    ScreenCapture,
)
from .factory import make_stack
from .indicator import Indicator as TkIndicator
from .mss_capture import MSSCapture

__all__ = [
    "CapturedFrame",
    "ConsentError",
    "ConsentGate",
    "DisplayGeometry",
    "GuardedPointer",
    "Indicator",
    "IoError",
    "LeaseRevokedError",
    "MSSCapture",
    "PointerInput",
    "ScreenCapture",
    "TkIndicator",
    "make_stack",
]