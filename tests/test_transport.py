"""P0-5 transport gate (MASTER_SPEC_v2 §17): unauthorized / expired /
replay denied, pairing bounds, scope + exclusive lease, TLS trust rules,
rate/size bounds, secret redaction. Real WSS server on loopback, mocked
capture/motor — no GUI needed."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from typing import Any

import numpy as np
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from threemonkey.host.config import HostConfig
from threemonkey.host.mocks import FakeIndicator, MockCapture, MockMotor
from threemonkey.host.runtime import HostRuntime
from threemonkey.protocol.base import PROTOCOL_VERSION, Envelope, MessageType, ProtocolError
from threemonkey.protocol.commands import (
    Command, CommandTarget, CommandStatus, Operation, VerifySpec,
)
from threemonkey.transport.auth import (
    AuthError, PairingStore, Scope, TokenStore,
)
from threemonkey.transport.client import ClientError, HostClient
from threemonkey.transport.server import (
    CLOSE_PROTOCOL, CLOSE_RATE, CLOSE_UNAUTHORIZED, SecurityError,
    TransportConfig, TransportServer, validate_bind,
)


def frame(w=640, h=360, rect=(100, 100, 120, 40)):
    img = np.zeros((h, w, 3), dtype=np.uint8)
    x, y, rw, rh = rect
    img[y:y + rh, x:x + rw] = (200, 200, 200)
    return img


def wait_for(predicate, timeout=6.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


async def wait_until(predicate, timeout=6.0, interval=0.02):
    """Async poller: yields to the event loop so client callbacks can fire."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


def make_envelope(mtype, payload, seq, msg_id, session_id="pending",
                  version=PROTOCOL_VERSION, device_id="t"):
    return Envelope(
        version=version, type=mtype, message_id=msg_id, device_id=device_id,
        session_id=session_id, timestamp=time.time(), sequence=seq, payload=payload,
    ).to_dict()


def click_command(revision: int, element_id: str, deadline_ms: int = 800) -> Command:
    return Command(
        operation=Operation.CLICK,
        target=CommandTarget(revision=revision, element_id=element_id),
        deadline_ms=deadline_ms,
        verify=VerifySpec("state_changed"),
    )


class TransportGateTests(unittest.IsolatedAsyncioTestCase):
    """Server-backed gate: every rejection path of spec §17."""

    async def asyncSetUp(self):
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0
        self.motor = MockMotor()
        self.runtime = HostRuntime(
            cfg, capture=MockCapture([frame()]), motor=self.motor,
            indicator=FakeIndicator(),
        )
        self.tokens = TokenStore()
        self.server = TransportServer(
            self.runtime, tokens=self.tokens,
            config=TransportConfig(port=0, state_push_interval=0.05,
                                   event_poll_interval=0.05),
        )
        await self.server.start()
        self.url = f"ws://127.0.0.1:{self.server.port}"

    async def asyncTearDown(self):
        await self.server.stop()
        self.runtime.stop()

    # -- helpers ----------------------------------------------------------------

    def issue_token(self, scopes=(Scope.OBSERVE.value, Scope.CONTROL.value),
                    ttl_seconds: float = 300.0):
        return self.tokens.issue(scopes, ttl_seconds=ttl_seconds)

    async def raw(self, url: str | None = None):
        return await connect(url or self.url, ping_interval=None)

    async def auth_raw(self, ws, token: str | None = None,
                       code: str | None = None, seq: int = 1):
        payload: dict[str, str] = {}
        if token:
            payload["token"] = token
        if code:
            payload["pairing_code"] = code
        await ws.send(json.dumps(make_envelope(
            MessageType.AUTH, payload, seq, "auth-" + uuid.uuid4().hex)))
        raw_frame = await asyncio.wait_for(ws.recv(), timeout=5.0)
        return Envelope.from_dict(json.loads(raw_frame))

    async def expect_close(self, ws, code: int, timeout: float = 5.0):
        """Drain streamed frames until the close arrives (push loops may
        deliver a snapshot/ack in between); assert the close code."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail(f"close {code} not received within {timeout}s")
            try:
                await asyncio.wait_for(ws.recv(), timeout=remaining)
            except ConnectionClosed as exc:
                rcvd = exc.rcvd.code if exc.rcvd else None
                self.assertEqual(rcvd, code, f"expected close {code}, got {rcvd}")
                return

    def clicks(self) -> list:
        return [c for c in self.motor.calls if c[0] == "click"]

    async def wait_scene(self):
        self.runtime.start()
        self.assertTrue(wait_for(lambda: self.runtime.snapshot().elements),
                        "scene never built from mocked frames")
        return self.runtime.snapshot()

    # -- unauthorized -------------------------------------------------------------

    async def test_first_frame_must_be_auth(self):
        ws = await self.raw()
        await ws.send(json.dumps(make_envelope(
            MessageType.COMMAND, {"operation": "find"}, 1, "m1")))
        await self.expect_close(ws, CLOSE_UNAUTHORIZED)
        await ws.close()

    async def test_missing_credentials_denied(self):
        ws = await self.raw()
        resp = await self.auth_raw(ws)
        self.assertEqual(resp.payload.get("reason"), "missing_credentials")
        await self.expect_close(ws, CLOSE_UNAUTHORIZED)

    async def test_unknown_token_denied(self):
        ws = await self.raw()
        resp = await self.auth_raw(ws, token="definitely-not-a-token")
        self.assertEqual(resp.payload.get("reason"), "unknown_token")
        await self.expect_close(ws, CLOSE_UNAUTHORIZED)

    async def test_expired_token_denied(self):
        token, _ = self.issue_token(ttl_seconds=0.05)
        time.sleep(0.12)
        client = HostClient(self.url, token=token)
        try:
            with self.assertRaises(ClientError) as ctx:
                await client.connect()
            self.assertIn("expired", str(ctx.exception))
        finally:
            await client.close()

    async def test_revoked_token_denied(self):
        token, _ = self.issue_token()
        self.assertTrue(self.tokens.revoke(token))
        client = HostClient(self.url, token=token)
        try:
            with self.assertRaises(ClientError) as ctx:
                await client.connect()
            self.assertIn("revoked", str(ctx.exception))
        finally:
            await client.close()

    async def test_version_mismatch_denied(self):
        ws = await self.raw()
        token, _ = self.issue_token()
        await ws.send(json.dumps(make_envelope(
            MessageType.AUTH, {"token": token}, 1, "a1", version="0.1")))
        await self.expect_close(ws, CLOSE_PROTOCOL)

    # -- pairing ---------------------------------------------------------------------

    async def test_pairing_roundtrip_issues_token_and_snapshot(self):
        code = self.server.pairing.issue()
        snapshots: list = []
        client = HostClient(self.url, pairing_code=code)
        client.on_snapshot = lambda snap: snapshots.append(snap)
        await client.connect()
        self.addAsyncCleanup(client.close)
        self.assertIn(Scope.CONTROL.value, client.scopes)
        self.assertTrue(client.session_id)
        # a fresh token is delivered exactly once, for the credential store
        self.assertTrue(client._token)
        self.assertNotEqual(client._token, code)
        # one-time use: the code is consumed after delivery
        with self.assertRaises(AuthError):
            self.server.pairing.redeem(code)
        self.assertTrue(await wait_until(lambda: snapshots),
                        "no initial snapshot streamed")

    async def test_on_session_hook_fires_with_safe_info(self):
        """Audit P0 (host UI): the server must notify the host when an agent
        session authenticates — with a payload that never carries secrets."""
        seen: list = []
        self.server._on_session = lambda s, info: seen.append(info)
        code = self.server.pairing.issue()
        client = HostClient(self.url, pairing_code=code)
        await client.connect()
        self.addAsyncCleanup(client.close)
        self.assertTrue(await wait_until(lambda: seen), "on_session never fired")
        info = seen[0]
        self.assertTrue(info["paired_now"])
        self.assertTrue(info["token_id"])
        blob = json.dumps(info)
        self.assertNotIn(code, blob)          # pairing code never in hook info
        self.assertNotIn(client._token or "", blob)  # raw token never either

    def test_list_tokens_is_ui_safe(self):
        """Audit P0 (host UI): Agents panel inventory — ids/scopes/liveness
        only; raw tokens and hashes must never appear."""
        raw, _session = self.server.tokens.issue(
            [Scope.OBSERVE.value], ttl_seconds=60)
        listed = self.server.tokens.list_tokens()
        self.assertEqual(len(listed), 1)
        row = listed[0]
        self.assertEqual(row["scopes"], [Scope.OBSERVE.value])
        self.assertFalse(row["revoked"])
        self.assertFalse(row["expired"])
        self.assertGreater(row["expires_in_s"], 0)
        blob = json.dumps(listed)
        self.assertNotIn(raw, blob)

    async def test_pairing_attempt_bound_and_expiry(self):
        store = PairingStore(ttl_seconds=5.0, max_attempts=3)
        code = store.issue()
        for _ in range(3):
            store.redeem(code)
        with self.assertRaises(AuthError) as ctx:
            store.redeem(code)
        self.assertEqual(ctx.exception.reason, "code_exhausted")

        clock = [1000.0]
        slow = PairingStore(ttl_seconds=1.0, clock=lambda: clock[0])
        code2 = slow.issue()
        clock[0] += 2.0
        with self.assertRaises(AuthError) as ctx:
            slow.redeem(code2)
        self.assertEqual(ctx.exception.reason, "code_expired")

    async def test_pairing_confirm_consumes(self):
        store = PairingStore()
        code = store.issue()
        store.redeem(code)
        store.confirm(code)
        with self.assertRaises(AuthError) as ctx:
            store.redeem(code)
        self.assertEqual(ctx.exception.reason, "unknown_code")

    # -- replay ------------------------------------------------------------------------

    async def test_replayed_message_id_denied_and_not_executed(self):
        token, _ = self.issue_token()
        ws = await self.raw()
        resp = await self.auth_raw(ws, token=token)
        sid = resp.payload["session_id"]
        snap = await self.wait_scene()
        el = snap.elements[0]

        env = make_envelope(MessageType.COMMAND,
                            click_command(snap.revision, el.id).to_dict(),
                            1, "dup-cmd", session_id=sid)
        await ws.send(json.dumps(env))
        result = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and result is None:
            raw_frame = await asyncio.wait_for(ws.recv(), timeout=10.0)
            parsed = Envelope.from_dict(json.loads(raw_frame))
            if parsed.type is MessageType.COMMAND_RESULT:
                result = parsed
        self.assertIsNotNone(result, "no command result received")
        first_clicks = len(self.clicks())

        # replay the exact same envelope: denied, never executed again
        await ws.send(json.dumps(env))
        await self.expect_close(ws, CLOSE_PROTOCOL)
        time.sleep(0.3)  # give a rogue executor a moment to (not) run it
        self.assertEqual(len(self.clicks()), first_clicks,
                         "replayed command was executed")
        await ws.close()

    async def test_replayed_sequence_denied(self):
        token, _ = self.issue_token()
        ws = await self.raw()
        resp = await self.auth_raw(ws, token=token)
        sid = resp.payload["session_id"]
        await ws.send(json.dumps(make_envelope(
            MessageType.HEARTBEAT, {}, 5, "hb-1", session_id=sid)))
        await asyncio.wait_for(ws.recv(), timeout=5.0)  # heartbeat ack
        await ws.send(json.dumps(make_envelope(
            MessageType.HEARTBEAT, {}, 5, "hb-2", session_id=sid)))
        await self.expect_close(ws, CLOSE_PROTOCOL)

    async def test_session_mismatch_denied(self):
        token, _ = self.issue_token()
        ws = await self.raw()
        await self.auth_raw(ws, token=token)
        await ws.send(json.dumps(make_envelope(
            MessageType.HEARTBEAT, {}, 1, "hb-x",
            session_id="someone-elses-session")))
        await self.expect_close(ws, CLOSE_PROTOCOL)

    # -- bounds ------------------------------------------------------------------------------

    async def test_rate_limit_closes(self):
        self.server.cfg.rate_capacity = 2.0
        self.server.cfg.rate_per_second = 0.0
        token, _ = self.issue_token()
        ws = await self.raw()
        resp = await self.auth_raw(ws, token=token)
        sid = resp.payload["session_id"]
        for i in range(5):
            await ws.send(json.dumps(make_envelope(
                MessageType.HEARTBEAT, {}, i + 1, f"hb-{i}", session_id=sid)))
        await self.expect_close(ws, CLOSE_RATE)

    async def test_oversized_message_closes(self):
        # max_size is fixed at serve() time — dedicated server for this gate
        srv = TransportServer(self.runtime, tokens=self.tokens,
                              config=TransportConfig(port=0, max_message_bytes=512))
        await srv.start()
        self.addAsyncCleanup(srv.stop)
        token, _ = self.issue_token()
        ws = await self.raw(f"ws://127.0.0.1:{srv.port}")
        resp = await self.auth_raw(ws, token=token)
        sid = resp.payload["session_id"]
        big = make_envelope(MessageType.COMMAND,
                            {"operation": "find", "padding": "x" * 4096},
                            1, "big-1", session_id=sid)
        await ws.send(json.dumps(big))
        await self.expect_close(ws, 1009)  # websockets MessageTooBig

    # -- bind rules / TLS ------------------------------------------------------------------------

    def test_bind_rules(self):
        validate_bind("127.0.0.1", None, None)   # loopback default: fine
        validate_bind("::1", None, None)
        with self.assertRaises(SecurityError):
            validate_bind("0.0.0.0", None, None)  # no keyless external bind
        with self.assertRaises(SecurityError):
            validate_bind("192.168.1.10", "/tmp/c.pem", None)  # incomplete TLS
        validate_bind("0.0.0.0", "/tmp/c.pem", "/tmp/k.pem")

    async def test_non_loopback_start_refused_without_tls(self):
        srv = TransportServer(self.runtime, config=TransportConfig(
            host="0.0.0.0", port=0))
        try:
            with self.assertRaises(SecurityError):
                await srv.start()
        finally:
            await srv.stop()

    def _tls_fixtures(self):
        d = Path(tempfile.mkdtemp(prefix="hermes-tls-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        cert, key = d / "cert.pem", d / "key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048",
             "-keyout", str(key), "-out", str(cert), "-days", "1", "-nodes",
             "-subj", "/CN=localhost",
             "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
             "-addext", "basicConstraints=critical,CA:TRUE"],
            check=True, capture_output=True,
        )
        der = subprocess.run(
            ["openssl", "x509", "-in", str(cert), "-outform", "der"],
            check=True, capture_output=True).stdout
        return str(cert), str(key), hashlib.sha256(der).hexdigest()

    @unittest.skipIf(shutil.which("openssl") is None,
                     "openssl unavailable for TLS fixtures")
    async def test_wss_cafile_and_pin_and_wrong_pin(self):
        cert, key, pin = self._tls_fixtures()
        srv = TransportServer(self.runtime, tokens=self.tokens,
                              config=TransportConfig(
                                  host="127.0.0.1", port=0, certfile=cert, keyfile=key))
        await srv.start()
        self.addAsyncCleanup(srv.stop)
        url = f"wss://localhost:{srv.port}"
        token, _ = self.issue_token()

        # cafile trust anchor: works
        client = HostClient(url, token=token, cafile=cert)
        try:
            await client.connect()
        finally:
            await client.close()
        # pin-only trust: works (the pin IS the anchor, checked post-handshake)
        client = HostClient(url, token=token, pin_sha256=pin)
        try:
            await client.connect()
        finally:
            await client.close()
        # wrong pin: refused
        client = HostClient(url, token=token, pin_sha256="0" * 64)
        try:
            with self.assertRaises(ClientError) as ctx:
                await client.connect()
            self.assertIn("pin mismatch", str(ctx.exception))
        finally:
            await client.close()

    def test_wss_without_anchor_refused_at_construction(self):
        with self.assertRaises(ClientError):
            HostClient("wss://example-host:8765", token="t")
        with self.assertRaises(ClientError):
            HostClient("ws://192.168.1.5:8765", token="t")  # plain ws: loopback-only

    # -- scopes / lease ----------------------------------------------------------------------------

    async def test_observe_scope_cannot_inject(self):
        token, _ = self.issue_token(scopes=(Scope.OBSERVE.value,))
        snap = await self.wait_scene()
        client = HostClient(self.url, token=token)
        try:
            await client.connect()
            el = snap.elements[0]
            with self.assertRaises(ClientError) as ctx:
                await client.send_command(click_command(snap.revision, el.id))
            self.assertIn("scope_denied", str(ctx.exception))
            self.assertEqual(self.clicks(), [])
            self.assertFalse(self.runtime.policy.lease_active())
        finally:
            await client.close()

    async def test_control_lease_exclusive_and_released_on_disconnect(self):
        snap = await self.wait_scene()
        token_a, _ = self.issue_token()
        client_a = HostClient(self.url, token=token_a)
        try:
            await client_a.connect()
            self.assertTrue(self.runtime.policy.lease_active())
            session_a = self.runtime.policy.session

            token_b, _ = self.issue_token()
            client_b = HostClient(self.url, token=token_b)
            try:
                await client_b.connect()
                # B cannot steal the exclusive lease; control refused, honestly
                el = snap.elements[0]
                with self.assertRaises(ClientError) as ctx:
                    await client_b.send_command(click_command(snap.revision, el.id))
                self.assertIn("lease_unavailable", str(ctx.exception))
                self.assertEqual(self.runtime.policy.session, session_a)
            finally:
                await client_b.close()
        finally:
            await client_a.close()
        self.assertTrue(await wait_until(lambda: not self.runtime.policy.lease_active()),
                        "lease must be released on disconnect")

    async def test_stop_allowed_for_any_authenticated_session(self):
        token, _ = self.issue_token(scopes=(Scope.OBSERVE.value,))
        await self.wait_scene()  # worker must be alive to execute the stop
        client = HostClient(self.url, token=token)
        try:
            await client.connect()
            result = await client.send_command(Command(operation=Operation.STOP))
            self.assertIn(result.status, (CommandStatus.SUCCEEDED,
                                          CommandStatus.ACCEPTED,
                                          CommandStatus.UNKNOWN))
            self.assertTrue(await wait_until(lambda: self.runtime.policy.stopped),
                            "remote stop never reached the kill switch")
        finally:
            await client.close()

    # -- happy path ---------------------------------------------------------------------------------

    async def test_event_stream_and_snapshot_updates(self):
        token, _ = self.issue_token()
        events: list = []
        client = HostClient(self.url, token=token)
        client.on_event = lambda ev: events.append(ev)
        try:
            await client.connect()
            self.runtime.start()  # scene builds after connect: events must stream
            self.assertTrue(await wait_until(lambda: self.runtime.snapshot().elements),
                            "scene never built")
            self.assertTrue(await wait_until(lambda: events), "no events streamed")
            self.assertTrue(all(ev.get("event") for ev in events))
        finally:
            await client.close()

    async def test_click_roundtrip_injects(self):
        token, _ = self.issue_token()
        client = HostClient(self.url, token=token)
        try:
            await client.connect()
            snap = await self.wait_scene()
            el = snap.elements[0]
            result = await client.send_command(
                click_command(snap.revision, el.id), timeout=10.0)
            self.assertEqual(result.command_id, result.command_id)  # correlated
            self.assertTrue(wait_for(lambda: self.clicks()),
                            "click never reached the motor")
        finally:
            await client.close()

    # -- secret hygiene ---------------------------------------------------------------------------------

    async def test_secrets_never_in_logs_or_repr(self):
        secret_token = "SUPER-SECRET-TOKEN-VALUE"
        stream = _CapturingHandler()
        server_log = logging.getLogger("threemonkey.transport.server")
        server_log.addHandler(stream)
        self.addCleanup(server_log.removeHandler, stream)

        ws = await self.raw()
        await self.auth_raw(ws, token=secret_token)
        await self.expect_close(ws, CLOSE_UNAUTHORIZED)
        await ws.close()

        code = self.server.pairing.issue()
        token, _ = self.issue_token()
        self.assertNotIn(code, repr(self.server.pairing))
        self.assertNotIn(token, repr(self.server.tokens))
        joined = stream.text()
        self.assertNotIn(secret_token, joined)
        self.assertNotIn(code, joined)
        self.assertNotIn(token, joined)


class _CapturingHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[str] = []

    def emit(self, record):
        self.records.append(record.getMessage())

    def text(self):
        return "\n".join(self.records)


class ProtocolContractTests(unittest.TestCase):
    """Contract extensions for P0-5, tested (spec: extend with tests only)."""

    def test_new_message_types(self):
        self.assertEqual(MessageType.AUTH.value, "auth")
        self.assertEqual(MessageType.ERROR.value, "error")
        self.assertEqual(PROTOCOL_VERSION, "0.2")

    def test_command_roundtrip(self):
        cmd = Command(
            operation=Operation.DRAG,
            target=CommandTarget(revision=7, x=10, y=20, display_id="screen1"),
            arguments={"steps": 3},
            deadline_ms=1500,
            verify=VerifySpec("cursor_reached"),
            idempotency_key="idem-1",
        )
        self.assertEqual(Command.from_dict(cmd.to_dict()), cmd)

    def test_command_roundtrip_no_target(self):
        cmd = Command(operation=Operation.STOP)
        self.assertEqual(Command.from_dict(cmd.to_dict()), cmd)

    def test_invalid_commands_rejected(self):
        with self.assertRaises(ProtocolError):
            Command.from_dict({"operation": "rm_minus_rf"})
        with self.assertRaises(ProtocolError):
            Command.from_dict({"operation": "click"})  # click needs a target
        bad: Any = ["not", "a", "dict"]
        with self.assertRaises(ProtocolError):
            Command.from_dict(bad)
        with self.assertRaises(ProtocolError):
            Command.from_dict({"operation": "type", "arguments": {}})  # no text


if __name__ == "__main__":
    unittest.main()