"""Bounded event buffer with deduplication and sequence-gap detection.

Events are session-scoped and sequence-tracked. When the buffer has
evicted past a consumer's sequence, the consumer must resync.
"""
from __future__ import annotations

from collections import deque

from ..protocol.events import Event

MAX_EVENTS = 128


class EventBuffer:
    def __init__(self, capacity: int = MAX_EVENTS) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._events: deque[Event] = deque(maxlen=capacity)
        self._ids: set[str] = set()
        self.sequence = 0  # last assigned sequence number

    @property
    def oldest_sequence(self) -> int | None:
        return self._events[0].data["_sequence"] if self._events else None

    def push(self, event: Event) -> bool:
        """Append event. Returns False if it is a duplicate (already seen)."""
        if event.event_id in self._ids:
            return False
        self.sequence += 1
        tagged = Event(
            event_id=event.event_id,
            revision=event.revision,
            timestamp=event.timestamp,
            event=event.event,
            confidence=event.confidence,
            source=event.source,
            command_id=event.command_id,
            data={**event.data, "_sequence": self.sequence},
        )
        if len(self._events) == self._events.maxlen:
            self._ids.discard(self._events[0].event_id)
        self._events.append(tagged)
        self._ids.add(tagged.event_id)
        return True

    def since(self, sequence: int) -> dict:
        """Events after `sequence`, or an explicit resync request.

        Never fabricates: if the requested sequence fell out of the
        buffer (evicted) or is ahead of the buffer, resync is required.
        """
        if not self._events:
            if sequence >= 0:
                return {"resync_required": True, "sequence": self.sequence}
            return {"resync_required": False, "events": [], "sequence": 0}
        oldest = self._events[0].data["_sequence"]
        if sequence < oldest - 1 or sequence > self.sequence:
            return {"resync_required": True, "sequence": self.sequence}
        events = [e for e in self._events if e.data["_sequence"] > sequence]
        return {"resync_required": False, "events": events, "sequence": self.sequence}