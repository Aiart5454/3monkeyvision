"""Offline integration tests for threemonkey/pointer/server.py.

Drives the real wire protocol (vendored msgpack messages) over a real
websocket with a fake grounding backend: full handshake, view, warmup,
session, instruction, obs -> actions, session end, plus key refusal and
the no-grounding (impossible) path. No torch, no model, no network.
"""
import io
import unittest

import msgpack
import websockets
from PIL import Image

from threemonkey.pointer import _protocol as p
from threemonkey.pointer.backend import GroundingResult
from threemonkey.pointer.server import MODEL_NAME, PointerServer, ServerTuning

TUNING = ServerTuning(control_hz=30, chunk_size=12, click_hold_ms=60)


def _jpeg(width: int = 64, height: int = 64) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(buf, format="JPEG")
    return buf.getvalue()


class FakeBackend:
    """Same surface as Florence2Backend.ground."""

    def __init__(self, box=(0.4, 0.4, 0.6, 0.6)):
        self.box = box
        self.calls: list[tuple[int, str]] = []

    def ground(self, jpeg: bytes, instruction: str) -> GroundingResult | None:
        self.calls.append((len(jpeg), instruction))
        if self.box is None:
            return None
        return GroundingResult(box=self.box, text="<loc_400><loc_400><loc_600><loc_600>", ms=1.0)


def _close_code(exc: BaseException) -> int | None:
    for attr in ("code",):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    rcva = getattr(exc, "rcva", None)
    return getattr(rcva, "code", None)


class PointerServerFlowTest(unittest.IsolatedAsyncioTestCase):
    async def _start(self, server: PointerServer) -> tuple[object, str]:
        ws_server = await server.start("127.0.0.1", 0)
        port = ws_server.sockets[0].getsockname()[1]
        self.addAsyncCleanup(ws_server.close)
        return ws_server, f"ws://127.0.0.1:{port}/ws"

    async def test_full_handshake_and_actions(self):
        backend = FakeBackend()
        server = PointerServer(backend, tuning=TUNING)
        _, url = await self._start(server)
        async with websockets.connect(url, max_size=16 * 1024 * 1024) as ws:
            # config -> server_config
            await ws.send(
                p.encode(p.ConfigMessage(package_version="test", platform=p.Platform.LINUX))
            )
            msg = p.decode(await ws.recv())
            self.assertIsInstance(msg, p.ServerConfigMessage)
            self.assertEqual(msg.control_hz, 30)
            self.assertEqual(msg.model, MODEL_NAME)
            self.assertEqual(msg.image_schedule.request_stride, 12)
            self.assertTrue(msg.image_schedule.image_on_every_capture)

            # view -> view_set (capture == wanted, no grids to fit)
            await ws.send(
                p.encode(p.ViewMessage(display=p.Rect(0, 0, 1920, 1080), wanted=p.Rect(0, 0, 1280, 720)))
            )
            msg = p.decode(await ws.recv())
            self.assertIsInstance(msg, p.ViewSetMessage)
            self.assertEqual(msg.capture, p.Rect(0, 0, 1280, 720))

            # warmup -> warmup_done
            await ws.send(p.encode(p.WarmupMessage(jpeg=_jpeg())))
            msg = p.decode(await ws.recv())
            self.assertIsInstance(msg, p.SignalMessage)
            self.assertIs(msg.type, p.MessageType.WARMUP_DONE)

            # session_begin -> session_ready
            await ws.send(p.encode(p.SessionMessage(p.MessageType.SESSION_BEGIN, "s1")))
            msg = p.decode(await ws.recv())
            self.assertIsInstance(msg, p.SessionMessage)
            self.assertIs(msg.type, p.MessageType.SESSION_READY)
            self.assertEqual(msg.session_id, "s1")

            # instruction
            await ws.send(
                p.encode(p.InstructionMessage(session_id="s1", text="Click the search field", frame_id=0))
            )

            # obs(request=True) -> obs_ack + actions
            await ws.send(
                p.encode(
                    p.ObsMessage(
                        session_id="s1",
                        jpeg=_jpeg(),
                        state=(0.5, 0.5, 0.0, 0.0, 0.0),
                        frame_id=7,
                        t=0.0,
                        request=True,
                    )
                )
            )
            ack = p.decode(await ws.recv())
            self.assertIsInstance(ack, p.ObsAckMessage)
            self.assertEqual(ack.frame_id, 7)

            actions = p.decode(await ws.recv())
            self.assertIsInstance(actions, p.ActionsMessage)
            self.assertEqual(actions.first_frame_id, 8)
            self.assertEqual(actions.read_frame_id, 7)
            self.assertEqual(len(actions.rows), 12)
            self.assertIsNone(actions.step_status)
            # target center of (0.4,0.4,0.6,0.6) is (0.5,0.5): press+release there
            pressed = [r for r in actions.rows if r[2] == 1.0]
            self.assertEqual(len(pressed), 2)  # 60 ms at 30 Hz
            for r in pressed:
                self.assertAlmostEqual(r[0], 0.5)
                self.assertAlmostEqual(r[1], 0.5)
            self.assertEqual(actions.rows[-1][2], 0.0)
            # backend saw the raw instruction text
            self.assertEqual(backend.calls[-1][1], "Click the search field")

            # session_end -> session_ended
            await ws.send(p.encode(p.SessionMessage(p.MessageType.SESSION_END, "s1")))
            msg = p.decode(await ws.recv())
            self.assertIsInstance(msg, p.SessionMessage)
            self.assertIs(msg.type, p.MessageType.SESSION_ENDED)

    async def test_no_grounding_returns_impossible(self):
        backend = FakeBackend(box=None)
        server = PointerServer(backend, tuning=TUNING)
        _, url = await self._start(server)
        async with websockets.connect(url, max_size=16 * 1024 * 1024) as ws:
            await ws.send(
                p.encode(p.ConfigMessage(package_version="test", platform=p.Platform.LINUX))
            )
            await ws.recv()
            await ws.send(p.encode(p.SessionMessage(p.MessageType.SESSION_BEGIN, "s1")))
            await ws.recv()
            await ws.send(
                p.encode(p.InstructionMessage(session_id="s1", text="Click nothing", frame_id=0))
            )
            await ws.send(
                p.encode(
                    p.ObsMessage(
                        session_id="s1",
                        jpeg=_jpeg(),
                        state=(0.25, 0.75, 0.0, 0.0, 0.0),
                        frame_id=3,
                        t=0.0,
                        request=True,
                    )
                )
            )
            await ws.recv()  # obs_ack
            actions = p.decode(await ws.recv())
            self.assertIsInstance(actions, p.ActionsMessage)
            self.assertIs(actions.step_status, p.StepStatus.IMPOSSIBLE)
            self.assertEqual(len(actions.rows), 1)
            self.assertAlmostEqual(actions.rows[0][0], 0.25)
            self.assertAlmostEqual(actions.rows[0][1], 0.75)

    async def test_key_refused(self):
        server = PointerServer(FakeBackend(), tuning=TUNING, key="***")
        _, url = await self._start(server)
        with self.assertRaises(websockets.exceptions.WebSocketException) as ctx:
            async with websockets.connect(url, max_size=1024 * 1024) as ws:
                await ws.send(
                    p.encode(p.ConfigMessage(package_version="test", platform=p.Platform.LINUX))
                )
                await ws.recv()
        self.assertEqual(_close_code(ctx.exception), p.CLOSE_KEY_REFUSED)

    async def test_key_accepted_with_bearer(self):
        server = PointerServer(FakeBackend(), tuning=TUNING, key="***")
        _, url = await self._start(server)
        headers = {"Authorization": "***"}
        async with websockets.connect(url, max_size=16 * 1024 * 1024, additional_headers=headers) as ws:
            await ws.send(
                p.encode(p.ConfigMessage(package_version="test", platform=p.Platform.LINUX))
            )
            msg = p.decode(await ws.recv())
            self.assertIsInstance(msg, p.ServerConfigMessage)

    async def test_bad_protocol_version_refused(self):
        server = PointerServer(FakeBackend(), tuning=TUNING)
        _, url = await self._start(server)
        async with websockets.connect(url, max_size=1024 * 1024) as ws:
            raw = msgpack.packb(
                {"type": "config", "package_version": "x", "platform": "linux", "protocol_version": 999}
            )
            await ws.send(raw)
            with self.assertRaises(websockets.exceptions.WebSocketException) as ctx:
                await ws.recv()
            self.assertEqual(_close_code(ctx.exception), p.CLOSE_REFUSED)


if __name__ == "__main__":
    unittest.main()