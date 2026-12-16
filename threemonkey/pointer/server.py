"""Pointer-lane server: speaks the Dexter-1 VLA wire protocol natively.

Message flow mirrors the upstream dexter_server/session.py connection state
machine (see _protocol/PROVENANCE.md):

    config        -> server_config
    view          -> view_set (capture = wanted; no served grids to fit)
    warmup        -> warmup_done (no probe: no compiled grids to warm)
    session_begin -> session_ready
    instruction   -> (stored per session)
    obs           -> obs_ack; when request=True: ground the latest frame with
                     the backend, synthesize a move+click chunk -> actions
    session_end   -> session_ended

Auth: optional shared key via `Authorization: Bearer <key>` on the upgrade
request (constant-time compare), close code 4401 on mismatch — same scheme
as upstream. Route is /ws; other paths are refused with 4404.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import time
from dataclasses import dataclass

import websockets

from threemonkey.pointer import _protocol as p
from threemonkey.pointer.runner import ChunkConfig, bbox_center, synthesize_click_chunk

log = logging.getLogger("threemonkey.pointer")

MODEL_NAME = "florence2-pointer-v1"
WEBSOCKET_ROUTE = "/ws"
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
PING_INTERVAL_S = 20.0
NOT_FOUND = 4404
# Upstream play numbers: button threshold 0.5, no cursor deadzone,
# scroll threshold 0.5, scroll gain 1.0 (dexter_server/config.py).
PLAY_NUMBERS = p.PlayNumbers(0.5, 0.0, 0.5, 1.0)


@dataclass(frozen=True)
class ServerTuning:
    control_hz: int = 30
    chunk_size: int = 30
    history_stride: int = 1
    click_hold_ms: int = 60


@dataclass
class _Session:
    session_id: str
    instruction: str | None = None
    instruction_frame_id: int = 0


def _bearer(ws) -> str | None:
    request = getattr(ws, "request", None)
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    value = headers.get("authorization") or headers.get("Authorization")
    if not value:
        return None
    parts = value.split()
    return parts[-1] if parts else None


def _request_path(ws) -> str | None:
    request = getattr(ws, "request", None)
    return getattr(request, "path", None)


class PointerServer:
    def __init__(
        self,
        backend,
        tuning: ServerTuning | None = None,
        key: str | None = None,
    ):
        if key == "":
            raise ValueError("the key must be None or a non-empty string")
        self.backend = backend
        self.tuning = tuning or ServerTuning()
        self.key = key

    async def serve(self, host: str = "127.0.0.1", port: int = 8765) -> None:
        """Start serving and run until cancelled/interrupted."""
        async with websockets.serve(
            self._handler,
            host,
            port,
            max_size=MAX_MESSAGE_BYTES,
            ping_interval=PING_INTERVAL_S,
        ):
            log.info("pointer lane on ws://%s:%d%s", host, port, WEBSOCKET_ROUTE)
            await asyncio.Future()

    async def start(self, host: str = "127.0.0.1", port: int = 8765):
        """Start serving without blocking; returns the websockets server object."""
        return await websockets.serve(
            self._handler,
            host,
            port,
            max_size=MAX_MESSAGE_BYTES,
            ping_interval=PING_INTERVAL_S,
        )

    async def _handler(self, ws) -> None:
        path = _request_path(ws)
        if path is not None and path != WEBSOCKET_ROUTE:
            await ws.close(code=NOT_FOUND, reason="not found")
            return
        if self.key is not None:
            offered = _bearer(ws)
            if offered is None or not hmac.compare_digest(offered.encode(), self.key.encode()):
                await ws.close(code=p.CLOSE_KEY_REFUSED, reason="key refused")
                return
        session: _Session | None = None
        try:
            async for raw in ws:
                try:
                    msg = p.decode(raw)
                except ValueError as error:
                    log.warning("bad message: %s", error)
                    await ws.close(code=p.CLOSE_REFUSED, reason=str(error)[:123])
                    return
                if isinstance(msg, p.SessionMessage):
                    if msg.type is p.MessageType.SESSION_BEGIN:
                        session = _Session(msg.session_id)
                        await ws.send(
                            p.encode(p.SessionMessage(p.MessageType.SESSION_READY, msg.session_id))
                        )
                    elif msg.type is p.MessageType.SESSION_END:
                        await ws.send(
                            p.encode(
                                p.SessionMessage(p.MessageType.SESSION_ENDED, msg.session_id)
                            )
                        )
                        session = None
                    continue
                if isinstance(msg, p.SignalMessage):
                    if msg.type is p.MessageType.KEEPALIVE:
                        await ws.send(p.encode(p.SignalMessage(p.MessageType.KEEPALIVE)))
                    continue
                if isinstance(msg, p.ConfigMessage):
                    await ws.send(p.encode(self._server_config()))
                elif isinstance(msg, p.ViewMessage):
                    await ws.send(p.encode(self._view_reply(msg)))
                elif isinstance(msg, p.WarmupMessage):
                    await ws.send(p.encode(p.SignalMessage(p.MessageType.WARMUP_DONE)))
                elif isinstance(msg, p.InstructionMessage):
                    if session is not None and msg.session_id == session.session_id:
                        session.instruction = msg.text
                        session.instruction_frame_id = msg.frame_id
                    else:
                        log.warning(
                            "instruction for unknown session %r ignored", msg.session_id
                        )
                elif isinstance(msg, p.ObsMessage):
                    await ws.send(
                        p.encode(p.ObsAckMessage(msg.session_id, msg.frame_id))
                    )
                    if (
                        msg.request
                        and session is not None
                        and msg.session_id == session.session_id
                        and session.instruction
                        and msg.jpeg
                    ):
                        await self._fire(ws, session, msg)
                elif isinstance(msg, p.ViewSetMessage):
                    pass  # client acknowledging our view; nothing to do
                else:
                    log.warning("unexpected message type %r", type(msg).__name__)
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            log.debug("connection closed")

    def _server_config(self) -> p.ServerConfigMessage:
        schedule = p.ImageSchedule(
            self.tuning.chunk_size,
            1,  # images_per_request
            self.tuning.history_stride,
            image_on_every_capture=True,
        )
        combine = p.CombineRule(p.CombineRuleName.PLAY_STEPS, {})
        return p.ServerConfigMessage(
            self.tuning.control_hz, schedule, PLAY_NUMBERS, combine, model=MODEL_NAME
        )

    def _view_reply(self, msg: p.ViewMessage) -> p.Message:
        wanted = msg.wanted
        if wanted.w <= 0 or wanted.h <= 0 or wanted.x < 0 or wanted.y < 0:
            return p.ViewRefusedMessage(reason="invalid capture rect")
        # No served grids: accept the wanted rect as-is (upstream fit_target
        # returns the rect unchanged when the runner serves no grids).
        return p.ViewSetMessage(capture=wanted)

    async def _fire(self, ws, session: _Session, obs: p.ObsMessage) -> None:
        cfg = ChunkConfig(
            chunk_size=self.tuning.chunk_size,
            control_hz=self.tuning.control_hz,
            click_hold_ms=self.tuning.click_hold_ms,
        )
        cursor = (obs.state[0], obs.state[1])
        t0 = time.monotonic()
        try:
            result = await asyncio.to_thread(self.backend.ground, obs.jpeg, session.instruction)
        except Exception:
            log.exception("grounding failed")
            await ws.close(code=p.CLOSE_MODEL_FAILED, reason="grounding failed")
            return
        inference_ms = (time.monotonic() - t0) * 1000.0
        if result is None:
            log.info("no grounding for %r on frame %d", session.instruction, obs.frame_id)
            rows = ((cursor[0], cursor[1], 0.0, 0.0, 0.0),)
            step_status = p.StepStatus.IMPOSSIBLE
        else:
            rows = synthesize_click_chunk(cursor, bbox_center(result.box), cfg)
            step_status = None
        actions = p.ActionsMessage(
            session_id=session.session_id,
            rows=rows,
            first_frame_id=obs.frame_id + 1,
            read_frame_id=obs.frame_id,
            inference_ms=inference_ms,
            step_status=step_status,
        )
        await ws.send(p.encode(actions))