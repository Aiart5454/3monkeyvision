"""Authenticated host client (P0-5; the MCP bridge in P0-6 rides on this).

Trust rules mirror the server (spec §10):
- plain ws:// is loopback-only; wss:// requires an explicit trust anchor
  (cafile or certificate pin) — verification is never disabled
- credentials go over the wire once (pairing redemption or token auth)
  and are never logged
- input commands are never replayed automatically: a client-side timeout
  yields an honest error, the host keeps its own deadline semantics
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ssl
import time
import uuid
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from ..protocol.base import PROTOCOL_VERSION, Envelope, MessageType, ProtocolError
from ..protocol.commands import Command, CommandResult, CommandStatus
from ..protocol.state import StateSnapshot

log = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class ClientError(Exception):
    """Client-side refusal or protocol failure (reason is log-safe)."""


class HostClient:
    """One authenticated session against a TransportServer."""

    def __init__(
        self,
        url: str,
        *,
        token: Optional[str] = None,
        pairing_code: Optional[str] = None,
        cafile: Optional[str] = None,
        pin_sha256: Optional[str] = None,
        heartbeat_interval: float = 5.0,
        handshake_timeout: float = 10.0,
        max_message_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        if not token and not pairing_code:
            raise ClientError("credentials required: token or pairing_code")
        if token and pairing_code:
            raise ClientError("provide either token or pairing_code, not both")
        parts = urlsplit(url)
        if parts.scheme not in ("ws", "wss"):
            raise ClientError("url must be ws:// or wss://")
        host = parts.hostname or ""
        if parts.scheme == "ws" and host not in _LOOPBACK_HOSTS:
            raise ClientError("plain ws:// is loopback-only; use wss:// with TLS")
        if parts.scheme == "wss" and not (cafile or pin_sha256):
            raise ClientError(
                "wss:// requires an explicit trust anchor (cafile or pin_sha256); "
                "TLS verification is never disabled"
            )
        self.url = url
        self._token = token
        self._pairing_code = pairing_code
        self._cafile = cafile
        self._pin_sha256 = pin_sha256.lower() if pin_sha256 else None
        self._heartbeat_interval = heartbeat_interval
        self._handshake_timeout = handshake_timeout
        self._max_message_bytes = max_message_bytes

        self._ws = None
        self._seq = 0
        self._pending: dict[str, asyncio.Future] = {}
        self._tasks: list[asyncio.Task] = []
        self.session_id: Optional[str] = None
        self.scopes: frozenset[str] = frozenset()
        self.revision: int = 0
        # callbacks (sync or async, best-effort)
        self.on_snapshot: Optional[Callable[[StateSnapshot], Any]] = None
        self.on_event: Optional[Callable[[dict], Any]] = None
        self.on_resync: Optional[Callable[[int], Any]] = None
        self.on_error: Optional[Callable[[str], Any]] = None

    # -- connection -------------------------------------------------------------

    def _ssl_context(self) -> Optional[ssl.SSLContext]:
        if urlsplit(self.url).scheme != "wss":
            return None
        if self._cafile:
            return ssl.create_default_context(cafile=self._cafile)
        # Pin-only trust: the certificate pin IS the explicit trust anchor,
        # checked right after the handshake (_verify_pin). This is explicit
        # identity verification, never a silent verification bypass.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    async def connect(self) -> None:
        self._ws = await connect(
            self.url,
            ssl=self._ssl_context(),
            max_size=self._max_message_bytes,
            ping_interval=20,
            ping_timeout=20,
        )
        if self._pin_sha256:
            self._verify_pin()
        await self._handshake()
        self._tasks = [
            asyncio.get_running_loop().create_task(self._recv_loop()),
            asyncio.get_running_loop().create_task(self._heartbeat_loop()),
        ]

    def _verify_pin(self) -> None:
        ws = self._ws
        if ws is None:
            raise ClientError("not connected")
        try:
            ssl_object = ws.transport.get_extra_info("ssl_object")
            der = ssl_object.getpeercert(binary_form=True)
        except Exception as exc:
            raise ClientError(f"pin check failed: {type(exc).__name__}") from exc
        digest = hashlib.sha256(der).hexdigest()
        if digest != self._pin_sha256:
            raise ClientError("certificate pin mismatch")

    async def _handshake(self) -> None:
        ws = self._ws
        if ws is None:
            raise ClientError("not connected")
        payload: dict[str, str] = {}
        if self._token:
            payload["token"] = self._token
        else:
            payload["pairing_code"] = str(self._pairing_code)
        env = self._envelope(MessageType.AUTH, payload, session_id="pending")
        await ws.send(json.dumps(env.to_dict()))
        raw = await asyncio.wait_for(ws.recv(), timeout=self._handshake_timeout)
        response = Envelope.from_dict(json.loads(raw))
        if response.type is not MessageType.AUTH or response.payload.get("status") != "ok":
            reason = response.payload.get("reason", "handshake_failed")
            raise ClientError(f"authentication denied: {reason}")
        if response.payload.get("protocol_version") != PROTOCOL_VERSION:
            raise ClientError("protocol version mismatch")
        self.session_id = response.payload["session_id"]
        self.scopes = frozenset(response.payload.get("scopes", []))
        if response.payload.get("token"):
            # pairing redemption delivered a fresh token: hand it to the
            # caller's credential store; never log it.
            self._token = response.payload["token"]

    def _envelope(self, mtype: MessageType, payload: dict,
                  session_id: Optional[str] = None) -> Envelope:
        self._seq += 1
        return Envelope.new(
            mtype,
            device_id="client",
            session_id=session_id or self.session_id or "pending",
            message_id=uuid.uuid4().hex,
            sequence=self._seq,
            payload=payload,
        )

    # -- commands ------------------------------------------------------------------

    async def send_command(self, command: Command,
                           timeout: Optional[float] = None) -> CommandResult:
        """Send one command and await its result. Never retried/replayed."""
        if self._ws is None:
            raise ClientError("not connected")
        env = self._envelope(MessageType.COMMAND, command.to_dict())
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[env.message_id] = fut
        try:
            await self._ws.send(json.dumps(env.to_dict()))
        except Exception:
            self._pending.pop(env.message_id, None)
            raise
        wait = timeout if timeout is not None else command.deadline_ms / 1000.0 + 5.0
        try:
            return await asyncio.wait_for(fut, timeout=wait)
        except asyncio.TimeoutError:
            # Honest timeout: the host keeps running the command up to its
            # own deadline. Re-sending would be a replay — forbidden.
            self._pending.pop(env.message_id, None)
            raise ClientError("command_result_timeout (command may still run on host)")

    # -- receive --------------------------------------------------------------------

    async def _recv_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            async for raw in ws:
                try:
                    env = Envelope.from_dict(json.loads(raw))
                except (ProtocolError, json.JSONDecodeError):
                    log.warning("dropping malformed server frame")
                    continue
                await self._dispatch(env)
        except ConnectionClosed:
            pass
        finally:
            self._fail_pending("connection_closed")

    async def _dispatch(self, env: Envelope) -> None:
        if env.type is MessageType.COMMAND_RESULT:
            fut = self._pending.pop(env.payload.get("command_id", ""), None)
            if fut is not None and not fut.done():
                fut.set_result(CommandResult(
                    command_id=env.payload.get("command_id", ""),
                    status=CommandStatus(env.payload.get("status", "unknown")),
                    reason=env.payload.get("reason", ""),
                    revision=env.payload.get("revision"),
                    duration_ms=env.payload.get("duration_ms"),
                    verification=env.payload.get("verification"),
                    data=env.payload.get("data"),
                ))
        elif env.type is MessageType.STATE_SNAPSHOT:
            self.revision = int(env.payload.get("revision", self.revision))
            await self._fire(self.on_snapshot, StateSnapshot.from_dict(env.payload))
        elif env.type is MessageType.EVENT:
            await self._fire(self.on_event, env.payload)
        elif env.type is MessageType.RESYNC:
            await self._fire(self.on_resync, env.payload.get("sequence", 0))
        elif env.type is MessageType.ERROR:
            reason = env.payload.get("reason", "error")
            fut = self._pending.pop(env.payload.get("correlation_id", ""), None)
            if fut is not None and not fut.done():
                fut.set_exception(ClientError(reason))
            else:
                await self._fire(self.on_error, reason)

    async def _fire(self, callback, arg) -> None:
        if callback is None:
            return
        try:
            result = callback(arg)
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            log.exception("client callback error (redacted)")

    async def _heartbeat_loop(self) -> None:
        try:
            while self._ws is not None:
                await asyncio.sleep(self._heartbeat_interval)
                env = self._envelope(MessageType.HEARTBEAT, {})
                await self._ws.send(json.dumps(env.to_dict()))
        except (ConnectionClosed, WebSocketException):
            pass

    def _fail_pending(self, reason: str) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ClientError(reason))
        self._pending.clear()

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self._ws is not None:
            try:
                await self._ws.close(code=1000, reason="client_close")
            except Exception:
                pass
            self._ws = None
        self._fail_pending("client_closed")