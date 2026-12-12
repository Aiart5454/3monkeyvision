"""Dependency-free semantic desktop prototype. Mock only, no OS input."""
from dataclasses import dataclass, asdict, replace
from collections import deque
from uuid import uuid4

@dataclass(frozen=True)
class Element:
    id: str
    role: str
    label: str
    bounds: tuple[int, int, int, int]
    enabled: bool = True

class Desktop:
    def __init__(self):
        self.session = str(uuid4())
        self.revision = 0
        self.elements = {}
        self.events = deque(maxlen=128)
        self.sequence = 0
        self.lease = False
        self.stopped = False
        self.used = set()

    def emit(self, kind, **payload):
        self.sequence += 1
        self.events.append(dict(sequence=self.sequence, session_id=self.session,
                                revision=self.revision, event=kind, **payload))

    def observe(self):
        return dict(session_id=self.session, revision=self.revision,
                    elements=[asdict(x) for x in self.elements.values()])

    def update(self, elements):
        elements = list(elements)
        new = {e.id: e for e in elements}
        if len(new) != len(elements):
            raise ValueError("duplicate element ID")
        old = self.elements
        if new == old:
            return
        self.revision += 1
        self.elements = new
        for key in old.keys() - new.keys():
            self.emit("element_removed", element_id=key)
        for key, element in new.items():
            if key not in old:
                self.emit("element_added", element=asdict(element))
            elif old[key] != element:
                self.emit("element_changed", element=asdict(element))

    def since(self, sequence):
        if sequence < 0 or sequence > self.sequence or (self.events and sequence < self.events[0]["sequence"] - 1):
            return {"resync_required": True, "snapshot": self.observe(), "sequence": self.sequence}
        return {"resync_required": False, "events": [x for x in self.events if x["sequence"] > sequence]}

    def authorize_mock(self):
        if not self.stopped:
            self.lease = True

    def stop(self):
        self.stopped = True
        self.lease = False
        self.emit("permission_revoked")

    def click(self, command_id, element_id, revision):
        def result(status, reason):
            self.emit("action_completed", command_id=command_id, status=status, reason=reason)
            return dict(status=status, reason=reason, revision=self.revision)
        if not self.lease or self.stopped:
            return result("failed", "not_authorized")
        if command_id in self.used:
            return result("failed", "duplicate_command")
        if len(self.used) >= 1024:
            return result("failed", "session_command_limit")
        self.used.add(command_id)
        if revision != self.revision:
            return result("failed", "refresh_required")
        target = self.elements.get(element_id)
        if not target or not target.enabled:
            return result("failed", "target_unavailable")
        # Only a synthetic workflow is implemented, not actual input.
        if target.id == "retry":
            self.update([Element("status", "text", "Connected", (10, 10, 150, 30))])
            if self.elements.get("status") and self.elements["status"].label == "Connected":
                return result("succeeded", "mock_state_verified")
        return result("unknown", "no_observed_effect")
