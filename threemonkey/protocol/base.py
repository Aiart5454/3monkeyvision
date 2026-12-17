"""Message envelope. Every frame is exactly one Envelope (PROTOCOL.md)."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

PROTOCOL_VERSION = "0.2"  # 0.2: AUTH/ERROR envelope types (P0-5 transport)

_ENVELOPE_KEYS = frozenset(
    {"version", "type", "message_id", "device_id", "session_id", "timestamp", "sequence", "payload"}
)


class ProtocolError(ValueError):
    """Malformed or contract-violating message."""


class MessageType(str, Enum):
    STATE_SNAPSHOT = "state_snapshot"
    STATE_DELTA = "state_delta"
    COMMAND = "command"
    COMMAND_RESULT = "command_result"
    EVENT = "event"
    HEARTBEAT = "heartbeat"
    RESYNC = "resync"
    AUTH = "auth"      # handshake: pairing code or session token (client->server first frame)
    ERROR = "error"    # non-fatal rejection (scope, invalid command, backpressure)


@dataclass(frozen=True)
class Envelope:
    version: str
    type: MessageType
    message_id: str
    device_id: str
    session_id: str
    timestamp: float
    sequence: int  # scoped to session
    payload: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.message_id:
            raise ProtocolError("message_id must be non-empty")
        if not self.device_id:
            raise ProtocolError("device_id must be non-empty")
        if not self.session_id:
            raise ProtocolError("session_id must be non-empty")
        if self.sequence < 0:
            raise ProtocolError("sequence must be >= 0")
        if not isinstance(self.payload, dict):
            raise ProtocolError("payload must be a dict")
        if self.type not in MessageType:
            raise ProtocolError(f"unknown message type: {self.type!r}")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Envelope":
        if not isinstance(raw, dict):
            raise ProtocolError("envelope must be a JSON object")
        keys = set(raw)
        missing = _ENVELOPE_KEYS - keys
        if missing:
            raise ProtocolError(f"envelope missing keys: {sorted(missing)}")
        unknown = keys - _ENVELOPE_KEYS
        if unknown:
            raise ProtocolError(f"envelope has unknown keys: {sorted(unknown)}")
        try:
            mtype = MessageType(raw["type"])
        except ValueError:
            raise ProtocolError(f"unknown message type: {raw['type']!r}") from None
        return cls(
            version=str(raw["version"]),
            type=mtype,
            message_id=str(raw["message_id"]),
            device_id=str(raw["device_id"]),
            session_id=str(raw["session_id"]),
            timestamp=float(raw["timestamp"]),
            sequence=int(raw["sequence"]),
            payload=dict(raw["payload"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "type": self.type.value,
            "message_id": self.message_id,
            "device_id": self.device_id,
            "session_id": self.session_id,
            "timestamp": self.timestamp,
            "sequence": self.sequence,
            "payload": self.payload,
        }

    @classmethod
    def new(
        cls,
        mtype: MessageType,
        *,
        device_id: str,
        session_id: str,
        message_id: str = "",
        sequence: int = 0,
        payload: dict | None = None,
    ) -> "Envelope":
        return cls(
            version=PROTOCOL_VERSION,
            type=mtype,
            message_id=message_id or str(time.time_ns()),
            device_id=device_id,
            session_id=session_id,
            timestamp=time.time(),
            sequence=sequence,
            payload=payload or {},
        )