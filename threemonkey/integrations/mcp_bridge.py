"""3monkey_vision MCP bridge (P0-6; spec §10).

Agent-side stdio MCP server. The bridge is a *client* of the host: every
action goes through an authenticated HostClient session (P0-5) — it is never
an input executor itself.

Rules encoded here (spec §10/§13):
- only supported tools, typed schemas, explicit machine error codes
- observe returns compact state, max 100 elements per call, paginated,
  filterable by role / label substring / display
- no stale control: revision travels with every target; expected_label is
  pre-checked locally AND sent to the host as expected_text verification
- nothing secret ever reaches stdout (stdio carries the protocol); all
  logging goes to stderr
- credentials come from env (THREEMONKEY_URL + THREEMONKEY_TOKEN or
  THREEMONKEY_PAIRING_CODE), never from CLI arguments

Run:  python -m threemonkey.integrations.mcp_bridge   (transport=stdio)
"""
from __future__ import annotations

import asyncio
import collections
import dataclasses
import json
import logging
import os
import sys
import time
from typing import Optional
from websockets.exceptions import WebSocketException

from ..protocol.commands import (
    Command, CommandStatus, Operation, VerifySpec,
)
from ..protocol.state import Element, StateSnapshot
from ..transport.client import ClientError, HostClient
from .wakeup import WakeupPolicy, default_matcher

log = logging.getLogger("threemonkey.mcp")

MAX_ELEMENTS_PER_CALL = 100
EVENT_BUFFER = 256

# Machine-readable error codes returned in {"ok": false, "error": {...}}.
ERR_NOT_CONNECTED = "not_connected"
ERR_AUTH_DENIED = "auth_denied"
ERR_SCOPE_DENIED = "scope_denied"
ERR_LEASE = "lease_unavailable"
ERR_LABEL_MISMATCH = "label_mismatch"
ERR_INVALID_TARGET = "invalid_target"
ERR_HOST_STOPPED = "host_stopped"
ERR_CANCELLED = "cancelled"
ERR_TIMEOUT = "timeout"
ERR_COMMAND_FAILED = "command_failed"
ERR_TRANSPORT = "transport_error"


def _err(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


def _ok(result: dict) -> dict:
    return {"ok": True, **result}


def _element_dict(e: Element) -> dict:
    return {"id": e.id, "role": e.role, "label": e.label,
            "x": e.bounds.x, "y": e.bounds.y,
            "width": e.bounds.width, "height": e.bounds.height,
            "confidence": e.confidence, "source": e.source,
            "uncertain": e.uncertain, "enabled": e.enabled,
            "visible": e.visible}


class Bridge:
    """Authenticated session + local caches. One bridge = one host."""

    def __init__(self, client: HostClient,
                 wakeup: "WakeupPolicy | None" = None) -> None:
        self.client = client
        self._snapshot: Optional[StateSnapshot] = None
        self._events: collections.deque = collections.deque(maxlen=EVENT_BUFFER)
        client.on_snapshot = self._on_snapshot
        # P2-5: push-driven wakeup leg. Events arrive WITHOUT the agent
        # polling; only the WakeupPolicy decides what wakes it, and it
        # rate-limits + suppresses self-triggers (TRIGGERS.md).
        self.wakeup = wakeup
        client.on_event = self._on_event
        self._subscriptions: dict[str, dict] = {}
        self._rev_pinned = False

    def _on_event(self, ev: dict) -> None:
        self._events.append(ev)
        if self.wakeup is not None:
            self.wakeup.on_event(ev)

    def _on_snapshot(self, snap: StateSnapshot) -> None:
        self._snapshot = snap

    @property
    def snapshot(self) -> Optional[StateSnapshot]:
        return self._snapshot

    # -- reads ------------------------------------------------------------------

    def observe(self, limit: int = 100, offset: int = 0,
                label_contains: str = "", role: str = "",
                display_id: str = "") -> dict:
        snap = self._snapshot
        if snap is None:
            return _err(ERR_NOT_CONNECTED, "no state snapshot yet; is the host observing?")
        limit = max(1, min(int(limit), MAX_ELEMENTS_PER_CALL))
        offset = max(0, int(offset))
        items = snap.elements
        if label_contains:
            needle = label_contains.lower()
            items = [e for e in items if needle in e.label.lower()]
        if role:
            items = [e for e in items if e.role == role]
        if display_id:
            items = [e for e in items if (e.display_id or "") == display_id]
        page = items[offset:offset + limit]
        return _ok({
            "revision": snap.revision,
            "active_window": snap.active_window,
            "total": len(items),
            "offset": offset,
            "next_offset": offset + limit if offset + limit < len(items) else None,
            "elements": [
                {"id": e.id, "role": e.role, "label": e.label,
                 "x": e.bounds.x, "y": e.bounds.y,
                 "width": e.bounds.width, "height": e.bounds.height,
                 "confidence": e.confidence, "source": e.source,
                 "uncertain": e.uncertain, "enabled": e.enabled,
                 "visible": e.visible}
                for e in page
            ],
        })

    def get_state(self) -> dict:
        snap = self._snapshot
        return _ok({
            "connected": self.client.session_id is not None,
            "session_id": self.client.session_id,
            "scopes": sorted(self.client.scopes),
            "host_url": self.client.url,
            "revision": snap.revision if snap else None,
            "elements_total": len(snap.elements) if snap else 0,
            "queued_events": len(self._events),
        })

    def poll_events(self, limit: int = 50, subscription_id: str = "") -> dict:
        limit = max(1, min(int(limit), EVENT_BUFFER))
        sub = None
        if subscription_id:
            sub = self._subscriptions.get(subscription_id)
            if sub is None:
                return _err(ERR_INVALID_TARGET, f"unknown subscription {subscription_id!r}")
        batch = [self._events.popleft() for _ in range(min(limit, len(self._events)))]
        if sub is not None:
            batch = [ev for ev in batch if self._event_matches(ev, sub)]
        return _ok({"events": batch, "remaining": len(self._events)})

    # -- commands -----------------------------------------------------------------

    def _find_element(self, element_id: str) -> Optional[Element]:
        snap = self._snapshot
        if snap is None or not element_id:
            return None
        return snap.elements_by_id().get(element_id)

    def _target(self, element_id: str, x: Optional[int], y: Optional[int],
                revision: Optional[int]) -> tuple[dict, Optional[dict]]:
        """Build a command target. Returns (target_dict, error_dict).

        No stale control (spec): revision is always carried; when omitted the
        freshest observed revision is used and the host still rejects anything
        stale at execution time.
        """
        # Caller pinned an explicit revision -> no auto-refresh retry in _run
        # (a stale pinned revision must fail, per the no-stale-control test).
        self._rev_pinned = revision is not None
        if element_id:
            snap = self._snapshot
            el = self._find_element(element_id)
            if snap is None or el is None:
                return {}, _err(ERR_INVALID_TARGET,
                                f"element {element_id!r} not in the current snapshot; "
                                "call observe first")
            rev = revision if revision is not None else snap.revision
            return {"element_id": el.id, "revision": rev}, None
        if x is None or y is None:
            return {}, _err(ERR_INVALID_TARGET, "provide element_id or both x and y")
        snap = self._snapshot
        if snap is None or not snap.displays:
            return {}, _err(ERR_INVALID_TARGET,
                            "no display info yet; call observe first")
        rev = revision if revision is not None else snap.revision
        # coordinate targets require the authorized display (protocol rule)
        return {"x": int(x), "y": int(y), "revision": rev,
                "display_id": snap.displays[0].id}, None

    def _check_label(self, element_id: str, expected_label: str) -> Optional[dict]:
        if not expected_label or not element_id:
            return None
        el = self._find_element(element_id)
        if el is not None and expected_label.lower() not in el.label.lower():
            return _err(ERR_LABEL_MISMATCH,
                        f"element label is {el.label!r}, expected {expected_label!r}; "
                        "refusing to act on a different control")
        return None

    async def _send(self, command: Command):
        """One raw send. Returns (CommandResult | None, error_dict | None)."""
        try:
            return await self.client.send_command(command), None
        except ClientError as exc:
            reason = str(exc)
            if "scope_denied" in reason:
                return None, _err(ERR_SCOPE_DENIED, reason)
            if "lease_unavailable" in reason:
                return None, _err(ERR_LEASE, reason)
            if "authentication denied" in reason:
                return None, _err(ERR_AUTH_DENIED, reason)
            if "timeout" in reason:
                return None, _err(ERR_TIMEOUT, reason)
            if "not connected" in reason or "connection_closed" in reason:
                return None, _err(ERR_NOT_CONNECTED, reason)
            return None, _err(ERR_TRANSPORT, reason)
        except WebSocketException as exc:
            # socket died mid-flight (close frames race with sends)
            return None, _err(ERR_NOT_CONNECTED, f"connection closed: {exc}")

    async def _refresh_command(self, command: Command) -> Optional[Command]:
        """Wait for a newer snapshot (<=1.5 s) and bump the target revision.

        Element targets must still exist in the new snapshot; coordinate
        targets keep their point. Returns None when a refresh is impossible.
        """
        target = command.target
        if target is None:
            return None
        old_rev = target.revision
        deadline = time.monotonic() + 1.5
        snap = self._snapshot
        while (snap is None or snap.revision <= old_rev) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            snap = self._snapshot
        if snap is None or snap.revision <= old_rev:
            return None
        if target.element_id is not None:
            if snap.elements_by_id().get(target.element_id) is None:
                return None
        return dataclasses.replace(
            command, target=dataclasses.replace(target, revision=snap.revision))

    async def _run(self, command: Command) -> dict:
        result, err = await self._send(command)
        # "No stale control": a newer observation tick invalidates the target
        # revision.  Refresh from the newest snapshot and retry (bounded).
        for _ in range(0 if self._rev_pinned else 3):
            if err is not None or result is None:
                break
            reason = result.reason or ""
            if result.status is not CommandStatus.FAILED or "refresh_required" not in reason:
                break
            refreshed = await self._refresh_command(command)
            if refreshed is None:
                break
            command = refreshed
            result, err = await self._send(command)
        if err is not None:
            return err
        if self.wakeup is not None and result.command_id:
            # P2-5 self-trigger guard (TRIGGERS.md): remember the id the
            # host assigned, so host events correlated with our own
            # command (action_completed, verify echoes) do not wake the
            # agent back up.
            self.wakeup.note_command(result.command_id)
        payload = {
            "command_id": result.command_id,
            "status": result.status.value,
            "reason": result.reason,
            "revision": result.revision,
            "verification": result.verification,
            "data": result.data,
        }
        if result.status is CommandStatus.SUCCEEDED:
            return _ok(payload)
        if result.status is CommandStatus.UNKNOWN:
            # Injection acknowledged; effect not observable by design.
            # Honest "done, unconfirmed": the payload carries verification.
            return _ok(payload)
        reason = result.reason or ""
        code = (ERR_HOST_STOPPED if "host_stopped" in reason
                else ERR_CANCELLED if result.status is CommandStatus.CANCELLED
                else ERR_COMMAND_FAILED)
        return {"ok": False, "error": {"code": code, "message": reason},
                "result": payload}

    async def ground(self, instruction: str = "", element_id: str = "",
                     deadline_ms: int = 120000) -> dict:
        """Florence-2 grounding lane: a precise box for a described UI
        element. element_id empty -> ground over the whole current frame;
        element_id set -> refine that observe element's bounds in place.
        Read-only: never injects input. The first call pays the lazy model
        load (generous deadline_ms); later calls are warm."""
        from ..protocol.commands import CommandTarget
        if not instruction.strip():
            return _err(ERR_INVALID_TARGET, "instruction is required")
        target = None
        if element_id:
            snap = self._snapshot
            target = CommandTarget(revision=snap.revision if snap else 0,
                                   element_id=element_id)
        command = Command(
            operation=Operation.GROUND,
            target=target,
            arguments={"instruction": instruction},
            deadline_ms=int(deadline_ms),
        )
        return await self._run(command)

    async def click(self, element_id: str = "", x: Optional[int] = None,
                    y: Optional[int] = None, revision: Optional[int] = None,
                    expected_label: str = "", button: str = "left",
                    deadline_ms: int = 3000, verify: str = "") -> dict:
        mismatch = self._check_label(element_id, expected_label)
        if mismatch:
            return mismatch
        target, err = self._target(element_id, x, y, revision)
        if err:
            return err
        from ..protocol.commands import CommandTarget
        args: dict = {"button": button}
        if expected_label:
            args["expected_text"] = expected_label  # host-side verification
        command = Command(
            operation=Operation.CLICK,
            target=CommandTarget(**target),
            arguments=args,
            deadline_ms=int(deadline_ms),
            verify=VerifySpec(verify) if verify else None,
        )
        return await self._run(command)

    async def type_text(self, text: str, element_id: str = "",
                        x: Optional[int] = None, y: Optional[int] = None,
                        revision: Optional[int] = None,
                        expected_label: str = "",
                        deadline_ms: int = 5000, verify: str = "") -> dict:
        if not text:
            return _err(ERR_INVALID_TARGET, "text must be non-empty")
        mismatch = self._check_label(element_id, expected_label)
        if mismatch:
            return mismatch
        if element_id or x is not None:
            target_dict, err = self._target(element_id, x, y, revision)
            if err:
                return err
            from ..protocol.commands import CommandTarget
            target = CommandTarget(**target_dict)
        else:
            target = None  # types into whatever has focus
        command = Command(
            operation=Operation.TYPE,
            target=target,
            arguments={"text": text},
            deadline_ms=int(deadline_ms),
            verify=VerifySpec(verify) if verify else None,
        )
        return await self._run(command)

    async def hotkey(self, keys: list[str], deadline_ms: int = 3000,
                     verify: str = "") -> dict:
        if not keys:
            return _err(ERR_INVALID_TARGET, "keys must be a non-empty list")
        command = Command(operation=Operation.HOTKEY,
                          arguments={"keys": [str(k) for k in keys]},
                          deadline_ms=int(deadline_ms),
                          verify=VerifySpec(verify) if verify else None)
        return await self._run(command)

    async def _simple(self, operation: Operation, **args) -> dict:
        return await self._run(Command(operation=operation, arguments=args))

    async def stop(self, reason: str = "mcp_stop") -> dict:
        return await self._simple(Operation.STOP, reason=reason)

    async def pause(self) -> dict:
        return await self._simple(Operation.PAUSE)

    async def resume(self) -> dict:
        return await self._simple(Operation.RESUME)

    # -- P1: extended surface (find / move / drag / scroll / ..., sequence) -------

    @staticmethod
    def _event_matches(ev: dict, flt: dict) -> bool:
        if flt.get("event_type") and str(ev.get("event", "")) != flt["event_type"]:
            return False
        needle = (flt.get("label_contains") or "").lower()
        if needle and needle not in json.dumps(ev, ensure_ascii=False).lower():
            return False
        return True

    def find(self, label_contains: str = "", role: str = "",
             display_id: str = "", exact: bool = False,
             limit: int = 20) -> dict:
        """Find elements in the latest snapshot (substring or exact label match)."""
        snap = self._snapshot
        if snap is None:
            return _err(ERR_NOT_CONNECTED, "no state snapshot yet; is the host observing?")
        limit = max(1, min(int(limit), MAX_ELEMENTS_PER_CALL))
        needle = label_contains.lower()
        matches = []
        for e in snap.elements:
            if role and e.role != role:
                continue
            if display_id and (e.display_id or "") != display_id:
                continue
            lab = (e.label or "").lower()
            if needle:
                if exact and lab != needle:
                    continue
                if not exact and needle not in lab:
                    continue
            matches.append(e)
        return _ok({"revision": snap.revision, "total": len(matches),
                    "elements": [_element_dict(e) for e in matches[:limit]]})

    async def move(self, element_id: str = "", x: Optional[int] = None,
                   y: Optional[int] = None, revision: Optional[int] = None,
                   expected_label: str = "", deadline_ms: int = 3000,
                   verify: str = "") -> dict:
        mismatch = self._check_label(element_id, expected_label)
        if mismatch:
            return mismatch
        target, err = self._target(element_id, x, y, revision)
        if err:
            return err
        from ..protocol.commands import CommandTarget
        command = Command(operation=Operation.MOVE, target=CommandTarget(**target),
                          deadline_ms=int(deadline_ms),
                          verify=VerifySpec(verify) if verify else None)
        return await self._run(command)

    async def drag(self, x2: int, y2: int, element_id: str = "",
                   x: Optional[int] = None, y: Optional[int] = None,
                   revision: Optional[int] = None, expected_label: str = "",
                   deadline_ms: int = 5000, verify: str = "") -> dict:
        mismatch = self._check_label(element_id, expected_label)
        if mismatch:
            return mismatch
        target, err = self._target(element_id, x, y, revision)
        if err:
            return err
        from ..protocol.commands import CommandTarget
        command = Command(operation=Operation.DRAG, target=CommandTarget(**target),
                          arguments={"x2": int(x2), "y2": int(y2)},
                          deadline_ms=int(deadline_ms),
                          verify=VerifySpec(verify) if verify else None)
        return await self._run(command)

    async def scroll(self, delta: int, element_id: str = "",
                     x: Optional[int] = None, y: Optional[int] = None,
                     revision: Optional[int] = None, expected_label: str = "",
                     deadline_ms: int = 3000, verify: str = "") -> dict:
        if not isinstance(delta, int) or delta == 0:
            return _err(ERR_INVALID_TARGET, "delta must be a non-zero int")
        mismatch = self._check_label(element_id, expected_label)
        if mismatch:
            return mismatch
        target, err = self._target(element_id, x, y, revision)
        if err:
            return err
        from ..protocol.commands import CommandTarget
        command = Command(operation=Operation.SCROLL, target=CommandTarget(**target),
                          arguments={"delta": int(delta)},
                          deadline_ms=int(deadline_ms),
                          verify=VerifySpec(verify) if verify else None)
        return await self._run(command)

    async def right_click(self, element_id: str = "", x: Optional[int] = None,
                          y: Optional[int] = None, revision: Optional[int] = None,
                          expected_label: str = "", deadline_ms: int = 3000,
                          verify: str = "") -> dict:
        return await self.click(element_id=element_id, x=x, y=y, revision=revision,
                                expected_label=expected_label, button="right",
                                deadline_ms=deadline_ms, verify=verify)

    async def double_click(self, element_id: str = "", x: Optional[int] = None,
                           y: Optional[int] = None, revision: Optional[int] = None,
                           expected_label: str = "", deadline_ms: int = 3000,
                           verify: str = "") -> dict:
        """Two clicks in ONE host command (clicks=2): the second press lands
        right after the first, not after a full verification wait."""
        mismatch = self._check_label(element_id, expected_label)
        if mismatch:
            return mismatch
        target, err = self._target(element_id, x, y, revision)
        if err:
            return err
        from ..protocol.commands import CommandTarget
        command = Command(operation=Operation.CLICK, target=CommandTarget(**target),
                          arguments={"button": "left", "clicks": 2},
                          deadline_ms=int(deadline_ms),
                          verify=VerifySpec(verify) if verify else None)
        return await self._run(command)

    async def wait_until(self, label_contains: str = "", role: str = "",
                         display_id: str = "", absent: bool = False,
                         timeout_ms: int = 5000) -> dict:
        """Poll the snapshot until a matching element appears (or disappears
        with absent=True) or the timeout expires."""
        deadline = time.monotonic() + max(100, int(timeout_ms)) / 1000.0
        while True:
            snap = self._snapshot
            hit = None
            if snap is not None:
                for e in snap.elements:
                    if role and e.role != role:
                        continue
                    if display_id and (e.display_id or "") != display_id:
                        continue
                    if label_contains and label_contains.lower() not in (e.label or "").lower():
                        continue
                    hit = e
                    break
            present = hit is not None
            if present != bool(absent):
                return _ok({"matched": present,
                            "revision": snap.revision if snap is not None else None,
                            "element": _element_dict(hit) if present else None})
            if time.monotonic() >= deadline:
                return {"ok": False, "error": {"code": "timeout",
                        "message": f"wait_until: condition not met within {timeout_ms} ms"}}
            await asyncio.sleep(0.2)

    async def watch(self, event_type: str = "", label_contains: str = "",
                    timeout_ms: int = 5000) -> dict:
        """Wait for a matching host event (event_type / substring of the
        event JSON) and consume it from the event buffer."""
        deadline = time.monotonic() + max(100, int(timeout_ms)) / 1000.0
        flt = {"event_type": event_type, "label_contains": label_contains}
        while True:
            for i, ev in enumerate(list(self._events)):
                if self._event_matches(ev, flt):
                    try:
                        del self._events[i]
                    except Exception:
                        pass
                    return _ok({"event": ev})
            if time.monotonic() >= deadline:
                return {"ok": False, "error": {"code": "timeout",
                        "message": f"watch: no matching event within {timeout_ms} ms"}}
            await asyncio.sleep(0.15)

    def subscribe(self, event_type: str = "", label_contains: str = "",
                  max_notifications: int = 50, ttl_s: float = 300.0) -> dict:
        """Register an event subscription: poll_events(subscription_id=...)
        then returns only events matching this filter (bounded local rule)."""
        if len(self._subscriptions) >= 16:
            return _err(ERR_INVALID_TARGET, "too many subscriptions (max 16)")
        sid = f"sub_{len(self._subscriptions) + 1}_{int(time.time() * 1000) % 100000}"
        self._subscriptions[sid] = {
            "event_type": event_type, "label_contains": label_contains,
            "max_notifications": int(max_notifications),
            "expires_at": time.monotonic() + float(ttl_s),
        }
        return _ok({"subscription_id": sid, "event_type": event_type,
                    "label_contains": label_contains, "ttl_s": ttl_s})

    def unsubscribe(self, subscription_id: str) -> dict:
        if subscription_id not in self._subscriptions:
            return _err(ERR_INVALID_TARGET, f"unknown subscription {subscription_id!r}")
        del self._subscriptions[subscription_id]
        return _ok({"removed": True})

    async def verify(self, element_id: str = "", x: Optional[int] = None,
                     y: Optional[int] = None, revision: Optional[int] = None,
                     expected_text: str = "", condition: str = "",
                     deadline_ms: int = 3000) -> dict:
        """Verification-only command: no input is injected; the host checks the
        condition (default expected_text when expected_text is given)."""
        target, err = self._target(element_id, x, y, revision)
        if err:
            return err
        from ..protocol.commands import CommandTarget
        args: dict = {}
        if expected_text:
            args["expected_text"] = expected_text
        cond = condition or ("expected_text" if expected_text else "target_related")
        command = Command(operation=Operation.VERIFY, target=CommandTarget(**target),
                          arguments=args, deadline_ms=int(deadline_ms),
                          verify=VerifySpec(condition=cond))
        return await self._run(command)

    async def execute_sequence(self, steps: list[dict]) -> dict:
        """Run a bounded sequence (<= 16) of bridge operations in order,
        stopping at the first failure."""
        from ..protocol.commands import MAX_SEQUENCE_STEPS
        if not isinstance(steps, list) or not steps:
            return _err(ERR_INVALID_TARGET, "steps must be a non-empty list")
        if len(steps) > MAX_SEQUENCE_STEPS:
            return _err(ERR_INVALID_TARGET, f"sequence exceeds {MAX_SEQUENCE_STEPS} steps")
        handlers = {
            "click": self.click, "double_click": self.double_click,
            "right_click": self.right_click, "move": self.move,
            "drag": self.drag, "scroll": self.scroll,
            "type_text": self.type_text, "hotkey": self.hotkey,
            "wait_until": self.wait_until, "watch": self.watch,
            "verify": self.verify, "pause": self.pause, "resume": self.resume,
        }
        results = []
        for i, step in enumerate(steps):
            if not isinstance(step, dict) or "operation" not in step:
                return _err(ERR_INVALID_TARGET, f"step {i}: missing 'operation'")
            op = str(step["operation"])
            fn = handlers.get(op)
            if fn is None:
                return _err(ERR_INVALID_TARGET, f"step {i}: unsupported operation {op!r}")
            args = {k: v for k, v in step.items() if k != "operation"}
            try:
                r = await fn(**args)
            except TypeError as exc:
                return _err(ERR_INVALID_TARGET, f"step {i}: bad arguments: {exc}")
            results.append({"index": i, "operation": op, "ok": bool(r.get("ok")), "result": r})
            if not r.get("ok"):
                return {"ok": False,
                        "error": r.get("error", {"code": ERR_COMMAND_FAILED,
                                                 "message": "step failed"}),
                        "failed_step": i, "results": results}
        return _ok({"results": results, "completed": len(results)})

    async def close(self) -> None:
        await self.client.close()


# -- MCP wiring -------------------------------------------------------------------

def build_mcp_server(bridge: Bridge):
    """Register the supported tools on a FastMCP server (official SDK, pinned)."""
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("3monkey_vision")

    @mcp.tool()
    async def observe(limit: int = 100, offset: int = 0,
                      label_contains: str = "", role: str = "",
                      display_id: str = "") -> dict:
        """Compact UI state: elements with ids, roles, labels, bounds.
        Max 100 per call; paginate with next_offset. Filters: role,
        label_contains (substring), display_id."""
        return bridge.observe(limit=limit, offset=offset,
                              label_contains=label_contains, role=role,
                              display_id=display_id)

    @mcp.tool()
    async def get_state() -> dict:
        """Connection status: session, scopes, current revision, event backlog."""
        return bridge.get_state()

    @mcp.tool()
    async def ground(instruction: str, element_id: str = "",
                     deadline_ms: int = 120000) -> dict:
        """Locate a UI element by description with the Florence-2 grounding
        model (grounding-v4): returns a precise bounding box in screen pixels
        (x, y, width, height) plus the normalized raw_box. element_id empty
        -> ground over the whole current frame; element_id set -> refine that
        observe element's bounds in place. Read-only, never injects input.
        First call loads the model lazily (may take a while); set a generous
        deadline_ms for it."""
        return await bridge.ground(instruction=instruction,
                                   element_id=element_id,
                                   deadline_ms=deadline_ms)

    @mcp.tool()
    async def poll_events(limit: int = 50) -> dict:
        """Drain buffered host events (element added/removed/changed)."""
        return bridge.poll_events(limit=limit)

    @mcp.tool()
    async def click(element_id: str = "", x: int | None = None,
                    y: int | None = None, revision: int | None = None,
                    expected_label: str = "", button: str = "left",
                    deadline_ms: int = 3000, verify: str = "") -> dict:
        """Click an element (by observe id) or coordinates. revision guards
        against stale state; expected_label refuses to click a control whose
        label changed. verify: host confirmation condition (target_appeared,
        target_disappeared, text_changed, expected_text, cursor_reached,
        region_changed, scene_changed, state_changed; window_changed skips
        confirmation). Errors carry machine codes (lease_unavailable,
        scope_denied, label_mismatch, cancelled, ...)."""
        return await bridge.click(element_id=element_id, x=x, y=y,
                                  revision=revision, expected_label=expected_label,
                                  button=button, deadline_ms=deadline_ms,
                                  verify=verify)

    @mcp.tool()
    async def type_text(text: str, element_id: str = "", x: int | None = None,
                        y: int | None = None, revision: int | None = None,
                        expected_label: str = "", deadline_ms: int = 5000,
                        verify: str = "") -> dict:
        """Type text; with element_id/coordinates the target is focused first.
        verify: see click()."""
        return await bridge.type_text(text=text, element_id=element_id, x=x, y=y,
                                      revision=revision,
                                      expected_label=expected_label,
                                      deadline_ms=deadline_ms, verify=verify)

    @mcp.tool()
    async def hotkey(keys: list[str], deadline_ms: int = 3000,
                     verify: str = "") -> dict:
        """Press a key combination, e.g. ["ctrl", "s"]. verify: see click()."""
        return await bridge.hotkey(keys=keys, deadline_ms=deadline_ms,
                                   verify=verify)

    @mcp.tool()
    async def stop(reason: str = "mcp_stop") -> dict:
        """Emergency stop: revokes control, halts input. Works even without
        the control scope (kill switch)."""
        return await bridge.stop(reason=reason)

    @mcp.tool()
    async def pause() -> dict:
        """Pause input injection (host keeps observing)."""
        return await bridge.pause()

    @mcp.tool()
    async def resume() -> dict:
        """Resume input injection after pause."""
        return await bridge.resume()

    @mcp.tool()
    async def find(label_contains: str = "", role: str = "",
                   display_id: str = "", exact: bool = False,
                   limit: int = 20) -> dict:
        """Find elements in the current snapshot (substring label match, or
        exact=True). Returns up to limit elements with ids/bounds."""
        return bridge.find(label_contains=label_contains, role=role,
                           display_id=display_id, exact=exact, limit=limit)

    @mcp.tool()
    async def move(element_id: str = "", x: int | None = None,
                   y: int | None = None, revision: int | None = None,
                   expected_label: str = "", deadline_ms: int = 3000,
                   verify: str = "") -> dict:
        """Move the pointer to an element or coordinates (no click)."""
        return await bridge.move(element_id=element_id, x=x, y=y,
                                 revision=revision, expected_label=expected_label,
                                 deadline_ms=deadline_ms, verify=verify)

    @mcp.tool()
    async def drag(x2: int, y2: int, element_id: str = "",
                   x: int | None = None, y: int | None = None,
                   revision: int | None = None, expected_label: str = "",
                   deadline_ms: int = 5000, verify: str = "") -> dict:
        """Press and drag from an element/point to (x2, y2)."""
        return await bridge.drag(x2=x2, y2=y2, element_id=element_id, x=x, y=y,
                                 revision=revision, expected_label=expected_label,
                                 deadline_ms=deadline_ms, verify=verify)

    @mcp.tool()
    async def scroll(delta: int, element_id: str = "",
                     x: int | None = None, y: int | None = None,
                     revision: int | None = None, expected_label: str = "",
                     deadline_ms: int = 3000, verify: str = "") -> dict:
        """Scroll the wheel at an element/point: delta in steps (positive up)."""
        return await bridge.scroll(delta=delta, element_id=element_id, x=x, y=y,
                                   revision=revision, expected_label=expected_label,
                                   deadline_ms=deadline_ms, verify=verify)

    @mcp.tool()
    async def right_click(element_id: str = "", x: int | None = None,
                          y: int | None = None, revision: int | None = None,
                          expected_label: str = "", deadline_ms: int = 3000,
                          verify: str = "") -> dict:
        """Right-button click on an element or coordinates."""
        return await bridge.right_click(element_id=element_id, x=x, y=y,
                                        revision=revision,
                                        expected_label=expected_label,
                                        deadline_ms=deadline_ms, verify=verify)

    @mcp.tool()
    async def double_click(element_id: str = "", x: int | None = None,
                           y: int | None = None, revision: int | None = None,
                           expected_label: str = "", deadline_ms: int = 3000,
                           verify: str = "") -> dict:
        """Double-click on an element or coordinates."""
        return await bridge.double_click(element_id=element_id, x=x, y=y,
                                         revision=revision,
                                         expected_label=expected_label,
                                         deadline_ms=deadline_ms, verify=verify)

    @mcp.tool()
    async def wait_until(label_contains: str = "", role: str = "",
                         display_id: str = "", absent: bool = False,
                         timeout_ms: int = 5000) -> dict:
        """Block until an element matching the filter appears in the state
        (absent=True: until it disappears) or the timeout expires."""
        return await bridge.wait_until(label_contains=label_contains, role=role,
                                       display_id=display_id, absent=absent,
                                       timeout_ms=timeout_ms)

    @mcp.tool()
    async def watch(event_type: str = "", label_contains: str = "",
                    timeout_ms: int = 5000) -> dict:
        """Block until a host event (e.g. element_changed, text_changed,
        window_opened) matching the optional filter arrives."""
        return await bridge.watch(event_type=event_type, label_contains=label_contains,
                                  timeout_ms=timeout_ms)

    @mcp.tool()
    async def subscribe(event_type: str = "", label_contains: str = "",
                        max_notifications: int = 50, ttl_s: float = 300.0) -> dict:
        """Register an event subscription; poll_events(subscription_id=...)
        then returns only matching events."""
        return bridge.subscribe(event_type=event_type, label_contains=label_contains,
                                max_notifications=max_notifications, ttl_s=ttl_s)

    @mcp.tool()
    async def unsubscribe(subscription_id: str) -> dict:
        """Drop an event subscription."""
        return bridge.unsubscribe(subscription_id=subscription_id)

    @mcp.tool()
    async def verify(element_id: str = "", x: int | None = None,
                     y: int | None = None, revision: int | None = None,
                     expected_text: str = "", condition: str = "",
                     deadline_ms: int = 3000) -> dict:
        """Verify state on the host without injecting input: expected_text
        substring, target_appeared, target_disappeared, ..."""
        return await bridge.verify(element_id=element_id, x=x, y=y,
                                   revision=revision, expected_text=expected_text,
                                   condition=condition, deadline_ms=deadline_ms)

    @mcp.tool()
    async def execute_sequence(steps: list[dict]) -> dict:
        """Run a bounded (<=16) sequence of operations in order, stopping on
        the first failure. Each step: {"operation": "click"|"type_text"|"hotkey"
        |"move"|..., ...its args}."""
        return await bridge.execute_sequence(steps=steps)

    @mcp.tool()
    async def wakeup_stats() -> dict:
        """P2-5: event-push wakeup counters (seen/matched/woke/throttled/
        self_suppressed). Wakeups are rate-limited; the agent is never
        woken by its own command echoes."""
        if bridge.wakeup is None:
            return _ok({"enabled": False})
        return _ok({"enabled": True, **bridge.wakeup.stats_snapshot()})

    return mcp


def _client_from_env() -> HostClient:
    url = os.environ.get("THREEMONKEY_URL", "")
    token = os.environ.get("THREEMONKEY_TOKEN", "")
    code = os.environ.get("THREEMONKEY_PAIRING_CODE", "")
    if not url:
        raise SystemExit(
            "THREEMONKEY_URL is required (ws://127.0.0.1:PORT or wss://host:PORT)")
    if bool(token) == bool(code):
        raise SystemExit(
            "provide exactly one credential: THREEMONKEY_TOKEN or "
            "THREEMONKEY_PAIRING_CODE (never in CLI arguments)")
    kwargs: dict = {}
    if token:
        kwargs["token"] = token
    else:
        kwargs["pairing_code"] = code
    cafile = os.environ.get("THREEMONKEY_CAFILE", "")
    pin = os.environ.get("THREEMONKEY_PIN_SHA256", "")
    if cafile:
        kwargs["cafile"] = cafile
    if pin:
        kwargs["pin_sha256"] = pin
    return HostClient(url, **kwargs)  # raises ClientError on bad URL/trust


def _wakeup_from_env() -> Optional[WakeupPolicy]:
    """P2-5: build the wakeup policy when THREEMONKEY_WAKEUP=1.

    Notifier: one JSON line per wakeup on stderr (the MCP stdout carries
    the protocol — logs never touch it). An orchestrator (Hermes cron /
    supervisor) tails stderr and decides whether to wake the model; the
    policy itself never calls out. min-interval/burst come from env so
    wakeups are rate-limited by configuration, not by hope.
    """
    if os.environ.get("THREEMONKEY_WAKEUP", "").strip() != "1":
        return None

    def _notify(payload: dict) -> None:
        log.warning("WAKEUP %s", json.dumps(payload, ensure_ascii=False))

    def _env_f(name: str, default: float) -> float:
        try:
            return float(os.environ.get(name, "") or default)
        except ValueError:
            return default

    return WakeupPolicy(
        _notify,
        min_interval_s=_env_f("THREEMONKEY_WAKEUP_MIN_INTERVAL_S", 10.0),
        burst=int(_env_f("THREEMONKEY_WAKEUP_BURST", 3)),
        burst_window_s=_env_f("THREEMONKEY_WAKEUP_BURST_WINDOW_S", 60.0),
    )


def main(argv: Optional[list[str]] = None) -> int:
    # stdio carries the MCP protocol: every log line goes to stderr.
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    client = _client_from_env()
    bridge = Bridge(client, wakeup=_wakeup_from_env())

    async def _run() -> None:
        await client.connect()
        # The host pushes its first state snapshot right after the handshake;
        # give it a moment so the first tool call (observe/click/move) already
        # sees displays and elements instead of racing the snapshot.
        deadline = time.monotonic() + 3.0
        while bridge.snapshot is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        try:
            mcp = build_mcp_server(bridge)
            await mcp.run_stdio_async()
        finally:
            await bridge.close()

    try:
        asyncio.run(_run())
    except ClientError as exc:
        log.error("host connection failed: %s", exc)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())