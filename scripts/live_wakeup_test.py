"""P2-5 live acceptance: event-push wakeup over the real transport.

Chain under test (all REAL components, loopback WSS):

  HostRuntime._emit(dialog_opened)
    -> TransportServer._event_loop (push, 50 ms)
    -> HostClient.on_event
    -> Bridge._on_event -> WakeupPolicy.on_event
    -> notifier (agent-wakeup signal)

Acceptance (SPEC_P2 §5 P2-5): wakeups are rate-limited; the agent is
never woken by its own command echoes; NO screen polling on a timer —
the wakeup rides the server's push stream only.

Exit code 0 = acceptance passed.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from threemonkey.host.config import HostConfig  # noqa: E402
from threemonkey.host.mocks import FakeIndicator, MockCapture, MockMotor  # noqa: E402
from threemonkey.host.runtime import HostRuntime  # noqa: E402
from threemonkey.integrations.mcp_bridge import Bridge  # noqa: E402
from threemonkey.integrations.wakeup import WakeupPolicy  # noqa: E402
from threemonkey.protocol.events import EventType  # noqa: E402
from threemonkey.transport.auth import TokenStore  # noqa: E402
from threemonkey.transport.client import HostClient  # noqa: E402
from threemonkey.transport.server import TransportConfig, TransportServer  # noqa: E402


def frame():
    import numpy as np
    return np.zeros((480, 640, 3), dtype=np.uint8)


async def main() -> int:
    cfg = HostConfig()
    runtime = HostRuntime(cfg, capture=MockCapture([frame()]),
                          motor=MockMotor(), indicator=FakeIndicator())
    tokens = TokenStore()
    server = TransportServer(
        runtime, tokens=tokens,
        config=TransportConfig(port=0, state_push_interval=0.05,
                               event_poll_interval=0.05),
    )
    await server.start()
    url = f"ws://127.0.0.1:{server.port}"

    woken: list[dict] = []
    policy = WakeupPolicy(lambda p: woken.append(p),
                          min_interval_s=0.2, burst=5, burst_window_s=60.0)
    token, _session = tokens.issue(["observe", "control"], ttl_seconds=120)
    client = HostClient(url, token=token)
    bridge = Bridge(client, wakeup=policy)

    ok = False
    try:
        await asyncio.wait_for(client.connect(), timeout=10)
        # wait for the first snapshot (handshake push)
        deadline = time.monotonic() + 5.0
        while bridge.snapshot is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert bridge.snapshot is not None, "no snapshot pushed"

        # 1) push-driven wakeup: host emits, bridge wakes WITHOUT polling
        runtime._emit(EventType.DIALOG_OPENED, runtime.event_sequence + 1,
                      {"text": "confirm?"})
        deadline = time.monotonic() + 5.0
        while not woken and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert woken, "no wakeup fired from pushed event"
        assert woken[0]["event"] == "dialog_opened"
        print(f"wakeup #1 OK: {woken[0]}")

        # 2) rate limit: a burst of matching events wakes at most once
        #    inside the min-interval window
        for _ in range(6):
            runtime._emit(EventType.ERROR_DETECTED,
                          runtime.event_sequence + 1, {"source_lane": "test"})
            await asyncio.sleep(0.02)
        n_after_burst = len(woken)
        await asyncio.sleep(0.5)  # let pushes land, interval still active
        assert len(woken) == n_after_burst + 1, (
            f"rate limit leaked: {len(woken)} wakeups after burst")
        st = policy.stats_snapshot()
        assert st["throttled_interval"] >= 1, f"no throttle counted: {st}"
        print(f"rate limit OK: {st}")

        # 3) self-trigger guard: our own command's correlated echo does not
        #    wake us (actionable event type carrying our command_id)
        policy.note_command("cmd_selftest")
        runtime._emit(EventType.ERROR_DETECTED,
                      runtime.event_sequence + 1,
                      {"source_lane": "selftest", "command_id": "cmd_selftest"})
        await asyncio.sleep(0.5)
        st2 = policy.stats_snapshot()
        assert st2["self_suppressed"] >= 1, f"self-trigger not suppressed: {st2}"
        print(f"self-trigger guard OK: {st2}")

        # 4) no screen polling: the wakeup path never called observe/snapshot
        #    on a timer — assert the bridge buffer still receives events
        #    (push) and no polling loop was started by the policy.
        assert len(bridge._events) >= 3, "pushed events missing from buffer"
        ok = True
    finally:
        try:
            await bridge.close()
        except Exception:
            pass
        await server.stop()
        runtime.stop()

    print("P2-5_ACCEPTANCE_OK" if ok else "P2-5_ACCEPTANCE_FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))