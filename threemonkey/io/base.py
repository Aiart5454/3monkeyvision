"""I/O contracts (T2/T3): capture, pointer, consent gate.

Security model (AGENTS.md non-negotiables, docs/SECURITY.md):
- Control (move/click/type) requires an authorized lease AND a visible
  local indicator. No indicator -> no control (ConsentGate refuses).
- The kill switch is local and wins over everything: ConsentGate.stop()
  is irreversible for the session, and a stop-file poll makes it work
  even with the network down.
- Observation (capture, cursor position) needs no lease.
- No shell, no privilege escalation, no stealth — anything here.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..protocol.state import Display


class IoError(RuntimeError):
    """Adapter-level failure (missing library, OS call failed, ...)."""


class LeaseRevokedError(IoError):
    """Input refused: no lease, killed, or local stop file present."""


class ConsentError(IoError):
    """Consent preconditions not met (e.g. no visible indicator)."""


@dataclass(frozen=True)
class CapturedFrame:
    """One RGB frame of one display. Physical pixels, top-left origin."""

    display_id: str
    width: int
    height: int
    data: bytes  # RGB, row-major
    timestamp: float

    @property
    def expected_size(self) -> int:
        return self.width * self.height * 3


@dataclass(frozen=True)
class DisplayGeometry:
    """Display list with origins; converts display-relative <-> screen coords."""

    displays: tuple[Display, ...]

    def origin(self, display_id: str) -> tuple[int, int]:
        for d in self.displays:
            if d.id == display_id:
                return d.origin_x, d.origin_y
        raise IoError(f"unknown display {display_id!r}")

    def to_screen(self, display_id: str, x: int, y: int) -> tuple[int, int]:
        ox, oy = self.origin(display_id)
        return ox + int(x), oy + int(y)


@runtime_checkable
class ScreenCapture(Protocol):
    def displays(self) -> tuple[Display, ...]: ...

    def grab(self, display_id: str) -> CapturedFrame: ...


@runtime_checkable
class PointerInput(Protocol):
    """Coordinates are physical pixels relative to the display origin."""

    def cursor_position(self, display_id: str) -> tuple[int, int]: ...

    def move_to(self, display_id: str, x: int, y: int) -> None: ...

    def click(self, display_id: str, x: int, y: int, button: str = "left") -> None: ...


@runtime_checkable
class Indicator(Protocol):
    """Visible local control indicator (SECURITY.md)."""

    def show(self) -> None: ...

    def hide(self) -> None: ...

    def close(self) -> None: ...


class ConsentGate:
    """Lease + local kill switch; mirrors the MockDesktop policy gate.

    authorize() requires a live indicator: control without a visible
    indicator is refused (AGENTS.md). stop() is irreversible and wins
    over authorize() forever. check() runs before every input injection
    and also polls the stop file (local kill, network-independent).
    """

    def __init__(
        self,
        *,
        indicator: Indicator | None = None,
        stop_file: Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._indicator = indicator
        self._stop_file = stop_file
        self._lease = False
        self._stopped = False

    @property
    def lease_active(self) -> bool:
        with self._lock:
            return self._lease and not self._stopped

    @property
    def stopped(self) -> bool:
        with self._lock:
            return self._stopped

    def authorize(self) -> None:
        with self._lock:
            if self._stopped:
                raise LeaseRevokedError("kill switch active")
            if self._indicator is None:
                raise ConsentError("no visible indicator: control refused")
            self._indicator.show()
            self._lease = True

    def release(self) -> None:
        with self._lock:
            self._lease = False
            if self._indicator is not None:
                self._indicator.hide()

    def stop(self, reason: str = "local_stop") -> None:
        with self._lock:
            self._stopped = True
            self._lease = False
            if self._indicator is not None:
                self._indicator.hide()

    def check(self) -> None:
        """Raise LeaseRevokedError unless a lease is active and not killed."""
        with self._lock:
            stopped, lease = self._stopped, self._lease
            stop_file = self._stop_file
        if stop_file is not None and stop_file.exists():
            self.stop("stop_file")
            raise LeaseRevokedError("local stop file present")
        if stopped or not lease:
            raise LeaseRevokedError("control lease not active")


class GuardedPointer:
    """PointerInput wrapper enforcing the consent gate on input ops.

    cursor_position() is observation and stays lease-free; move_to() and
    click() call gate.check() first, so even an engine bug cannot inject
    input without consent.
    """

    def __init__(self, pointer: PointerInput, gate: ConsentGate) -> None:
        self._pointer = pointer
        self._gate = gate

    def cursor_position(self, display_id: str) -> tuple[int, int]:
        return self._pointer.cursor_position(display_id)

    def move_to(self, display_id: str, x: int, y: int) -> None:
        self._gate.check()
        self._pointer.move_to(display_id, x, y)

    def click(self, display_id: str, x: int, y: int, button: str = "left") -> None:
        self._gate.check()
        self._pointer.click(display_id, x, y, button)

    def close(self) -> None:
        """Delegate to the wrapped pointer if it has resources to release."""
        close = getattr(self._pointer, "close", None)
        if close is not None:
            close()