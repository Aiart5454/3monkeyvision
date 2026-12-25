"""Command and result contracts (PROTOCOL.md 'Command').

No shell operation exists — by design. Command execution requires an
authorized session and an active control lease; the policy gate lives
in the client (engine), never here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .base import ProtocolError

MAX_SEQUENCE_STEPS = 16  # execute_sequence bound


class Operation(str, Enum):
    OBSERVE = "observe"
    FIND = "find"
    GROUND = "ground"
    CLICK = "click"
    MOVE = "move"
    DRAG = "drag"
    SCROLL = "scroll"
    TYPE = "type"
    HOTKEY = "hotkey"
    WAIT_UNTIL = "wait_until"
    WATCH = "watch"
    EXECUTE_SEQUENCE = "execute_sequence"
    VERIFY = "verify"
    PAUSE = "pause"
    RESUME = "resume"
    STOP = "stop"
    OPEN_VIEWER = "open_viewer"
    TAKEOVER = "takeover"
    GET_HISTORY = "get_history"


class CommandStatus(str, Enum):
    ACCEPTED = "accepted"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"  # injection acknowledged, effect not observable


@dataclass(frozen=True)
class CommandTarget:
    revision: int  # the revision this command was issued against
    element_id: str | None = None
    x: int | None = None
    y: int | None = None
    display_id: str | None = None  # required for coordinate targets

    def __post_init__(self) -> None:
        has_element = self.element_id is not None
        has_coords = self.x is not None or self.y is not None
        if has_element == has_coords:
            raise ProtocolError("target must have exactly one of element_id or (x, y)")
        if has_coords:
            if self.x is None or self.y is None:
                raise ProtocolError("coordinate target needs both x and y")
            if not self.display_id:
                raise ProtocolError("coordinate target requires display_id (authorized display)")
        if self.revision < 0:
            raise ProtocolError("target revision must be >= 0")


@dataclass(frozen=True)
class VerifySpec:
    condition: str = "state_changed"  # observed verification, separate from injection ack


@dataclass(frozen=True)
class Command:
    operation: Operation
    target: CommandTarget | None = None
    arguments: dict = field(default_factory=dict)
    deadline_ms: int = 3000
    verify: VerifySpec | None = None
    idempotency_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation.value,
            "target": None if self.target is None else {
                "element_id": self.target.element_id,
                "x": self.target.x,
                "y": self.target.y,
                "display_id": self.target.display_id,
                "revision": self.target.revision,
            },
            "arguments": dict(self.arguments),
            "deadline_ms": self.deadline_ms,
            "verify": None if self.verify is None else {"condition": self.verify.condition},
            "idempotency_key": self.idempotency_key,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Command":
        if not isinstance(raw, dict):
            raise ProtocolError("command must be a JSON object")
        try:
            operation = Operation(raw["operation"])
        except KeyError:
            raise ProtocolError("command missing 'operation'") from None
        except ValueError:
            raise ProtocolError(f"unknown operation: {raw['operation']!r}") from None
        target_raw = raw.get("target")
        target = None
        if target_raw is not None:
            if not isinstance(target_raw, dict):
                raise ProtocolError("command target must be an object")
            try:
                target = CommandTarget(
                    revision=int(target_raw.get("revision", 0)),
                    element_id=target_raw.get("element_id"),
                    x=target_raw.get("x"),
                    y=target_raw.get("y"),
                    display_id=target_raw.get("display_id"),
                )
            except (TypeError, ValueError) as exc:
                raise ProtocolError(f"invalid command target: {exc}") from exc
        verify_raw = raw.get("verify")
        verify = None
        if verify_raw is not None:
            if not isinstance(verify_raw, dict) or "condition" not in verify_raw:
                raise ProtocolError("verify must be an object with 'condition'")
            verify = VerifySpec(condition=str(verify_raw["condition"]))
        arguments = raw.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ProtocolError("command arguments must be an object")
        return cls(
            operation=operation,
            target=target,
            arguments=dict(arguments),
            deadline_ms=int(raw.get("deadline_ms", 3000)),
            verify=verify,
            idempotency_key=str(raw.get("idempotency_key", "")),
        )

    def __post_init__(self) -> None:
        if not isinstance(self.operation, Operation):
            raise ProtocolError(f"unknown operation: {self.operation!r}")
        if self.deadline_ms <= 0:
            raise ProtocolError("deadline_ms must be > 0")
        op = self.operation
        needs_target = op in {
            Operation.CLICK, Operation.MOVE, Operation.DRAG,
            Operation.SCROLL, Operation.VERIFY,
        }
        if needs_target and self.target is None:
            raise ProtocolError(f"operation {op.value} requires a target")
        if op is Operation.TYPE:
            text = self.arguments.get("text")
            if not isinstance(text, str):
                raise ProtocolError("type requires arguments['text'] (str)")
        if op is Operation.HOTKEY:
            keys = self.arguments.get("keys")
            if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
                raise ProtocolError("hotkey requires arguments['keys'] (non-empty list[str])")
        if op is Operation.SCROLL:
            delta = self.arguments.get("delta")
            if not isinstance(delta, int) or delta == 0:
                raise ProtocolError("scroll requires arguments['delta'] (non-zero int)")
        if op is Operation.EXECUTE_SEQUENCE:
            steps = self.arguments.get("steps")
            if not isinstance(steps, list) or not steps:
                raise ProtocolError("execute_sequence requires arguments['steps'] (non-empty list)")
            if len(steps) > MAX_SEQUENCE_STEPS:
                raise ProtocolError(f"execute_sequence exceeds bound of {MAX_SEQUENCE_STEPS} steps")
            for step in steps:
                if not isinstance(step, dict) or "operation" not in step:
                    raise ProtocolError("execute_sequence steps must be objects with 'operation'")
                try:
                    Operation(step["operation"])
                except ValueError:
                    raise ProtocolError(f"execute_sequence: unknown operation {step['operation']!r}") from None


@dataclass(frozen=True)
class CommandResult:
    command_id: str
    status: CommandStatus
    reason: str
    revision: int | None = None
    duration_ms: int | None = None
    # Injection acknowledgement is separate from observed verification.
    verification: dict | None = None  # {"injected": bool, "observed": bool | None}
    # Read-operation payload (e.g. grounding box). None for control ops.
    data: dict | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "status": self.status.value,
            "reason": self.reason,
            "revision": self.revision,
            "duration_ms": self.duration_ms,
            "verification": self.verification,
            "data": self.data,
        }