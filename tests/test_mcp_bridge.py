"""P0-6 MCP bridge gate (MASTER_SPEC_v2 §10/§17): the bridge is an
authenticated HostClient consumer — compact paginated observe, typed
command tools with machine error codes, no stale control, label guards,
kill switch on any session, MCP tool registration, stderr-only logging.
Real transport on loopback, mocked capture/motor — no GUI, no frames near
an LLM."""
from __future__ import annotations

import unittest

from threemonkey.host.config import HostConfig
from threemonkey.host.mocks import FakeIndicator, MockCapture, MockMotor
from threemonkey.host.runtime import HostRuntime
from threemonkey.integrations import mcp_bridge
from threemonkey.integrations.mcp_bridge import (
    Bridge, build_mcp_server,
)
from threemonkey.transport.auth import Scope, TokenStore
from threemonkey.transport.client import ClientError, HostClient
from threemonkey.transport.server import TransportConfig, TransportServer


def full_rev(bridge) -> int:
    return bridge.observe()["revision"]


def frame_multi(rects, w=640, h=360):
    import numpy as np
    img = np.zeros((h, w, 3), dtype=np.uint8)
    for x, y, rw, rh in rects:
        img[y:y + rh, x:x + rw] = (200, 200, 200)
    return img


class BridgeGateTests(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0
        self.motor = MockMotor()
        self.runtime = HostRuntime(
            cfg, capture=MockCapture([frame_multi(
                [(50, 50, 60, 30), (300, 100, 80, 40), (120, 250, 100, 50)])]),
            motor=self.motor, indicator=FakeIndicator(),
        )
        self.tokens = TokenStore()
        self.server = TransportServer(
            self.runtime, tokens=self.tokens,
            config=TransportConfig(port=0, state_push_interval=0.05,
                                   event_poll_interval=0.05),
        )
        await self.server.start()
        self.url = f"ws://127.0.0.1:{self.server.port}"
        self.bridges: list[Bridge] = []

    async def asyncTearDown(self):
        for bridge in self.bridges:
            await bridge.close()
        await self.server.stop()
        self.runtime.stop()

    def issue_token(self, scopes=(Scope.OBSERVE.value, Scope.CONTROL.value)):
        token, _ = self.tokens.issue(list(scopes), ttl_seconds=300.0)
        return token

    async def connect_bridge(self, scopes=(Scope.OBSERVE.value, Scope.CONTROL.value)):
        token = self.issue_token(scopes)
        client = HostClient(self.url, token=token)
        bridge = Bridge(client)
        self.bridges.append(bridge)
        await client.connect()
        self.runtime.start()
        got = await self._wait(lambda: bridge.snapshot is not None
                               and bridge.snapshot.elements, timeout=60.0)
        self.assertTrue(got, "no snapshot reached the bridge")
        return bridge

    @staticmethod
    async def _wait(predicate, timeout=6.0, interval=0.02):
        import asyncio
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(interval)
        return predicate()

    def clicks(self):
        return [c for c in self.motor.calls if c[0] == "click"]

    # -- observe --------------------------------------------------------------------

    async def test_observe_compact_paginated_filtered(self):
        bridge = await self.connect_bridge()
        full = bridge.observe()
        self.assertTrue(full["ok"])
        total = full["total"]
        self.assertEqual(total, 3, "mock scene must expose three elements")
        page = bridge.observe(limit=2)
        self.assertEqual(len(page["elements"]), 2)
        self.assertEqual(page["next_offset"], 2)
        page2 = bridge.observe(limit=2, offset=2)
        self.assertEqual(len(page2["elements"]), 1)
        self.assertIsNone(page2["next_offset"])
        for el in page["elements"]:
            self.assertLessEqual(set(el), {
                "id", "role", "label", "x", "y", "width", "height",
                "confidence", "source", "uncertain", "enabled", "visible"})
        # cap: 100 max per call even if more exist
        many = bridge.observe(limit=10_000)
        self.assertLessEqual(len(many["elements"]), 100)
        # role filter
        by_role = bridge.observe(role="ui_element")
        self.assertEqual(by_role["total"], 3)
        bogus = bridge.observe(role="definitely_not_a_role")
        self.assertEqual(bogus["total"], 0)
        self.assertEqual(bogus["elements"], [])
        # label filter (substring); mock labels are empty → non-empty
        # needle must not match
        none_label = bridge.observe(label_contains="ui")
        self.assertEqual(none_label["total"], 0)

    async def test_observe_without_snapshot_is_explicit(self):
        token = self.issue_token()
        client = HostClient(self.url, token=token)
        bridge = Bridge(client)
        self.bridges.append(bridge)
        await client.connect()
        res = bridge.observe()
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], mcp_bridge.ERR_NOT_CONNECTED)

    # -- commands -------------------------------------------------------------------

    async def test_click_by_element_id_injects(self):
        bridge = await self.connect_bridge()
        target = bridge.observe()["elements"][0]
        # target_appeared: element still in scene right after the click
        res = await bridge.click(element_id=target["id"],
                                 verify="target_appeared")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "succeeded", res)
        self.assertTrue(await self._wait(lambda: bool(self.clicks())),
                        "motor never received the click")

    async def test_click_unconfirmed_reports_cancelled(self):
        bridge = await self.connect_bridge()
        target = bridge.observe()["elements"][0]
        # static mock scene: the default target_related confirmation can
        # never fire — the bridge must report it honestly, not as success
        res = await bridge.click(element_id=target["id"], deadline_ms=200)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], mcp_bridge.ERR_CANCELLED)
        self.assertTrue(await self._wait(lambda: bool(self.clicks())),
                        "injection itself happened before verification")

    async def test_click_unknown_element_invalid_target(self):
        bridge = await self.connect_bridge()
        res = await bridge.click(element_id="no_such_element")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], mcp_bridge.ERR_INVALID_TARGET)

    async def test_click_stale_revision_rejected(self):
        bridge = await self.connect_bridge()
        target = bridge.observe()["elements"][0]
        stale = max(0, full_rev(bridge) - 50)
        res = await bridge.click(element_id=target["id"], revision=stale)
        self.assertFalse(res["ok"])
        self.assertEqual(self.clicks(), [], "stale revision must not inject")

    async def test_expected_label_guard_blocks_mismatch(self):
        bridge = await self.connect_bridge()
        target = bridge.observe()["elements"][0]
        res = await bridge.click(element_id=target["id"],
                                 expected_label="zzz definitely not this")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], mcp_bridge.ERR_LABEL_MISMATCH)
        self.assertEqual(self.clicks(), [])
        # matching label passes the guard (host verifies target_appeared)
        ok = await bridge.click(element_id=target["id"],
                                expected_label=target["label"],
                                verify="target_appeared")
        self.assertTrue(ok["ok"], ok)

    async def test_observe_only_token_cannot_inject(self):
        bridge = await self.connect_bridge(scopes=(Scope.OBSERVE.value,))
        target = bridge.observe()["elements"][0]
        res = await bridge.click(element_id=target["id"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], mcp_bridge.ERR_SCOPE_DENIED)
        self.assertEqual(self.clicks(), [])

    async def test_stop_works_on_observe_only_session(self):
        bridge = await self.connect_bridge(scopes=(Scope.OBSERVE.value,))
        res = await bridge.stop(reason="gate_kill_switch")
        self.assertTrue(res["ok"], res)
        self.assertTrue(self.runtime.policy.stopped)

    async def test_type_and_hotkey_and_pause_resume(self):
        bridge = await self.connect_bridge()
        # window_changed is an unverifiable condition: injection acknowledged,
        # effect not observable → UNKNOWN → honest ok with verification payload
        res = await bridge.type_text(text="hello", verify="window_changed")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "unknown", res)
        res = await bridge.hotkey(keys=["ctrl", "s"], verify="window_changed")
        self.assertTrue(res["ok"], res)
        res = await bridge.pause()
        self.assertTrue(res["ok"], res)
        res = await bridge.resume()
        self.assertTrue(res["ok"], res)
        # empty text is refused locally, never sent
        res = await bridge.type_text(text="")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], mcp_bridge.ERR_INVALID_TARGET)

    async def test_extended_tools_find_move_drag_scroll_clicks(self):
        bridge = await self.connect_bridge()
        el = bridge.snapshot.elements[0]
        res = bridge.find(label_contains="", limit=5)
        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(res["total"], 1)
        self.assertTrue({"id", "label", "x", "y"} <= set(res["elements"][0]))
        r = await bridge.move(element_id=el.id, verify="window_changed")
        self.assertTrue(r["ok"], r)
        r = await bridge.drag(x2=10, y2=10, element_id=el.id, verify="window_changed")
        self.assertTrue(r["ok"], r)
        r = await bridge.scroll(delta=3, element_id=el.id, verify="window_changed")
        self.assertTrue(r["ok"], r)
        r = await bridge.right_click(element_id=el.id, verify="window_changed")
        self.assertTrue(r["ok"], r)
        r = await bridge.double_click(element_id=el.id, verify="window_changed")
        self.assertTrue(r["ok"], r)
        kinds = [c[0] for c in self.motor.calls]
        self.assertIn("move", kinds)
        self.assertIn("drag", kinds)
        self.assertIn("scroll", kinds)
        # right_click = 1 click(button=right); double_click = 2 clicks in ONE command
        self.assertEqual(kinds.count("click"), 3)
        rights = [c for c in self.motor.calls if c[0] == "click" and c[-1] == "right"]
        self.assertEqual(len(rights), 1)

    async def test_wait_until_subscribe_watch_verify_sequence(self):
        bridge = await self.connect_bridge()
        el = bridge.snapshot.elements[0]
        r = await bridge.wait_until(timeout_ms=300, label_contains="no-such-label-xyz")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "timeout")
        r = await bridge.wait_until(label_contains="", role=el.role, timeout_ms=2000)
        self.assertTrue(r["ok"], r)
        sub = bridge.subscribe(event_type="element_changed")
        self.assertTrue(sub["ok"], sub)
        sid = sub["subscription_id"]
        self.assertTrue(bridge.poll_events(limit=10, subscription_id=sid)["ok"])
        self.assertFalse(bridge.poll_events(limit=10, subscription_id="nope")["ok"])
        self.assertTrue(bridge.unsubscribe(sid)["ok"])
        r = await bridge.verify(element_id=el.id, condition="target_appeared")
        self.assertTrue(r["ok"], r)
        seq = await bridge.execute_sequence([
            {"operation": "type_text", "text": "hi", "verify": "window_changed"},
            {"operation": "hotkey", "keys": ["enter"], "verify": "window_changed"},
        ])
        self.assertTrue(seq["ok"], seq)
        self.assertEqual(seq["completed"], 2)
        bad = await bridge.execute_sequence([{"operation": "nope"}])
        self.assertFalse(bad["ok"])

    async def test_get_state_and_poll_events(self):
        bridge = await self.connect_bridge()
        state = bridge.get_state()
        self.assertTrue(state["ok"])
        self.assertTrue(state["connected"])
        self.assertIn("control", state["scopes"])
        self.assertGreaterEqual(state["revision"], 0)
        ev = bridge.poll_events(limit=10)
        self.assertTrue(ev["ok"])
        self.assertIsInstance(ev["events"], list)

    # -- MCP wiring + env config -------------------------------------------------------

    async def test_mcp_server_registers_supported_tools(self):
        bridge = await self.connect_bridge()
        mcp = build_mcp_server(bridge)
        tools = {t.name for t in await mcp.list_tools()}
        self.assertEqual(tools, {
            "observe", "get_state", "poll_events", "click", "type_text",
            "hotkey", "stop", "pause", "resume",
            "find", "ground", "move", "drag", "scroll", "right_click",
            "double_click", "wait_until", "watch", "subscribe", "unsubscribe",
            "verify", "execute_sequence", "wakeup_stats"})
        # every registered tool has a typed schema
        for t in await mcp.list_tools():
            self.assertIsInstance(t.inputSchema, dict)

    def test_env_config_requires_url_and_single_credential(self):
        import os
        for var in ("THREEMONKEY_URL", "THREEMONKEY_TOKEN",
                    "THREEMONKEY_PAIRING_CODE"):
            os.environ.pop(var, None)
        with self.assertRaises(SystemExit):
            mcp_bridge._client_from_env()
        os.environ["THREEMONKEY_URL"] = "ws://127.0.0.1:1"
        with self.assertRaises(SystemExit):  # both credentials at once
            mcp_bridge._client_from_env()
        os.environ["THREEMONKEY_TOKEN"] = "***"
        os.environ["THREEMONKEY_PAIRING_CODE"] = "x"
        with self.assertRaises(SystemExit):
            mcp_bridge._client_from_env()
        del os.environ["THREEMONKEY_PAIRING_CODE"]
        client = mcp_bridge._client_from_env()
        self.assertIsInstance(client, HostClient)

    async def test_disconnected_session_maps_to_not_connected(self):
        client = HostClient(self.url, token="not-a-real-token")
        bridge = Bridge(client)
        self.bridges.append(bridge)
        with self.assertRaises(ClientError):
            await client.connect()
        # STOP needs no target: exercises the _run error mapping
        res = await bridge.stop()
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], mcp_bridge.ERR_NOT_CONNECTED)


if __name__ == "__main__":
    unittest.main()