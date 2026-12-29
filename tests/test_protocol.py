"""Schema validation tests (PROTOCOL.md contracts)."""
import unittest

from threemonkey.protocol import (
    Bounds,
    Command,
    CommandTarget,
    Element,
    Envelope,
    EventType,
    MAX_SEQUENCE_STEPS,
    MessageType,
    Operation,
    ProtocolError,
    StateDelta,
    StateSnapshot,
)


def elem(id="e1", **kw):
    return Element(id=id, role="button", label="OK", bounds=Bounds(0, 0, 80, 24), **kw)


class EnvelopeTests(unittest.TestCase):
    def base(self, **over):
        d = dict(version="0.1", type="event", message_id="m1", device_id="d1",
                 session_id="s1", timestamp=1.0, sequence=3, payload={})
        d.update(over)
        return d

    def test_roundtrip(self):
        env = Envelope.from_dict(self.base())
        self.assertEqual(env.to_dict(), self.base())

    def test_missing_key(self):
        raw = self.base()
        del raw["sequence"]
        with self.assertRaises(ProtocolError):
            Envelope.from_dict(raw)

    def test_unknown_key(self):
        with self.assertRaises(ProtocolError):
            Envelope.from_dict(self.base(extra=1))

    def test_bad_type(self):
        with self.assertRaises(ProtocolError):
            Envelope.from_dict(self.base(type="nonsense"))

    def test_negative_sequence(self):
        with self.assertRaises(ProtocolError):
            Envelope.new(MessageType.HEARTBEAT, device_id="d", session_id="s", sequence=-1)

    def test_all_types_exist(self):
        # P0-5 extended the contract with AUTH and ERROR (7 -> 9).
        self.assertEqual(len(MessageType), 9)
        for name in ("COMMAND", "COMMAND_RESULT", "STATE_SNAPSHOT", "EVENT",
                     "RESYNC", "HEARTBEAT", "AUTH", "ERROR"):
            self.assertTrue(hasattr(MessageType, name), name)


class ElementTests(unittest.TestCase):
    def test_rejects_value_field(self):
        raw = elem().to_dict()
        raw["value"] = "***"
        with self.assertRaises(ProtocolError):
            Element.from_dict(raw)

    def test_confidence_range(self):
        with self.assertRaises(ProtocolError):
            elem(confidence=1.5)

    def test_bounds_positive(self):
        with self.assertRaises(ProtocolError):
            Bounds(0, 0, 0, 10)

    def test_roundtrip(self):
        e = elem(source="ocr", confidence=0.8)
        self.assertEqual(Element.from_dict(e.to_dict()), e)


class SnapshotTests(unittest.TestCase):
    def test_duplicate_ids(self):
        with self.assertRaises(ProtocolError):
            StateSnapshot(revision=1, displays=(), active_window=None,
                          elements=(elem("a"), elem("a")), capture_timestamp=0.0)

    def test_delta_validation(self):
        with self.assertRaises(ProtocolError):
            StateDelta(base_revision=2, revision=2)  # not strictly increasing
        with self.assertRaises(ProtocolError):
            StateDelta(base_revision=1, revision=2,
                       added=(elem("x"),), updated=(elem("x"),))  # overlap


class CommandTests(unittest.TestCase):
    def test_no_shell_operation(self):
        with self.assertRaises(ValueError):
            Operation("shell")
        self.assertNotIn("shell", {o.value for o in Operation})

    def test_target_xor(self):
        with self.assertRaises(ProtocolError):
            CommandTarget(revision=1)  # neither
        with self.assertRaises(ProtocolError):
            CommandTarget(revision=1, element_id="e", x=1, y=2)  # both
        with self.assertRaises(ProtocolError):
            CommandTarget(revision=1, x=1, y=2)  # coords without display

    def test_click_requires_target(self):
        with self.assertRaises(ProtocolError):
            Command(operation=Operation.CLICK)

    def test_type_requires_text(self):
        with self.assertRaises(ProtocolError):
            Command(operation=Operation.TYPE, arguments={})

    def test_sequence_bound(self):
        steps = [{"operation": "observe"}] * (MAX_SEQUENCE_STEPS + 1)
        with self.assertRaises(ProtocolError):
            Command(operation=Operation.EXECUTE_SEQUENCE, arguments={"steps": steps})

    def test_sequence_unknown_step(self):
        with self.assertRaises(ProtocolError):
            Command(operation=Operation.EXECUTE_SEQUENCE,
                    arguments={"steps": [{"operation": "rm_rf"}]})

    def test_full_coverage(self):
        expected = {"observe", "find", "ground", "click", "move", "drag", "scroll",
                    "type", "hotkey", "wait_until", "watch", "execute_sequence",
                    "verify", "pause", "resume", "stop", "open_viewer", "takeover",
                    "get_history"}
        self.assertEqual({o.value for o in Operation}, expected)


class EventTests(unittest.TestCase):
    def test_full_coverage(self):
        expected = {"window_opened", "window_closed", "focus_changed", "element_added",
                    "element_removed", "element_changed", "cell_changed", "text_changed",
                    "loading_started", "loading_finished", "dialog_opened",
                    "error_detected", "action_completed", "permission_revoked",
                    "human_takeover", "connection_lost", "resync_required",
                    "speech_detected", "speech_transcript", "cell_described"}
        self.assertEqual({e.value for e in EventType}, expected)

    def test_make(self):
        from threemonkey.protocol import Event
        ev = Event.make(EventType.DIALOG_OPENED, revision=5)
        self.assertEqual(ev.revision, 5)
        self.assertTrue(ev.event_id)


if __name__ == "__main__":
    unittest.main()