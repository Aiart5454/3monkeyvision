"""Authenticated WSS transport server (P0-5, MASTER_SPEC_v2 §10).

Security posture (enforced, not optional):
- loopback by default; a non-loopback bind REQUIRES an explicit TLS
  certificate + key (no keyless external bind, ever)
- every session authenticates first: one-time pairing code or scoped
  session token; unauthorized/expired/revoked credentials are refused
- replay protection: per-session monotonic sequence + unique message ids
- rate bounds (token bucket) and message size bounds
- control commands require the control scope AND an active exclusive
  control lease; disconnect releases the lease and cancels in-flight work
- stop/pause/resume work for any authenticated session (local kill switch
  outranks everything); secrets never reach logs
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

from ..protocol.base import PROTOCOL_VERSION, Envelope, MessageType, ProtocolError
from ..protocol.commands import Command, Operation
from .auth import (
    ANY_SCOPE_OPERATIONS,
    CONTROL_OPERATIONS,
    OBSERVE_OPERATIONS,
    UNSUPPORTED_OPERATIONS,
    AuthError,
    PairingStore,
    Scope,
    Session,
    TokenStore,
)

log = logging.getLogger(__name__)

# Application close codes (4000-4999 range).
CLOSE_PROTOCOL = 4400     # malformed / replay / version / session mismatch
CLOSE_UNAUTHORIZED = 4401  # missing, unknown, expired or revoked credentials
CLOSE_FORBIDDEN = 4403     # authenticated but not allowed
CLOSE_RATE = 4429          # rate limit exceeded
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class TransportError(Exception):
    """Transport-level failure (bind rules, TLS setup)."""


class SecurityError(TransportError):
    """A security invariant was violated (e.g. keyless external bind)."""


class _Close(Exception):
    """Internal: refuse the connection with an app close code."""

    def __init__(self, code: int, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(reason)


@dataclass
class TransportConfig:
    host: str = "127.0.0.1"
    port: int = 8765              # 0 = ephemeral (tests)
    certfile: Optional[str] = None
    keyfile: Optional[str] = None
    max_message_bytes: int = 2 * 1024 * 1024
    handshake_timeout: float = 10.0
    rate_capacity: float = 20.0   # token bucket capacity
    rate_per_second: float = 10.0  # refill rate
    state_push_interval: float = 0.25
    event_poll_interval: float = 0.1
    max_seen_message_ids: int = 512


def validate_bind(host: str, certfile: Optional[str], keyfile: Optional[str]) -> None:
    """Bind rules from spec §10 — checked before any socket is opened."""
    if (certfile is None) != (keyfile is None):
        raise SecurityError("TLS requires both certfile and keyfile")
    if host not in _LOOPBACK_HOSTS and (certfile is None or keyfile is None):
        raise SecurityError(
            "non-loopback bind requires an explicit TLS certificate and key "
            "(no keyless external bind)"
        )


@dataclass
class _Conn:
    session: Optional[Session] = None
    last_seq: int = 0
    seen_ids: deque = field(default_factory=deque)
    seen_set: set = field(default_factory=set)
    bucket: float = 0.0
    last_refill: float = 0.0
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    held_lease: bool = False
    cancel_inflight: Optional[threading.Event] = None
    server_seq: int = 0
    last_event_seq: int = 0


class TransportServer:
    """Bridges an authenticated WSS session to a HostRuntime."""

    def __init__(
        self,
        runtime,
        *,
        tokens: Optional[TokenStore] = None,
        pairing: Optional[PairingStore] = None,
        config: Optional[TransportConfig] = None,
        on_session: Optional[Callable[[Any, dict], None]] = None,
    ) -> None:
        self.runtime = runtime
        self.tokens = tokens or TokenStore()
        self.pairing = pairing or PairingStore()
        self.cfg = config or TransportConfig()
        self._on_session = on_session  # host-UI hook: (session, info) after auth
        self._conns: dict[Any, _Conn] = {}
        self._server = None
        self._stream_tasks: list[asyncio.Task] = []

    # -- lifecycle -----------------------------------------------------------

    @property
    def port(self) -> int:
        if self._server is None or not self._server.sockets:
            return self.cfg.port
        return self._server.sockets[0].getsockname()[1]

    async def start(self) -> None:
        validate_bind(self.cfg.host, self.cfg.certfile, self.cfg.keyfile)
        ssl_context = None
        if self.cfg.certfile:
            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_context.load_cert_chain(self.cfg.certfile, self.cfg.keyfile)
            # Peer identity is the client's responsibility (pin/cafile);
            # the server does not disable verification on either side.
        self._server = await serve(
            self._handler,
            self.cfg.host,
            self.cfg.port,
            ssl=ssl_context,
            max_size=self.cfg.max_message_bytes,
            ping_interval=20,
            ping_timeout=20,
        )
        log.info("transport listening on %s:%s (tls=%s)",
                 self.cfg.host, self.port, ssl_context is not None)

    async def stop(self) -> None:
        for task in self._stream_tasks:
            task.cancel()
        self._stream_tasks.clear()
        for ws in list(self._conns):
            try:
                await ws.close(code=1001, reason="server_shutdown")
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    # -- connection handling ---------------------------------------------------

    async def _handler(self, ws) -> None:
        conn = _Conn(bucket=self.cfg.rate_capacity, last_refill=time.monotonic())
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=self.cfg.handshake_timeout)
            env = self._parse(raw)
            if env.type is not MessageType.AUTH:
                raise _Close(CLOSE_UNAUTHORIZED, "auth_required")
            session, pairing_code, issued_token = self._authenticate(env)
            conn.session = session
            conn.last_event_seq = getattr(self.runtime, "event_sequence", 0)

            if session.has(Scope.CONTROL.value) and self.runtime.executor is not None:
                conn.held_lease = self._try_acquire_lease(session.session_id)
                if not conn.held_lease:
                    log.info("control scope granted without lease (lease held/unavailable)")

            self._conns[ws] = conn
            payload = {
                "status": "ok",
                "session_id": session.session_id,
                "scopes": sorted(session.scopes),
                "expires_at": session.expires_at,
                "protocol_version": PROTOCOL_VERSION,
                "device_id": self.runtime.device_id,
            }
            if issued_token is not None:
                payload["token"] = issued_token  # pairing redemption: deliver once
            await self._send(ws, conn, MessageType.AUTH, payload)
            if pairing_code is not None:
                self.pairing.confirm(pairing_code)  # one-time use, now consumed
            if self._on_session is not None:
                # Host-UI hook (audit P0: first-connection awareness). Failures
                # in the hook must never kill the session.
                try:
                    self._on_session(session, {
                        "session_id": session.session_id,
                        "token_id": session.token_id,
                        "scopes": sorted(session.scopes),
                        "paired_now": pairing_code is not None,
                    })
                except Exception:  # noqa: BLE001
                    log.exception("on_session hook failed (session kept)")

            await self._push_snapshot(ws, conn)
            stream = [
                asyncio.ensure_future(self._recv_loop(ws, conn)),
                asyncio.ensure_future(self._event_loop(ws, conn)),
                asyncio.ensure_future(self._state_loop(ws, conn)),
            ]
            try:
                await asyncio.gather(*stream)
            finally:
                for task in stream:
                    task.cancel()
        except _Close as close:
            if conn.session is None and close.code in (CLOSE_UNAUTHORIZED, CLOSE_PROTOCOL):
                # Tell the peer WHY auth failed before dropping (reasons are
                # log-safe strings, never secrets); then close honestly.
                try:
                    await self._send(ws, conn, MessageType.AUTH, {
                        "status": "denied", "reason": close.reason,
                        "protocol_version": PROTOCOL_VERSION,
                    })
                except Exception:
                    pass
            await self._safe_close(ws, close.code, close.reason)
        except (ConnectionClosed, asyncio.TimeoutError, json.JSONDecodeError,
                UnicodeDecodeError, ProtocolError, OSError):
            pass  # peer went away / malformed first frame — closed either way
        except Exception:
            log.exception("transport handler error (details redacted)")
            await self._safe_close(ws, CLOSE_PROTOCOL, "internal_error")
        finally:
            self._cleanup(ws, conn)

    def _parse(self, raw) -> Envelope:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        data = json.loads(raw)
        return Envelope.from_dict(data)

    def _authenticate(self, env: Envelope) -> tuple[Session, Optional[str], Optional[str]]:
        if env.version != PROTOCOL_VERSION:
            raise _Close(CLOSE_PROTOCOL, "version_mismatch")
        payload = env.payload
        token = payload.get("token")
        code = payload.get("pairing_code")
        if token:
            try:
                session = self.tokens.authenticate(str(token))
            except AuthError as exc:
                raise _Close(CLOSE_UNAUTHORIZED, exc.reason) from None
            return session, None, None
        if code:
            try:
                scopes = self.pairing.redeem(str(code))
            except AuthError as exc:
                raise _Close(CLOSE_UNAUTHORIZED, exc.reason) from None
            new_token, session = self.tokens.issue(scopes)
            return session, str(code), new_token
        raise _Close(CLOSE_UNAUTHORIZED, "missing_credentials")

    def _try_acquire_lease(self, session_id: str) -> bool:
        """Exclusive control lease (spec §10): never steal an active one."""
        policy = self.runtime.policy
        if policy.lease_active() and policy.session != session_id:
            return False
        try:
            policy.acquire(session_id)
            return True
        except Exception as exc:  # ConsentError / LeaseRevokedError — fail closed
            log.info("control lease not acquired: %s", type(exc).__name__)
            return False

    # -- streaming loops -------------------------------------------------------

    async def _recv_loop(self, ws, conn: _Conn) -> None:
        async for raw in ws:
            self._consume_rate(conn)
            env = self._parse(raw)
            self._check_replay(conn, env)
            if env.type is MessageType.HEARTBEAT:
                self._on_heartbeat(conn)
                sid = conn.session.session_id if conn.session else "pending"
                await self._send(ws, conn, MessageType.HEARTBEAT, {"session_id": sid})
            elif env.type is MessageType.COMMAND:
                await self._handle_command(ws, conn, env)
            else:
                raise _Close(CLOSE_PROTOCOL, "unexpected_message_type")

    def _consume_rate(self, conn: _Conn) -> None:
        now = time.monotonic()
        conn.bucket = min(self.cfg.rate_capacity,
                          conn.bucket + (now - conn.last_refill) * self.cfg.rate_per_second)
        conn.last_refill = now
        if conn.bucket < 1.0:
            raise _Close(CLOSE_RATE, "rate_limited")
        conn.bucket -= 1.0

    def _check_replay(self, conn: _Conn, env: Envelope) -> None:
        if conn.session is not None and env.session_id != conn.session.session_id:
            raise _Close(CLOSE_PROTOCOL, "session_mismatch")
        if env.message_id in conn.seen_set:
            raise _Close(CLOSE_PROTOCOL, "replay_message_id")
        if env.sequence <= conn.last_seq:
            raise _Close(CLOSE_PROTOCOL, "replay_sequence")
        conn.last_seq = env.sequence
        conn.seen_set.add(env.message_id)
        conn.seen_ids.append(env.message_id)
        while len(conn.seen_ids) > self.cfg.max_seen_message_ids:
            self._consume_seen_set(conn, conn.seen_ids.popleft())

    @staticmethod
    def _consume_seen_set(conn: _Conn, message_id: str) -> None:
        conn.seen_set.discard(message_id)

    def _on_heartbeat(self, conn: _Conn) -> None:
        if conn.held_lease and conn.session is not None:
            try:
                self.runtime.policy.renew()
            except Exception:  # LeaseExpiredError — expired leases are not resurrected
                conn.held_lease = False
                log.info("control lease expired; connection keeps observe only")

    async def _event_loop(self, ws, conn: _Conn) -> None:
        while self._alive(ws):
            out = self.runtime.events_since(conn.last_event_seq)
            # An empty buffer reports resync_required for any sequence >= 0
            # (it cannot tell "nothing yet" from "gap"); trust the buffer's
            # own sequence: a resync is real only when we are actually behind.
            buffer_seq = out.get("sequence", 0)
            if out.get("resync_required") and buffer_seq > conn.last_event_seq:
                await self._send(ws, conn, MessageType.RESYNC, {"sequence": buffer_seq})
                await self._push_snapshot(ws, conn)
                conn.last_event_seq = getattr(self.runtime, "event_sequence", 0)
            else:
                for ev in out.get("events", []):
                    conn.last_event_seq = max(conn.last_event_seq,
                                              ev.data.get("_sequence", conn.last_event_seq))
                    await self._send(ws, conn, MessageType.EVENT, ev.to_dict())
            await asyncio.sleep(self.cfg.event_poll_interval)

    async def _state_loop(self, ws, conn: _Conn) -> None:
        last_revision = -1
        while self._alive(ws):
            snap = self.runtime.snapshot()
            if snap.revision != last_revision:
                last_revision = snap.revision
                await self._push_snapshot(ws, conn, snap)
            await asyncio.sleep(self.cfg.state_push_interval)

    async def _push_snapshot(self, ws, conn: _Conn, snap=None) -> None:
        snap = snap or self.runtime.snapshot()
        await self._send(ws, conn, MessageType.STATE_SNAPSHOT, snap.to_dict())

    # -- commands ----------------------------------------------------------------

    async def _handle_command(self, ws, conn: _Conn, env: Envelope) -> None:
        payload = env.payload
        op_name = str(payload.get("operation", ""))
        session = conn.session
        if session is None:  # unreachable: commands only flow after auth
            raise _Close(CLOSE_UNAUTHORIZED, "no_session")

        if op_name in UNSUPPORTED_OPERATIONS:
            await self._send_error(ws, conn, env.message_id, "unsupported")
            return
        if op_name in CONTROL_OPERATIONS:
            if not session.has(Scope.CONTROL.value):
                await self._send_error(ws, conn, env.message_id, "scope_denied")
                return
            if not conn.held_lease or not self.runtime.policy.lease_active():
                await self._send_error(ws, conn, env.message_id, "lease_unavailable")
                return
        elif op_name in OBSERVE_OPERATIONS:
            if not session.has(Scope.OBSERVE.value):
                await self._send_error(ws, conn, env.message_id, "scope_denied")
                return
        elif op_name not in ANY_SCOPE_OPERATIONS:
            await self._send_error(ws, conn, env.message_id, "unknown_operation")
            return

        try:
            command = Command.from_dict(payload)
        except ProtocolError as exc:
            await self._send_error(ws, conn, env.message_id, f"invalid_command: {exc}")
            return

        cancel = threading.Event()
        conn.cancel_inflight = cancel
        try:
            result = await asyncio.to_thread(
                self.runtime.submit, command, env.message_id, cancel)
        except Exception as exc:  # IoError backpressure and friends
            log.info("command submit refused: %s", type(exc).__name__)
            await self._send_error(ws, conn, env.message_id, "backpressure")
            return
        finally:
            conn.cancel_inflight = None
        await self._send(ws, conn, MessageType.COMMAND_RESULT, result.to_dict())

    # -- plumbing ------------------------------------------------------------------

    def _alive(self, ws) -> bool:
        """True while the peer connection can still carry frames. Push loops
        must exit on close even when they have nothing to send — otherwise
        wait_closed() hangs forever on a quiet connection."""
        try:
            return ws.state is State.OPEN
        except Exception:
            return False

    async def _send(self, ws, conn: _Conn, mtype: MessageType, payload: dict) -> None:
        conn.server_seq += 1
        env = Envelope.new(
            mtype,
            device_id=self.runtime.device_id,
            session_id=conn.session.session_id if conn.session else "pending",
            sequence=conn.server_seq,
            payload=payload,
        )
        async with conn.send_lock:
            await ws.send(json.dumps(env.to_dict()))

    async def _send_error(self, ws, conn: _Conn, correlation_id: str, reason: str) -> None:
        await self._send(ws, conn, MessageType.ERROR,
                         {"correlation_id": correlation_id, "reason": reason})

    async def _safe_close(self, ws, code: int, reason: str) -> None:
        try:
            await ws.close(code=code, reason=reason)
        except Exception:
            pass

    def _cleanup(self, ws, conn: _Conn) -> None:
        self._conns.pop(ws, None)
        if conn.cancel_inflight is not None:
            conn.cancel_inflight.set()  # disconnect cancels in-flight work (§10)
        if conn.held_lease and conn.session is not None:
            policy = self.runtime.policy
            if policy.session == conn.session.session_id:
                policy.release()