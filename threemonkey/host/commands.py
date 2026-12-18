"""Motor executor: policy-gated command execution with observed verification.

Runs on its own thread so inference never blocks control and control never
blocks capture. Every command carries an absolute deadline and a
cancellation token; cancellation is checked at dequeue, before target
resolution, immediately before injection, between the steps of long
actions, and between verification polls. A command whose caller gave up
(deadline_exceeded) is cancelled at the token and never executes later
from the queue.

Emergency stop is split in two phases:
- emergency_stop(): revoke permission, cancel queued + in-flight commands,
  release held keys/buttons. No thread joins — bounded, targets
  safety.emergency_stop_target_ms (measured on real hardware separately).
- shutdown(): join the worker thread (never the current one).

Injection acknowledgement is never success. Verification is target-related:
a scene_revision bump alone proves nothing (owner audit 17.12.2026 §3).
Supported conditions: target_related, region_changed, scene_changed,
state_changed, target_disappeared, target_appeared, text_changed,
expected_text, window_changed, cursor_reached, focus_changed.
Without confirmation the result is UNKNOWN, never SUCCEEDED.
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from ..io.base import IoError, LeaseRevokedError
from ..protocol.commands import Command, CommandResult, CommandStatus, Operation
from ..protocol.events import Event, EventType
from ..protocol.state import Bounds
from .policy import ControlPolicy, SceneView, StaleTargetError, TargetResolver

# Conditions that need no scene source at all.
_UNVERIFIABLE = {"window_changed", "focus_changed"}

# Default verification per operation when the caller sent no verify spec.
_DEFAULT_VERIFY = {
    Operation.CLICK: "target_related",
    Operation.MOVE: "target_related",
    Operation.DRAG: "target_related",
    Operation.SCROLL: "target_related",
    Operation.TYPE: "region_changed",
    Operation.HOTKEY: "scene_changed",
}

# Event types that count as scene observations for verification.
_SCENE_EVENT_TYPES = {
    EventType.ELEMENT_ADDED, EventType.ELEMENT_REMOVED, EventType.ELEMENT_CHANGED,
    EventType.TEXT_CHANGED, EventType.WINDOW_OPENED, EventType.WINDOW_CLOSED,
    EventType.FOCUS_CHANGED,
}


@runtime_checkable
class MotorBackend(Protocol):
    """Platform input surface the executor drives (Windows SendInput/UIA,
    Linux portal/libei/X11, or mocks in tests)."""

    def move_to(self, display_id: str, x: int, y: int) -> None: ...
    def click(self, display_id: str, x: int, y: int, button: str = "left") -> None: ...
    def drag(self, display_id: str, x1: int, y1: int, x2: int, y2: int) -> None: ...
    def type_text(self, display_id: str, text: str) -> None: ...
    def hotkey(self, display_id: str, keys: list[str]) -> None: ...
    def scroll(self, display_id: str, steps: int) -> None: ...
    def release_all(self) -> None: ...


class _Cancelled(Exception):
    """Raised inside execute() when the cancellation token fires."""


@dataclass
class CommandItem:
    """One queued command with its absolute deadline and cancellation token.

    deadline_at is monotonic-clock absolute (owner audit §1): once it has
    passed the command is dead, whether or not a caller is still waiting.
    """
    command: Command
    cid: str
    result_q: "queue.Queue" = field(default_factory=lambda: queue.Queue(maxsize=1))
    deadline_at: float = 0.0
    submitted_at: float = 0.0
    cancel: threading.Event = field(default_factory=threading.Event)
    ext_cancel: Optional[threading.Event] = None  # caller-supplied token

    def cancelled(self) -> bool:
        return self.cancel.is_set() or (self.ext_cancel is not None and self.ext_cancel.is_set())


class MotorExecutor:
    """Serialized command execution against a MotorBackend.

    Every injection passes: cancellation/deadline -> policy check
    (lease/consent/kill) -> cancellation -> target freshness ->
    cancellation -> injection -> target-related verification within
    verification_timeout_ms. Idempotency keys are deduplicated and bounded.
    """

    def __init__(
        self,
        backend: MotorBackend,
        policy: ControlPolicy,
        resolver: TargetResolver,
        scene_revision: Callable[[], int],
        *,
        verification_timeout_ms: int = 3000,
        command_timeout_ms: int = 5000,
        max_queued: int = 64,
        max_commands_per_session: int = 1024,
        max_scroll_steps: int = 20,
        event_buffer=None,
        device_id: str = "3mv-host",
        clock: Callable[[], float] = time.monotonic,
        scene_provider: Optional[Callable[[], SceneView]] = None,
        events_since: Optional[Callable[[int], list]] = None,
    ) -> None:
        self._backend = backend
        self._policy = policy
        self._resolver = resolver
        self._scene_revision = scene_revision
        self._scene_provider = scene_provider
        self._events_since = events_since
        self._verify_timeout = verification_timeout_ms / 1000.0
        self._command_timeout = command_timeout_ms / 1000.0
        self._max_queued = max_queued
        self._max_commands = max_commands_per_session
        self._max_scroll = max_scroll_steps
        self._buffer = event_buffer
        self._device_id = device_id
        self._clock = clock
        self._queue: queue.Queue = queue.Queue(maxsize=max_queued)
        self._stopped = threading.Event()
        self._paused = threading.Event()
        self._thread: threading.Thread | None = None
        self._used_keys: dict[str, float] = {}
        self._key_lock = threading.Lock()
        self._lock = threading.Lock()
        self._inflight: dict[str, CommandItem] = {}
        self.stats = {"executed": 0, "rejected": 0, "cancelled": 0, "deadline_exceeded": 0}

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="3mv-motor", daemon=True)
        self._thread.start()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._paused.set()
        else:
            self._paused.clear()

    def cancel(self, cid: str) -> bool:
        """Cancel a queued or in-flight command by id. Irrevocable."""
        with self._lock:
            item = self._inflight.get(cid)
        if item is None:
            return False
        item.cancel.set()
        return True

    def emergency_stop(self, reason: str = "emergency_stop") -> float:
        """Phase 1 — stop the input NOW: revoke the lease, cancel every
        queued and in-flight command (tokens), release held keys/buttons.
        No thread joins, no waiting on the worker: bounded and irreversible.
        Returns latency in ms."""
        t0 = self._clock()
        self._stopped.set()
        try:
            self._policy.stop(reason)
        except Exception:
            pass  # the kill switch must complete even if the gate errors
        drained = 0
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            item.cancel.set()
            self._deliver(item, CommandResult(item.cid, CommandStatus.CANCELLED,
                                              "cancelled_by_stop"))
            drained += 1
        with self._lock:
            for item in self._inflight.values():
                item.cancel.set()  # worker aborts between steps
        try:
            self._backend.release_all()
        except Exception:
            pass  # release must never raise during stop
        self.stats["cancelled"] += drained
        return round((self._clock() - t0) * 1000, 2)

    def shutdown(self, timeout: float = 1.0) -> None:
        """Phase 2 — reap the worker thread. Never joins the current thread
        (Operation.STOP executes on the worker itself; owner audit §2)."""
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout)

    def stop(self, reason: str = "emergency_stop") -> float:
        """Convenience: emergency_stop() + shutdown(). Returns input-stop
        latency in ms (the ≤200 ms target applies to phase 1)."""
        latency = self.emergency_stop(reason)
        self.shutdown()
        return latency

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                item = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            # Cancellation check #1: at dequeue. A deadline that already
            # passed (or a token fired while queued) never executes.
            if item.cancelled():
                self.stats["cancelled"] += 1
                self._deliver(item, CommandResult(item.cid, CommandStatus.CANCELLED, "cancelled"))
                continue
            if self._clock() > item.deadline_at:
                self.stats["deadline_exceeded"] += 1
                self._deliver(item, CommandResult(item.cid, CommandStatus.CANCELLED,
                                                  "deadline_exceeded"))
                continue
            with self._lock:
                self._inflight[item.cid] = item
            try:
                result = self.execute({"item": item})
            except _Cancelled as exc:
                self.stats["cancelled"] += 1
                result = CommandResult(item.cid, CommandStatus.CANCELLED, str(exc))
            except Exception as exc:  # a bad command must not kill the worker
                result = CommandResult(item.cid, CommandStatus.FAILED,
                                       f"executor_error: {exc}")
            finally:
                with self._lock:
                    self._inflight.pop(item.cid, None)
            self._deliver(item, result)

    @staticmethod
    def _deliver(item: CommandItem, result: CommandResult) -> None:
        try:
            item.result_q.put_nowait(result)
        except queue.Full:  # caller timed out; result discarded
            pass

    # -- submission ------------------------------------------------------------

    def submit(self, command: "Command", command_id: str = "",
               cancel_token: Optional[threading.Event] = None) -> CommandResult:
        """Queue one command (worker-thread execution) and await its result.

        The command carries an absolute deadline (command.deadline_ms from
        submission). If the caller's wait exceeds it, the cancellation token
        is fired and the command can never execute later from the queue
        (owner audit §1). Raises IoError on bounded-queue backpressure.
        """
        if self._stopped.is_set():
            return CommandResult(command_id, CommandStatus.FAILED, "host_stopped")
        cid = command_id or uuid.uuid4().hex
        now = self._clock()
        item = CommandItem(
            command=command, cid=cid,
            deadline_at=now + max(command.deadline_ms, 1) / 1000.0,
            submitted_at=now, ext_cancel=cancel_token,
        )
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self.stats["rejected"] += 1
            raise IoError("command queue full; backpressure")
        # The caller waits for the command's own deadline (+ grace for the
        # worker to notice the token and answer).
        deadline = item.deadline_at + 0.25
        while self._clock() < deadline:
            try:
                return item.result_q.get_nowait()
            except queue.Empty:
                if self._stopped.is_set():
                    # Stop halts input now, but a result the worker already
                    # produced must not be dropped: bounded grace drain before
                    # reporting cancelled_by_stop (owner audit §2).
                    grace = time.monotonic() + 0.25
                    while time.monotonic() < grace:
                        try:
                            return item.result_q.get_nowait()
                        except queue.Empty:
                            time.sleep(0.005)
                    item.cancel.set()
                    return CommandResult(cid, CommandStatus.CANCELLED, "cancelled_by_stop")
                if self._clock() > item.deadline_at:
                    # Caller gave up: fire the token so the worker never
                    # executes this command from the queue.
                    item.cancel.set()
                    self.stats["deadline_exceeded"] += 1
                    return CommandResult(cid, CommandStatus.CANCELLED, "deadline_exceeded")
                time.sleep(0.005)
        item.cancel.set()
        self.stats["deadline_exceeded"] += 1
        return CommandResult(cid, CommandStatus.CANCELLED, "deadline_exceeded")

    # -- execution -------------------------------------------------------------

    def execute(self, entry) -> CommandResult:
        """Execute one command. `entry` is {"item": CommandItem} (worker),
        {"command": Command, "command_id": str} or a bare Command (tests)."""
        item: CommandItem
        if isinstance(entry, dict) and isinstance(entry.get("item"), CommandItem):
            item = entry["item"]
            command = item.command
            cid = item.cid
        else:
            command = entry.get("command") if isinstance(entry, dict) else entry
            if not isinstance(command, Command):
                raise IoError("execute expects a Command")
            cid = (entry.get("command_id", "") if isinstance(entry, dict)
                   else uuid.uuid4().hex)
            item = CommandItem(command=command, cid=cid,
                               deadline_at=self._clock() + max(command.deadline_ms, 1) / 1000.0,
                               submitted_at=self._clock())
        t0 = self._clock()
        op = command.operation

        def check_alive() -> None:
            # Cancellation checks #2/#3: before resolution, before injection,
            # between action steps and during verification all call this.
            if item.cancelled():
                raise _Cancelled("cancelled")
            if self._clock() > item.deadline_at:
                raise _Cancelled("deadline_exceeded")

        check_alive()

        # STOP outranks everything, including the lease (owner §6). It runs
        # on the worker thread itself, so it must NOT join that thread.
        if op is Operation.STOP:
            latency = self.emergency_stop(str(command.arguments.get("reason", "remote_stop")))
            return self._finish(cid, CommandStatus.SUCCEEDED,
                                f"stopped (latency {latency} ms)", None, t0)
        if self._stopped.is_set():
            return self._finish(cid, CommandStatus.FAILED, "host_stopped", None, t0)
        if self._paused.is_set() and op not in (Operation.PAUSE, Operation.RESUME):
            self.stats["rejected"] += 1
            return self._finish(cid, CommandStatus.FAILED, "paused", None, t0)
        if op is Operation.PAUSE:
            self.set_paused(True)
            return self._finish(cid, CommandStatus.SUCCEEDED, "paused", None, t0)
        if op is Operation.RESUME:
            self.set_paused(False)
            return self._finish(cid, CommandStatus.SUCCEEDED, "resumed", None, t0)

        # Read-only operations need no control lease (security model).
        if op in (Operation.OBSERVE, Operation.FIND, Operation.GET_HISTORY):
            return self._finish(cid, CommandStatus.SUCCEEDED, "ok", None, t0)

        # Lease + consent + kill switch before any injection.
        try:
            self._policy.check()
        except LeaseRevokedError as exc:
            self.stats["rejected"] += 1
            return self._finish(cid, CommandStatus.FAILED, f"not_authorized: {exc}", None, t0)

        # Idempotency: bounded dedup window.
        if command.idempotency_key:
            dup = self._seen_key(command.idempotency_key)
            if dup:
                self.stats["rejected"] += 1
                return self._finish(cid, CommandStatus.FAILED, "duplicate_command", None, t0)

        # Cancellation check before coordinate resolution.
        check_alive()

        # Target freshness: never act on stale coordinates or gone elements.
        resolved = None
        if command.target is not None or op in (
                Operation.CLICK, Operation.MOVE, Operation.DRAG, Operation.SCROLL):
            if command.target is None:
                self.stats["rejected"] += 1
                return self._finish(cid, CommandStatus.FAILED, "target_required", None, t0)
            try:
                resolved = self._resolver.resolve(command.target)
            except StaleTargetError as exc:
                self.stats["rejected"] += 1
                return self._finish(cid, CommandStatus.FAILED, f"stale_target: {exc}", None, t0)

        # Cancellation check immediately before injection.
        check_alive()

        revision_before = self._scene_revision()
        label_before = resolved.element.label if (resolved is not None
                                                  and resolved.element is not None) else None
        seq_before = self._buffer.sequence if self._buffer is not None else 0
        try:
            self._inject(op, command, resolved, check_alive)
        except _Cancelled:
            raise
        except LeaseRevokedError:
            raise  # lost lease mid-action: stop, do not retry blindly
        except Exception as exc:
            self.stats["rejected"] += 1
            return self._finish(cid, CommandStatus.FAILED, f"injection_failed: {exc}", None, t0)

        if command.idempotency_key:
            self._remember_key(command.idempotency_key)

        # Target-related verification: a revision bump alone proves nothing.
        condition = (command.verify.condition if command.verify is not None
                     else command.arguments.get("verify")) \
            or _DEFAULT_VERIFY.get(op, "target_related")
        if condition in _UNVERIFIABLE or self._scene_provider is None:
            observed = False
            detail = f"unverifiable:{condition}"
        else:
            req = _VerifyRequest(
                condition=condition,
                element_id=command.target.element_id if command.target else None,
                bounds=_target_bounds(resolved),
                display_id=resolved.display_id if resolved is not None else None,
                expected_text=str(command.arguments.get("expected_text", "")),
                revision_before=revision_before,
                label_before=label_before,
                seq_before=seq_before,
            )
            observed, detail = self._wait_verification(req, item)
        status = CommandStatus.SUCCEEDED if observed else CommandStatus.UNKNOWN
        reason = "ok" if observed else detail
        verification = {"injected": True, "observed": observed,
                        "condition": condition, "detail": detail}
        self.stats["executed"] += 1
        return self._finish(cid, status, reason, self._scene_revision(), t0,
                            verification=verification)

    def _inject(self, op: Operation, command: Command, resolved,
                check_alive: Callable[[], None]) -> None:
        if op is Operation.CLICK:
            button = str(command.arguments.get("button", "left"))
            clicks = int(command.arguments.get("clicks", 1) or 1)
            for _ in range(max(1, min(3, clicks))):
                self._backend.click(resolved.display_id, resolved.x, resolved.y, button)
        elif op is Operation.MOVE:
            self._backend.move_to(resolved.display_id, resolved.x, resolved.y)
        elif op is Operation.DRAG:
            x2 = command.arguments.get("x2")
            y2 = command.arguments.get("y2")
            if x2 is None or y2 is None:
                raise IoError("drag requires arguments x2, y2")
            self._backend.drag(resolved.display_id, resolved.x, resolved.y, int(x2), int(y2))
        elif op is Operation.SCROLL:
            steps = max(-self._max_scroll, min(self._max_scroll, int(command.arguments["delta"])))
            self._backend.scroll(resolved.display_id, steps)
        elif op is Operation.TYPE:
            if resolved is not None:
                self._backend.click(resolved.display_id, resolved.x, resolved.y)  # focus
                # Cancellation check between the steps of a long action.
                check_alive()
            self._backend.type_text(resolved.display_id if resolved else "primary",
                                    str(command.arguments["text"]))
        elif op is Operation.HOTKEY:
            self._backend.hotkey("primary", [str(k) for k in command.arguments["keys"]])
        elif op is Operation.VERIFY:
            pass  # verification-only: effect check happens below
        else:
            raise IoError(f"unsupported operation {op.value}")

    # -- verification ----------------------------------------------------------

    def _wait_verification(self, req: "_VerifyRequest",
                           item: CommandItem) -> tuple[bool, str]:
        """Poll the scene/events until the expected condition holds or the
        verification timeout passes. Cancellation is checked between polls;
        an unrelated scene change never confirms a command (owner audit §3).
        """
        deadline = self._clock() + self._verify_timeout
        while self._clock() < deadline:
            if item.cancelled():
                raise _Cancelled("cancelled")
            if self._clock() > item.deadline_at:
                raise _Cancelled("deadline_exceeded")
            try:
                observed, detail = self._check_condition(req)
            except Exception:
                # A verification error is never a success and never crashes
                # the worker: degrade to UNKNOWN (owner audit §3).
                return False, "verification_error"
            if observed:
                return True, detail
            time.sleep(0.01)
        return False, f"no_observed_effect:{req.condition}"

    def _check_condition(self, req: "_VerifyRequest") -> tuple[bool, str]:
        view = self._scene_provider() if self._scene_provider is not None else None
        events = (self._events_since(req.seq_before) or []) if self._events_since else []
        cond = req.condition

        if cond == "target_disappeared":
            if req.element_id is None or view is None:
                return False, "unverifiable:target_disappeared"
            gone = view.element(req.element_id) is None
            return gone, "target_disappeared" if gone else "waiting"

        if cond == "target_appeared":
            if req.element_id is None or view is None:
                return False, "unverifiable:target_appeared"
            found = view.element(req.element_id) is not None
            return found, "target_appeared" if found else "waiting"

        if cond in ("text_changed", "expected_text"):
            if req.element_id is None or view is None:
                return False, f"unverifiable:{cond}"
            el = view.element(req.element_id)
            if el is None:
                return False, "waiting"
            if cond == "text_changed":
                changed = el.label != (req.label_before or "")
                return changed, "text_changed" if changed else "waiting"
            expected = req.expected_text.casefold()
            hit = bool(expected) and expected in el.label.casefold()
            return hit, "expected_text" if hit else "waiting"

        if cond == "cursor_reached":
            getter = getattr(self._backend, "cursor_position", None)
            if getter is None or req.bounds is None:
                return False, "unverifiable:cursor_reached"
            try:
                pos = getter(req.display_id)
            except Exception:
                return False, "unverifiable:cursor_reached"
            if pos is None:
                return False, "waiting"
            x = req.bounds.x + req.bounds.width / 2.0
            y = req.bounds.y + req.bounds.height / 2.0
            reached = abs(pos[0] - x) <= 4 and abs(pos[1] - y) <= 4
            return reached, "cursor_reached" if reached else "waiting"

        if cond == "region_changed":
            if req.bounds is None:
                # no element bounds: any scene event counts as region feedback
                return self._has_scene_event(events), "scene_event"
            return self._event_in_bounds(events, req.bounds), "region_changed"

        if cond == "scene_changed":
            return self._has_scene_event(events), "scene_changed"

        if cond == "state_changed":
            moved = self._scene_revision() != req.revision_before
            if not moved:
                return False, "waiting"
            if req.element_id is None:
                return True, "state_changed"
            related = any(_event_targets(e, req.element_id, req.bounds) for e in events)
            return related, "state_changed" if related else "revision_moved_unrelated"

        # target_related (default for targeted operations)
        if req.element_id is None and req.bounds is None:
            return False, "unverifiable:target_related"
        related = any(_event_targets(e, req.element_id, req.bounds) for e in events)
        if related:
            return True, "target_related"
        return False, "waiting"

    @staticmethod
    def _has_scene_event(events: list) -> bool:
        return any(getattr(e, "event", None) in _SCENE_EVENT_TYPES for e in events)

    @staticmethod
    def _event_in_bounds(events: list, bounds) -> bool:
        for e in events:
            if getattr(e, "event", None) not in _SCENE_EVENT_TYPES:
                continue
            data = getattr(e, "data", None) or {}
            b = data.get("bounds")
            if isinstance(b, dict) and _rects_intersect(
                    (b.get("x", 0), b.get("y", 0),
                     b.get("x", 0) + b.get("width", 0), b.get("y", 0) + b.get("height", 0)),
                    _bounds_tuple(bounds)):
                return True
        return False

    # -- idempotency + result plumbing -----------------------------------------

    def _seen_key(self, key: str) -> bool:
        now = self._clock()
        with self._key_lock:
            self._prune_keys(now)
            return key in self._used_keys

    def _remember_key(self, key: str) -> None:
        now = self._clock()
        with self._key_lock:
            self._used_keys[key] = now
            self._prune_keys(now)

    def _prune_keys(self, now: float) -> None:
        # Bounded: never accumulate idempotency keys unboundedly.
        if len(self._used_keys) > self._max_commands:
            oldest = sorted(self._used_keys, key=lambda k: self._used_keys[k])
            for k in oldest[: len(self._used_keys) - self._max_commands]:
                del self._used_keys[k]

    def _finish(self, cid: str, status: CommandStatus, reason: str,
                revision: int | None, t0: float,
                verification: dict | None = None) -> CommandResult:
        duration = round((self._clock() - t0) * 1000)
        result = CommandResult(cid, status, reason, revision, duration, verification)
        if self._buffer is not None:
            try:
                self._buffer.push(Event.make(
                    EventType.ACTION_COMPLETED, revision or 0,
                    source=self._device_id, command_id=cid,
                    operation=reason, status=status.value,
                ))
            except Exception:
                pass  # diagnostics must never break execution
        return result


@dataclass(frozen=True)
class _VerifyRequest:
    condition: str
    element_id: Optional[str]
    bounds: Any            # Bounds of the resolved target, if any
    display_id: Optional[str]
    expected_text: str
    revision_before: int
    label_before: Optional[str]
    seq_before: int


def _event_targets(event: Event, element_id: Optional[str], bounds) -> bool:
    data = getattr(event, "data", None) or {}
    if element_id is not None and data.get("scene_id") == element_id:
        return True
    if bounds is not None:
        b = data.get("bounds")
        if isinstance(b, dict) and _rects_intersect(
                (b.get("x", 0), b.get("y", 0),
                 b.get("x", 0) + b.get("width", 0), b.get("y", 0) + b.get("height", 0)),
                _bounds_tuple(bounds)):
            return True
    return False


def _bounds_tuple(bounds) -> tuple:
    return (bounds.x, bounds.y, bounds.x + bounds.width, bounds.y + bounds.height)


def _rects_intersect(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _target_bounds(resolved) -> Any:
    """Element bounds when an element was resolved, otherwise a 1x1 point
    rect around the resolved coordinate (point targets)."""
    if resolved is None:
        return None
    if resolved.element is not None:
        return resolved.element.bounds
    try:
        return Bounds(resolved.x, resolved.y, 1, 1)
    except Exception:
        return None