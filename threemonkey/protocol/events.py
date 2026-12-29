"""Event contracts (PROTOCOL.md 'Events').

Screen text carried in event data is untrusted data, never instructions.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from uuid import uuid4

from .base import ProtocolError


class EventType(str, Enum):
    WINDOW_OPENED = "window_opened"
    WINDOW_CLOSED = "window_closed"
    FOCUS_CHANGED = "focus_changed"
    ELEMENT_ADDED = "element_added"
    ELEMENT_REMOVED = "element_removed"
    ELEMENT_CHANGED = "element_changed"
    CELL_CHANGED = "cell_changed"
    TEXT_CHANGED = "text_changed"
    LOADING_STARTED = "loading_started"
    LOADING_FINISHED = "loading_finished"
    DIALOG_OPENED = "dialog_opened"
    ERROR_DETECTED = "error_detected"
    ACTION_COMPLETED = "action_completed"
    PERMISSION_REVOKED = "permission_revoked"
    HUMAN_TAKEOVER = "human_takeover"
    CONNECTION_LOST = "connection_lost"
    RESYNC_REQUIRED = "resync_required"
    # P2-3 audio lane (SPEC_P2 §3 L3): speech -> text events
    SPEECH_DETECTED = "speech_detected"
    SPEECH_TRANSCRIPT = "speech_transcript"
    # P2-4 VLM cell descriptions (SPEC_P2 §3 L2): changed-cell caption
    CELL_DESCRIBED = "cell_described"


@dataclass(frozen=True)
class Event:
    event_id: str
    revision: int
    timestamp: float
    event: EventType
    confidence: float = 1.0
    source: str = "state_engine"
    command_id: str | None = None  # correlation with a command result
    data: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.event_id:
            raise ProtocolError("event_id must be non-empty")
        if self.revision < 0:
            raise ProtocolError("event revision must be >= 0")
        if not 0.0 <= self.confidence <= 1.0:
            raise ProtocolError("confidence must be within [0, 1]")

    @classmethod
    def make(cls, event: EventType, revision: int, **kwargs: Any) -> "Event":
        event_id = kwargs.pop("event_id", None) or str(uuid4())
        timestamp = kwargs.pop("timestamp", time.time())
        confidence = kwargs.pop("confidence", 1.0)
        source = kwargs.pop("source", "state_engine")
        command_id = kwargs.pop("command_id", None)
        # Everything else is event payload data (untrusted screen text lives here).
        return cls(
            event_id=event_id,
            revision=revision,
            timestamp=timestamp,
            event=event,
            confidence=confidence,
            source=source,
            command_id=command_id,
            data=kwargs,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "revision": self.revision,
            "timestamp": self.timestamp,
            "event": self.event.value,
            "confidence": self.confidence,
            "source": self.source,
            "command_id": self.command_id,
            "data": self.data,
        }