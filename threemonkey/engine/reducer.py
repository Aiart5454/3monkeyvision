"""State reducer: applies snapshots and deltas, detects revision gaps.

Unknown state is explicit: a reducer with no snapshot is `None`, never
a fabricated empty world. Gap => caller must resync from a full snapshot.
"""
from __future__ import annotations

from ..protocol.state import Element, StateDelta, StateSnapshot


class ReducerError(ValueError):
    """Delta cannot be applied to the current state."""


class RevisionGap(ReducerError):
    """base_revision mismatch or backwards revision — resync required."""

    def __init__(self, expected: int | None, got: int):
        self.expected = expected
        self.got = got
        super().__init__(
            f"revision gap: expected base_revision {expected}, got {got}"
        )


def _element_key(e: Element) -> tuple:
    """Comparable projection of an element, ignoring nothing relevant."""
    return (
        e.id, e.role, e.label,
        e.bounds.x, e.bounds.y, e.bounds.width, e.bounds.height,
        e.display_id, e.enabled, e.visible, e.focused, e.confidence, e.source,
    )


def diff_snapshots(old: StateSnapshot, new: StateSnapshot) -> StateDelta:
    """Compute the delta between two snapshots. Raises if not monotonic."""
    if new.revision <= old.revision:
        raise ReducerError(
            f"new revision {new.revision} must exceed old revision {old.revision}"
        )
    old_by_id = old.elements_by_id()
    new_by_id = new.elements_by_id()
    added = tuple(new_by_id[k] for k in new_by_id if k not in old_by_id)
    removed = tuple(k for k in old_by_id if k not in new_by_id)
    updated = tuple(
        new_by_id[k] for k in new_by_id
        if k in old_by_id and _element_key(new_by_id[k]) != _element_key(old_by_id[k])
    )
    return StateDelta(
        base_revision=old.revision,
        revision=new.revision,
        added=added,
        updated=updated,
        removed=removed,
    )


class StateReducer:
    def __init__(self) -> None:
        self._snapshot: StateSnapshot | None = None

    @property
    def snapshot(self) -> StateSnapshot | None:
        return self._snapshot

    def apply_snapshot(self, snapshot: StateSnapshot) -> None:
        if self._snapshot is not None and snapshot.revision < self._snapshot.revision:
            raise RevisionGap(self._snapshot.revision, snapshot.revision)
        self._snapshot = snapshot

    def apply_delta(self, delta: StateDelta) -> StateSnapshot:
        if self._snapshot is None:
            raise RevisionGap(None, delta.base_revision)
        if delta.base_revision != self._snapshot.revision:
            raise RevisionGap(self._snapshot.revision, delta.base_revision)
        current = self._snapshot.elements_by_id()
        result = dict(current)
        for element in delta.added:
            if element.id in result:
                raise ReducerError(f"delta adds existing id {element.id!r}")
            result[element.id] = element
        for element in delta.updated:
            if element.id not in result:
                raise ReducerError(f"delta updates unknown id {element.id!r}")
            result[element.id] = element
        for element_id in delta.removed:
            if element_id not in result:
                raise ReducerError(f"delta removes unknown id {element_id!r}")
            del result[element_id]
        new_snapshot = StateSnapshot(
            revision=delta.revision,
            displays=self._snapshot.displays,
            active_window=self._snapshot.active_window,
            elements=tuple(result.values()),
            capture_timestamp=self._snapshot.capture_timestamp,
        )
        self._snapshot = new_snapshot
        return new_snapshot