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
                proc.send_signal(signal.SIGINT)
            try:
                rc = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                self.fail("launcher did not exit within 15s of SIGINT")
        self.assertEqual(rc, 0, "launcher must shut down cleanly on SIGINT")

    def test_help_exits_zero(self):
        proc = subprocess.run(
            [sys.executable, "-m", "threemonkey.app", "--help"],
            cwd=str(REPO), capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--mock", proc.stdout)

    def test_unsupported_host_fails_with_clear_text(self):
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


if __name__ == "__main__":
    unittest.main()