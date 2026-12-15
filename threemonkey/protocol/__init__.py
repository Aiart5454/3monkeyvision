"""Typed protocol contracts — PROTOCOL.md draft 0.1.

Stdlib dataclasses only. Migration to Pydantic is deferred until the
stack decision is validated (docs/ARCHITECTURE.md).
"""
from .base import PROTOCOL_VERSION, Envelope, MessageType, ProtocolError
from .state import Bounds, Display, Element, StateDelta, StateSnapshot
from .commands import (
    Command,
    CommandResult,
    CommandStatus,
    CommandTarget,
    MAX_SEQUENCE_STEPS,
    Operation,
    VerifySpec,
)
from .events import Event, EventType

__all__ = [
    "PROTOCOL_VERSION",
    "Envelope",
    "MessageType",
    "ProtocolError",
    "Bounds",
    "Display",
    "Element",
    "StateDelta",
    "StateSnapshot",
    "Command",
    "CommandResult",
    "CommandStatus",
    "CommandTarget",
    "MAX_SEQUENCE_STEPS",
    "Operation",
    "VerifySpec",
    "Event",
    "EventType",
]