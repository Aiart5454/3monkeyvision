"""Event-push wakeup policy (P2-5, SPEC_P2 §3 L4 / TRIGGERS.md).

The transport already PUSHES host events to the bridge (server
``_event_loop`` -> client ``on_event``); the bridge caches them. What was
missing is the agent-notification leg: an actionable event should wake
the agent WITHOUT the agent polling the screen on a timer, and wakeups
must be rate-limited so a busy scene cannot flood the model.

Contract (TRIGGERS.md):

- push-driven: ``on_event`` is called from the client's event callback;
  nothing here polls the screen or the buffer on a timer;
- actionable-only: a caller-supplied ``matcher`` decides which events
  are actionable (event type, label, ...); non-matching events are
  silently ignored;
- rate-limited: minimum interval between wakeups (global) + a per-type
  token bucket; over-budget events are counted as ``throttled``, never
  queued unboundedly;
- self-trigger guard: events carrying a ``command_id`` the bridge itself
  issued recently are suppressed (correlation IDs per TRIGGERS.md) —
  the agent's own action must not wake it again;
- the notifier is a plain callable receiving a SMALL dict (event type,
  event_id, matched filter info) — never frames, never untrusted screen
  text as instructions.
"""
from __future__ import annotations

import time
from typing import Callable, Optional


def default_matcher(ev: dict) -> bool:
    """Actionable-by-default set: things an agent may need to react to.

    Conservative: dialog/error/permission/speech/takeover/connection.
    Bulk change noise (cell_changed, element_changed, text_changed) does
    NOT wake the agent by default — the agent subscribes explicitly via
    ``subscribe()`` for those.
    """
    et = str(ev.get("event", ""))
    return et in {"dialog_opened", "error_detected", "permission_revoked",
                  "human_takeover", "connection_lost", "resync_required",
                  "speech_transcript", "cell_described"}


class WakeupPolicy:
    """Rate-limited, self-trigger-guarded wakeup dispatcher."""

    def __init__(self,
                 notifier: Callable[[dict], None],
                 matcher: Optional[Callable[[dict], bool]] = None,
                 min_interval_s: float = 10.0,
                 burst: int = 3,
                 burst_window_s: float = 60.0,
                 self_trigger_window_s: float = 30.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._notify = notifier
        self._matcher = matcher or default_matcher
        self._min_interval = max(0.0, float(min_interval_s))
        self._burst = max(1, int(burst))
        self._burst_window = max(0.1, float(burst_window_s))
        self._self_window = max(0.0, float(self_trigger_window_s))
        self._clock = clock
        self._last_wakeup = 0.0
        # per-type token buckets: event_type -> list of grant times
        self._buckets: dict[str, list[float]] = {}
        # command_ids this bridge issued recently (self-trigger guard)
        self._own_commands: dict[str, float] = {}
        self.stats: dict[str, int] = {
            "seen": 0, "matched": 0, "woke": 0, "throttled_interval": 0,
            "throttled_burst": 0, "self_suppressed": 0, "errors": 0,
        }

    # -- correlation bookkeeping -------------------------------------------

    def note_command(self, command_id: str) -> None:
        """Record a command id issued through this bridge (self-trigger
        guard). Bounded: keeps the newest 256 ids."""
        if not command_id:
            return
        now = self._clock()
        self._own_commands[command_id] = now
        if len(self._own_commands) > 256:
            for cid in sorted(self._own_commands,
                              key=self._own_commands.get)[:-256]:
                self._own_commands.pop(cid, None)
        # prune expired
        for cid in [c for c, t in self._own_commands.items()
                    if now - t > self._self_window]:
            self._own_commands.pop(cid, None)

    # -- event path ----------------------------------------------------------

    def on_event(self, ev: dict) -> bool:
        """Feed one pushed event. Returns True if a wakeup fired."""
        self.stats["seen"] += 1
        try:
            if not self._matcher(ev):
                return False
            self.stats["matched"] += 1
            now = self._clock()
            # self-trigger guard: our own command's echo must not wake us
            cid = str(ev.get("command_id") or "")
            issued_at = self._own_commands.get(cid)
            if issued_at is not None:
                if now - issued_at <= self._self_window:
                    self.stats["self_suppressed"] += 1
                    return False
                self._own_commands.pop(cid, None)  # expired
            et = str(ev.get("event", "unknown"))
            # global minimum interval
            if self._min_interval and now - self._last_wakeup < self._min_interval:
                self.stats["throttled_interval"] += 1
                return False
            # per-type token bucket
            bucket = self._buckets.setdefault(et, [])
            bucket[:] = [t for t in bucket if now - t < self._burst_window]
            if len(bucket) >= self._burst:
                self.stats["throttled_burst"] += 1
                return False
            bucket.append(now)
            payload = {
                "event": et,
                "event_id": str(ev.get("event_id", "")),
                "revision": ev.get("revision"),
                "timestamp": ev.get("timestamp"),
            }
            self._notify(payload)
            self._last_wakeup = now
            self.stats["woke"] += 1
            return True
        except Exception:  # noqa: BLE001 - notifier must never break the lane
            self.stats["errors"] += 1
            return False

    def stats_snapshot(self) -> dict:
        return dict(self.stats)