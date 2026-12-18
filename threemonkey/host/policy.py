"""Host policy: status, control lease with expiry, consent, target freshness.

Security model (io/base.py, docs/SECURITY.md): control requires an active
lease plus a visible indicator plus no kill switch; the lease expires and
must be renewed. Stop outranks everything and is irreversible. Commands
carry the scene revision they were issued against; a target is refused
when the scene moved on — stale coordinates are never executed (§6/§9).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional

from ..io.base import ConsentGate, IoError, LeaseRevokedError
from ..protocol.commands import CommandTarget
from ..protocol.state import Display, Element


class HostStatus(str, Enum):
    STOPPED = "stopped"
    OBSERVING = "observing"       # capture + perception, control refused
    CONTROLLED = "controlled"     # lease active, control allowed
    PAUSED = "paused"             # analysis frozen, control refused
    ERROR = "error"


class StaleTargetError(IoError):
    """Target no longer valid against the current scene."""


class LeaseExpiredError(LeaseRevokedError):
    """Control lease lifetime exceeded; renewal was required."""


@dataclass(frozen=True)
class SceneView:
    """Immutable scene snapshot for policy decisions."""
    revision: int
    geometry_epoch: int
    elements: tuple[Element, ...]
    displays: tuple[Display, ...]

    def element(self, element_id: str) -> Optional[Element]:
        for el in self.elements:
            if el.id == element_id:
                return el
        return None


@dataclass(frozen=True)
class ResolvedTarget:
    display_id: str
    x: int
    y: int
    element: Optional[Element] = None


class ControlPolicy:
    """Consent gate + expiring lease + kill switch for one host session.

    acquire() grants a lease with a deadline; renew() extends it; check()
    enforces gate + expiry before every injection. An expired lease is
    released automatically — an agent must re-authorize, not ride stale
    permission.
    """

    def __init__(
        self,
        *,
        lease_seconds: float = 60.0,
        indicator=None,
        stop_file=None,
        gate=None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be > 0")
        # gate=: share the ONE ConsentGate the pointer/motor already hold —
        # a lease granted on another instance is invisible to gate.check().
        self._gate = (gate if gate is not None
                      else ConsentGate(indicator=indicator, stop_file=stop_file))
        self._lease_seconds = float(lease_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._lease_until = 0.0
        self._session: str | None = None

    # -- lease -------------------------------------------------------------

    @property
    def session(self) -> str | None:
        with self._lock:
            return self._session

    def lease_active(self) -> bool:
        return self._gate.lease_active and not self._expired()

    def acquire(self, session_id: str, lease_seconds: float | None = None) -> None:
        """Grant a lease. Raises ConsentError without a visible indicator,
        LeaseRevokedError when the kill switch is active."""
        self._gate.authorize()
        with self._lock:
            self._lease_until = self._clock() + float(lease_seconds or self._lease_seconds)
            self._session = session_id

    def renew(self, lease_seconds: float | None = None) -> None:
        """Extend an active lease. Expired leases cannot be resurrected."""
        if not self.lease_active():
            self.release()
            raise LeaseExpiredError("control lease expired or not held")
        with self._lock:
            self._lease_until = self._clock() + float(lease_seconds or self._lease_seconds)

    def release(self) -> None:
        self._gate.release()
        with self._lock:
            self._lease_until = 0.0
            self._session = None

    def check(self) -> None:
        """Raise before every injection unless the lease is alive and not killed."""
        self._gate.check()  # kill switch + stop file + lease
        if self._expired():
            self.release()
            raise LeaseExpiredError("control lease expired; renewal required")

    def _expired(self) -> bool:
        with self._lock:
            held = self._session is not None
            return held and self._clock() > self._lease_until

    # -- kill switch ---------------------------------------------------------

    def stop(self, reason: str = "local_stop") -> None:
        """Irreversible for the session; wins over everything."""
        self._gate.stop(reason)
        with self._lock:
            self._lease_until = 0.0
            self._session = None

    @property
    def stopped(self) -> bool:
        return self._gate.stopped


class TargetResolver:
    """Resolve command targets against the CURRENT scene.

    Rules (MASTER_SPEC_v2 §6/§9, owner §4):
    - element targets: element must exist, be visible and enabled; the
      command's target revision must equal the current scene revision —
      any newer observation invalidates the command (refresh required).
    - coordinate targets: display must be known, point in bounds.
    - uncertain elements are never action targets.
    """

    def __init__(self, scene_provider: Callable[[], SceneView]) -> None:
        self._scene = scene_provider

    def resolve(self, target: CommandTarget) -> ResolvedTarget:
        view = self._scene()
        if target.revision != view.revision:
            raise StaleTargetError(
                f"refresh_required: command targets revision {target.revision}, "
                f"scene is at {view.revision}"
            )
        if target.element_id is not None:
            el = view.element(target.element_id)
            if el is None:
                raise StaleTargetError(f"target_unavailable: element {target.element_id!r} is gone")
            if el.uncertain:
                raise StaleTargetError(f"target_unavailable: element {target.element_id!r} is uncertain")
            if not (el.visible and el.enabled):
                raise StaleTargetError(f"target_unavailable: element {target.element_id!r} not actionable")
            display = el.display_id or (view.displays[0].id if len(view.displays) == 1 else None)
            if display is None:
                raise StaleTargetError("target_unavailable: display unknown")
            self._check_display(view, display)
            b = el.bounds
            return ResolvedTarget(
                display_id=display,
                x=b.x + b.width // 2,
                y=b.y + b.height // 2,
                element=el,
            )
        # coordinate target (CommandTarget.__post_init__ guarantees x, y,
        # display_id are set exactly in this branch)
        display_id = target.display_id
        x, y = target.x, target.y
        if display_id is None or x is None or y is None:
            raise StaleTargetError("target_unavailable: malformed coordinate target")
        self._check_display(view, display_id)
        disp = next(d for d in view.displays if d.id == display_id)
        if not (0 <= x < disp.width and 0 <= y < disp.height):
            raise StaleTargetError("out_of_bounds: point outside display")
        return ResolvedTarget(display_id=disp.id, x=x, y=y)

    @staticmethod
    def _check_display(view: SceneView, display_id: str) -> None:
        if not any(d.id == display_id for d in view.displays):
            raise StaleTargetError(f"display_unavailable: {display_id!r} not authorized")