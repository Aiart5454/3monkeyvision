"""Mock desktop: typed in-memory stand-in for a real host.

Enforces the policy gate (lease, stop, idempotency, revision freshness),
emits typed events through a bounded buffer, and simulates state changes
for click/type/hotkey without any OS input. Unknown effects stay unknown.
"""
from __future__ import annotations

import time
from uuid import uuid4

from ..protocol.commands import Command, CommandResult, CommandStatus, Operation
from ..protocol.events import Event, EventType
from ..protocol.state import Bounds, Display, Element, StateDelta, StateSnapshot
from .buffer import EventBuffer
from .reducer import diff_snapshots

MAX_COMMAND_KEYS = 1024


class MockDesktop:
    def __init__(self, device_id: str = "mock-device") -> None:
        self.device_id = device_id
        self.session_id = str(uuid4())
        self.revision = 0
        self._elements: dict[str, Element] = {}
        self._displays = (Display("d1", 1920, 1080, 1.0, 0, 0),)
        self._active_window: str | None = "mock-app"
        self.buffer = EventBuffer()
        self.lease = False
        self.stopped = False
        self._used_keys: set[str] = set()
        self._pressed: set[str] = set()  # keys/buttons held down (mock)

    # ---------------------------------------------------------------- state

    def snapshot(self) -> StateSnapshot:
        return StateSnapshot(
            revision=self.revision,
            displays=self._displays,
            active_window=self._active_window,
            elements=tuple(self._elements.values()),
            capture_timestamp=time.time(),
        )

    def update_elements(self, elements: list[Element]) -> StateDelta | None:
        """Replace element set; emits typed diff events. None if unchanged."""
        by_id: dict[str, Element] = {}
        for element in elements:
            if element.id in by_id:
                raise ValueError(f"duplicate element id {element.id!r}")
            by_id[element.id] = element
        if by_id == self._elements:
            return None
        old_snapshot = self.snapshot()
        self.revision += 1
        new_snapshot = self.snapshot_by_elements(by_id)
        delta = diff_snapshots(old_snapshot, new_snapshot)
        self._elements = by_id
        for element in delta.added:
            self._emit(EventType.ELEMENT_ADDED, element=element.to_dict())
        for element in delta.removed:
            self._emit(EventType.ELEMENT_REMOVED, element_id=element)
        for element in delta.updated:
            self._emit(EventType.ELEMENT_CHANGED, element=element.to_dict())
        return delta

    def snapshot_by_elements(self, elements: dict[str, Element]) -> StateSnapshot:
        return StateSnapshot(
            revision=self.revision,
            displays=self._displays,
            active_window=self._active_window,
            elements=tuple(elements.values()),
            capture_timestamp=time.time(),
        )

    # ------------------------------------------------------------- policy

    def authorize(self) -> None:
        """Grant the control lease. No-op after stop (kill switch wins)."""
        if not self.stopped:
            self.lease = True

    def release(self) -> None:
        self.lease = False

    def stop(self) -> None:
        """Local kill switch: revokes lease, releases everything."""
        self.stopped = True
        self.release()
        self._pressed.clear()
        self._emit(EventType.PERMISSION_REVOKED, reason="local_stop")

    def disconnect(self) -> None:
        """Connection lost: cancel actions, release pressed keys/buttons."""
        released = sorted(self._pressed)
        self._pressed.clear()
        self.release()
        self._emit(EventType.CONNECTION_LOST, released=released)

    # ------------------------------------------------------------- events

    def _emit(self, event: EventType, **data) -> Event:
        ev = Event.make(event, revision=self.revision, **data)
        self.buffer.push(ev)
        return ev

    def events_since(self, sequence: int) -> dict:
        return self.buffer.since(sequence)

    # ----------------------------------------------------------- commands

    def execute(self, command: Command) -> CommandResult:
        started = time.monotonic()

        def result(status: CommandStatus, reason: str, **extra) -> CommandResult:
            command_id = command.idempotency_key or str(uuid4())
            # Event data carries no revision — it is a first-class Event field.
            self._emit(EventType.ACTION_COMPLETED,
                       command_id=command_id, status=status.value, reason=reason)
            duration = int((time.monotonic() - started) * 1000)
            return CommandResult(
                command_id=command_id,
                status=status,
                reason=reason,
                revision=self.revision,
                duration_ms=duration,
                verification=extra.get("verification"),
            )

        # Policy gate — order matters and is contractual.
        if self.stopped or not self.lease:
            return result(CommandStatus.FAILED, "not_authorized")
        if command.idempotency_key:
            if command.idempotency_key in self._used_keys:
                return result(CommandStatus.FAILED, "duplicate_command")
            if len(self._used_keys) >= MAX_COMMAND_KEYS:
                return result(CommandStatus.FAILED, "session_command_limit")
            self._used_keys.add(command.idempotency_key)
        op = command.operation

        if op is Operation.STOP:
            self.stop()
            return result(CommandStatus.SUCCEEDED, "stopped")

        if op is Operation.OBSERVE:
            return result(CommandStatus.SUCCEEDED, "observed")

        if op is Operation.FIND:
            label = command.arguments.get("label", "")
            hits = [e for e in self._elements.values() if e.label == label]
            return result(
                CommandStatus.SUCCEEDED,
                "found" if hits else "not_found",
                verification={"matches": [e.id for e in hits]},
            )

        if op in {Operation.CLICK, Operation.MOVE, Operation.DRAG, Operation.SCROLL}:
            target = command.target
            assert target is not None  # validated in Command.__post_init__
            if target.revision != self.revision:
                return result(CommandStatus.FAILED, "refresh_required")
            element = None
            if target.element_id is not None:
                element = self._elements.get(target.element_id)
                if element is None:
                    return result(CommandStatus.FAILED, "target_unavailable")
                if not element.enabled or not element.visible:
                    return result(CommandStatus.FAILED, "target_unavailable")
            # Mock workflow only: simulate observed effect where defined.
            if op is Operation.CLICK and element is not None and element.id == "retry":
                self.update_elements([
                    Element("status", "text", "Connected", Bounds(10, 10, 150, 30),
                            display_id="d1", source="mock"),
                ])
                status_el = self._elements.get("status")
                observed = status_el is not None and status_el.label == "Connected"
                return result(
                    CommandStatus.SUCCEEDED if observed else CommandStatus.UNKNOWN,
                    "mock_state_verified" if observed else "no_observed_effect",
                    verification={"injected": True, "observed": observed},
                )
            return result(
                CommandStatus.UNKNOWN,
                "no_observed_effect",
                verification={"injected": True, "observed": None},
            )

        if op is Operation.TYPE:
            self._pressed.update(command.arguments.get("text", ""))
            self._pressed.clear()  # mock: typing completes synchronously
            return result(
                CommandStatus.UNKNOWN, "no_observed_effect",
                verification={"injected": True, "observed": None},
            )

        if op is Operation.HOTKEY:
            keys = command.arguments.get("keys", [])
            self._pressed.update(keys)
            if "ctrl" in keys or "alt" in keys:
                self._pressed.clear()  # mock: modifiers released on completion
            return result(
                CommandStatus.UNKNOWN, "no_observed_effect",
                verification={"injected": True, "observed": None},
            )

        if op in {Operation.WAIT_UNTIL, Operation.WATCH, Operation.EXECUTE_SEQUENCE,
                  Operation.PAUSE, Operation.RESUME, Operation.OPEN_VIEWER,
                  Operation.TAKEOVER, Operation.GET_HISTORY, Operation.VERIFY}:
            # Explicit, honest: not implemented in the mock. Never fabricate.
            return result(CommandStatus.FAILED, "unsupported_in_mock")

        return result(CommandStatus.FAILED, "unsupported")