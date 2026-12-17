"""Motor executor: policy-gated command execution with observed verification.

Runs on its own thread so inference never blocks control and control never
blocks capture. Stop cancels the queued commands, releases held keys and
buttons, and is irreversible for the session. Injection acknowledgement is
never reported as success: without an observed effect the result is UNKNOWN.
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from ..io.base import IoError, LeaseRevokedError
from ..protocol.commands import Command, CommandResult, CommandStatus, Operation
from ..protocol.events import Event, EventType
from .policy import ControlPolicy, StaleTargetError, TargetResolver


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


class MotorExecutor:
    """Serialized command execution against a MotorBackend.

    Every injection passes: policy check (lease/consent/kill) -> target
    freshness -> injection -> observed-effect verification within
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
    ) -> None:
        self._backend = backend
        self._policy = policy
        self._resolver = resolver
        self._scene_revision = scene_revision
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
        self.stats = {"executed": 0, "rejected": 0, "cancelled": 0}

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

    def stop(self, reason: str = "emergency_stop") -> float:
        """Cancel queued commands, release held input, kill the lease.

        Returns the stop latency in ms (target: emergency_stop_target_ms).
        Irreversible for the session.
        """
        t0 = self._clock()
        self._stopped.set()
        self._policy.stop(reason)
        # Drain queued work: everything not yet started is cancelled.
        drained = 0
        while True:
            try:
                _cmd, result_q, cid = self._queue.get_nowait()
            except queue.Empty:
                break
            result_q.put(CommandResult(cid, CommandStatus.CANCELLED,
                                       "cancelled_by_stop"))
            drained += 1
        try:
            self._backend.release_all()
        except Exception:
            pass  # release must never raise during stop
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        self.stats["cancelled"] += drained
        return round((self._clock() - t0) * 1000, 2)

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                command, result_q, cid = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                result = self.execute({"command": command, "command_id": cid})
            except Exception as exc:  # a bad command must not kill the worker
                result = CommandResult(cid, CommandStatus.FAILED,
                                       f"executor_error: {exc}")
            try:
                result_q.put_nowait(result)
            except queue.Full:  # caller timed out; result discarded
                pass

    # -- submission ------------------------------------------------------------

    def submit(self, command: "Command", command_id: str = "") -> CommandResult:
        """Queue one command (worker-thread execution) and await its result.

        Raises IoError when the queue is full (bounded backpressure) or the
        command deadline passes.
        """
        if self._stopped.is_set():
            return CommandResult(command_id, CommandStatus.FAILED, "host_stopped")
        cid = command_id or uuid.uuid4().hex
        result_q: queue.Queue = queue.Queue(maxsize=1)
        try:
            self._queue.put_nowait((command, result_q, cid))
        except queue.Full:
            self.stats["rejected"] += 1
            raise IoError("command queue full; backpressure")
        deadline = self._clock() + self._command_timeout + 0.5
        while self._clock() < deadline:
            try:
                return result_q.get_nowait()
            except queue.Empty:
                if self._stopped.is_set():
                    return CommandResult(cid, CommandStatus.CANCELLED, "cancelled_by_stop")
                time.sleep(0.005)
        return CommandResult(cid, CommandStatus.CANCELLED, "deadline_exceeded")

    # -- execution -------------------------------------------------------------

    def execute(self, entry: dict) -> CommandResult:
        """Execute one command. `entry` is {command: Command, command_id: str}
        or a bare Command (tests)."""
        command: Command = entry.get("command") if isinstance(entry, dict) else entry
        if not isinstance(command, Command):
            raise IoError("execute expects a Command")
        cid = entry.get("command_id", "") if isinstance(entry, dict) else uuid.uuid4().hex
        t0 = self._clock()
        op = command.operation

        # STOP outranks everything, including the lease (owner §6).
        if op is Operation.STOP:
            latency = self.stop(str(command.arguments.get("reason", "remote_stop")))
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

        revision_before = self._scene_revision()
        try:
            self._inject(op, command, resolved)
        except LeaseRevokedError:
            raise  # lost lease mid-action: stop, do not retry blindly
        except Exception as exc:
            self.stats["rejected"] += 1
            return self._finish(cid, CommandStatus.FAILED, f"injection_failed: {exc}", None, t0)

        if command.idempotency_key:
            self._remember_key(command.idempotency_key)

        # Observed verification: injection ack alone is never "succeeded".
        observed = self._wait_effect(revision_before)
        status = CommandStatus.SUCCEEDED if observed else CommandStatus.UNKNOWN
        reason = "ok" if observed else "no_observed_effect"
        verification = {"injected": True, "observed": observed}
        self.stats["executed"] += 1
        return self._finish(cid, status, reason, self._scene_revision(), t0,
                            verification=verification)

    def _inject(self, op: Operation, command: Command, resolved) -> None:
        if op is Operation.CLICK:
            button = str(command.arguments.get("button", "left"))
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
            self._backend.type_text(resolved.display_id if resolved else "primary",
                                    str(command.arguments["text"]))
        elif op is Operation.HOTKEY:
            self._backend.hotkey("primary", [str(k) for k in command.arguments["keys"]])
        elif op is Operation.VERIFY:
            pass  # verification-only: effect check happens below
        else:
            raise IoError(f"unsupported operation {op.value}")

    def _wait_effect(self, revision_before: int) -> bool | None:
        """Poll the scene revision until it moves or the timeout passes."""
        deadline = self._clock() + self._verify_timeout
        while self._clock() < deadline:
            if self._scene_revision() != revision_before:
                return True
            time.sleep(0.01)
        return False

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
                    data={"operation": reason, "status": status.value},
                ))
            except Exception:
                pass  # diagnostics must never break execution
        return result