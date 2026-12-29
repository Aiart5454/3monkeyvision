"""P1-3 launcher gate: `python -m threemonkey.app` must actually run —
pairing code on stdout, a real transport session reachable with it,
clean SIGINT shutdown, and honest failure text on unsupported hosts."""
from __future__ import annotations

import asyncio
import os
import re
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class AppLauncherGateTests(unittest.TestCase):

    def test_mock_launcher_pairs_and_serves(self):
        proc = subprocess.Popen(
            [sys.executable, "-m", "threemonkey.app", "--mock", "--port", "0"],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True,
        )
        url = code = None
        deadline = time.time() + 30
        assert proc.stdout is not None
        try:
            while time.time() < deadline and proc.poll() is None:
                line = proc.stdout.readline()
                if not line:
                    break
                m = re.search(r"transport: (ws://\S+)", line)
                if m:
                    url = m.group(1)
                m = re.search(r"pairing code \(one-time\): (\w+)", line)
                if m:
                    code = m.group(1)
                if url and code:
                    break
            self.assertIsNotNone(url, "launcher never printed the transport URL")
            self.assertIsNotNone(code, "launcher never printed a pairing code")
            if not url or not code:
                self.fail("launcher output missing transport URL or pairing code")

            async def observe_once():
                from threemonkey.transport.client import HostClient
                client = HostClient(url, pairing_code=code)
                got_snapshot = asyncio.Event()
                client.on_snapshot = lambda _s: got_snapshot.set()
                await client.connect()
                try:
                    await asyncio.wait_for(got_snapshot.wait(), timeout=10)
                finally:
                    await client.close()

            asyncio.run(asyncio.wait_for(observe_once(), timeout=25))
        finally:
            if proc.poll() is None:
                if os.name == "nt":
                    # Windows: SIGINT суб-процессу не доставляется, а app на
                    # proactor-цикле не имеет add_signal_handler — проверяем
                    # только что процесс корректно завершается по terminate()
                    proc.terminate()
                else:
                    proc.send_signal(signal.SIGINT)
            try:
                rc = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                self.fail("launcher did not exit within 15s of shutdown signal")
        if os.name != "nt":
            self.assertEqual(rc, 0, "launcher must shut down cleanly on SIGINT")

    def test_help_exits_zero(self):
        proc = subprocess.run(
            [sys.executable, "-m", "threemonkey.app", "--help"],
            cwd=str(REPO), capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--mock", proc.stdout)

    def test_unsupported_host_fails_with_clear_text(self):
        if os.name == "nt":
            # The gate is about headless LINUX: on Windows runners the app
            # has a real session and keeps serving, so it never "fails with
            # clear text" — that behaviour is not applicable here (CI saw a
            # 60s timeout instead).
            self.skipTest("headless-host gate is Linux-only")
        env = dict(os.environ)
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        proc = subprocess.run(
            [sys.executable, "-m", "threemonkey.app", "--port", "0"],
            cwd=str(REPO), capture_output=True, text=True, timeout=60, env=env)
        self.assertNotEqual(proc.returncode, 0,
                            "real mode must not pretend to work headless")
        self.assertTrue(proc.stderr.strip(),
                        "failure must carry clear human-readable text")
        self.assertNotIn("Traceback", proc.stderr,
                         "no raw tracebacks for expected failures")

    def test_continuous_uptime_60s(self):
        """Audit P0-1: the host must NOT exit on the 0.5s poll timeout.

        The old bug: `except asyncio.TimeoutError` wrapped the whole while
        loop, so the first wait_for tick killed the server after 500 ms.
        Soak gate: keep the mock host up for 60 s, re-verify the transport
        at t=1s/30s/60s, then require a clean SIGINT shutdown.
        Run explicitly: THREEMONKEY_SOAK=1 python -m unittest
        tests.test_app_launcher.AppLauncherGateTests.test_continuous_uptime_60s
        """
        if os.environ.get("THREEMONKEY_SOAK") != "1":
            self.skipTest("60s soak gate; run with THREEMONKEY_SOAK=1")
        proc = subprocess.Popen(
            [sys.executable, "-m", "threemonkey.app", "--mock", "--port", "0"],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True,
        )
        url = code = None
        deadline = time.time() + 30
        assert proc.stdout is not None
        try:
            while time.time() < deadline and proc.poll() is None:
                line = proc.stdout.readline()
                if not line:
                    break
                m = re.search(r"transport: (ws://\S+)", line)
                if m:
                    url = m.group(1)
                m = re.search(r"pairing code \(one-time\): (\w+)", line)
                if m:
                    code = m.group(1)
                if url and code:
                    break
            self.assertIsNotNone(url, "launcher never printed the transport URL")
            self.assertIsNotNone(code, "launcher never printed a pairing code")
            assert url is not None and code is not None  # narrow for pyright

            async def observe_once():
                from threemonkey.transport.client import HostClient
                client = HostClient(url, pairing_code=code)
                got_snapshot = asyncio.Event()
                client.on_snapshot = lambda _s: got_snapshot.set()
                await client.connect()
                try:
                    await asyncio.wait_for(got_snapshot.wait(), timeout=10)
                finally:
                    await client.close()

            start = time.time()
            # t=1s: alive and serving right after startup (one-time code).
            self.assertIsNone(proc.poll(), "host died within the first second")
            asyncio.run(asyncio.wait_for(observe_once(), timeout=25))
            # Soak across the old 500 ms death window and beyond.
            while time.time() - start < 60:
                self.assertIsNone(
                    proc.poll(),
                    f"host exited after {time.time() - start:.1f}s "
                    "(poll-timeout regression)")
                time.sleep(1)
            # t=60s: still up and still listening (the one-time pairing
            # code is spent, so probe the TCP listener instead of auth).
            import socket as _socket
            _scheme, _, hostport = url.partition("://")
            host, port_s = hostport.rsplit(":", 1)
            with _socket.create_connection((host, int(port_s)), timeout=5):
                pass
            self.assertGreaterEqual(time.time() - start, 60)
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
            try:
                rc = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                self.fail("soaked host did not exit within 15s of SIGINT")
        self.assertEqual(rc, 0, "soaked host must shut down cleanly on SIGINT")


if __name__ == "__main__":
    unittest.main()

class NoConsoleBannerTests(unittest.TestCase):
    """Windowed build: sys.stdout is None or a broken handle — _say must
    not raise (OSError EINVAL in the installed exe crashed the host)."""

    def test_say_without_stdout_is_silent(self):
        import sys
        from threemonkey import app as app_mod
        old = sys.stdout
        sys.stdout = None
        try:
            app_mod._say("3monkey_vision host")
        finally:
            sys.stdout = old

    def test_say_with_broken_stdout_does_not_raise(self):
        import sys
        from threemonkey import app as app_mod

        class Broken:
            def write(self, *_a):
                raise OSError(22, "Invalid argument")
            def flush(self):
                raise OSError(22, "Invalid argument")

        old = sys.stdout
        sys.stdout = Broken()
        try:
            app_mod._say("pairing")
        finally:
            sys.stdout = old

