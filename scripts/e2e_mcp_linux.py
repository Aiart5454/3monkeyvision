#!/usr/bin/env python3
"""Real end-to-end test on Ubuntu (audit P0-8, Linux leg).

Chain under test — the INSTALLED artifact, not the repo:
  3monkey-vision-host (--mock)  ->  TLS/WebSocket transport  ->
  3monkey-mcp-bridge (stdio MCP server)  ->  MCP client (this script).

The client performs the audit scenario: list tools, observe the desktop,
read state, click a mock element, poll events. With --mock the motor lane
is a recording backend, so no real input is injected anywhere.

Usage (on a machine where the .deb is installed):
  python3 scripts/e2e_mcp_linux.py
Exits 0 with E2E_OK, non-zero with a clear reason otherwise.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time

BRIDGE = os.environ.get("E2E_BRIDGE", "/usr/bin/3monkey-mcp-bridge")
HOST = os.environ.get("E2E_HOST", "/usr/bin/3monkey-vision-host")


def _fail(msg: str) -> None:
    print(f"E2E_FAIL: {msg}", flush=True)
    sys.exit(1)


def start_host() -> tuple[subprocess.Popen, str, str]:
    proc = subprocess.Popen(
        [HOST, "--mock", "--port", "0"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.time() + 30
    out = ""
    url = code = ""
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                _fail(f"host exited early (code {proc.returncode}): {out}")
            continue
        out += line
        if not url:
            m = re.search(r"transport:\s+(ws://\S+)", line)
            if m:
                url = m.group(1)
        if url and not code:
            # the code line follows the transport line — check every line
            m2 = re.search(r"pairing code \(one-time\):\s+([0-9a-f]+)", out)
            if m2:
                code = m2.group(1)
        if url and code:
            return proc, url, code
    proc.kill()
    _fail("host did not print transport URL + pairing code in 30s")


async def run_client(url: str, code: str) -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=BRIDGE,
        env={"THREEMONKEY_URL": url, "THREEMONKEY_PAIRING_CODE": code,
             "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
             "HOME": os.environ.get("HOME", "/root")},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            expected = {"observe", "get_state", "poll_events", "click",
                        "type_text", "hotkey", "stop", "pause", "resume"}
            if not expected.issubset(names):
                _fail(f"MCP tools missing: {expected - names}")

            obs = json.loads((await session.call_tool("observe", {})).content[0].text)
            if obs.get("ok") is not True:
                _fail(f"observe failed: {obs}")
            elements = obs.get("result", {}).get("elements", [])

            state = json.loads((await session.call_tool("get_state", {})).content[0].text)
            if state.get("ok") is not True:
                _fail(f"get_state failed: {state}")

            clicked = None
            if elements:
                eid = elements[0].get("id") or elements[0].get("element_id")
                res = json.loads((await session.call_tool(
                    "click", {"element_id": eid})).content[0].text)
                clicked = {"element_id": eid, "result": res}
                if res.get("ok") is not True:
                    _fail(f"click failed: {res}")

            ev = json.loads((await session.call_tool("poll_events", {})).content[0].text)
            if ev.get("ok") is not True:
                _fail(f"poll_events failed: {ev}")

            pause = json.loads((await session.call_tool("pause", {})).content[0].text)
            resume = json.loads((await session.call_tool("resume", {})).content[0].text)
            if pause.get("ok") is not True or resume.get("ok") is not True:
                _fail(f"pause/resume failed: {pause} / {resume}")

            return {"tools": sorted(names), "elements": len(elements),
                    "clicked": clicked, "events": ev.get("result", {})}


def main() -> int:
    if not os.path.exists(HOST) or not os.path.exists(BRIDGE):
        _fail("installers not found — is the .deb installed?")
    host_proc, url, code = start_host()
    result: dict = {}
    try:
        result = asyncio.run(asyncio.wait_for(run_client(url, code), timeout=60))
    except Exception as exc:
        host_proc.send_signal(signal.SIGTERM)
        _fail(f"client chain error: {exc!r}")
    host_proc.send_signal(signal.SIGTERM)
    try:
        host_proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        host_proc.kill()
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    print("E2E_OK", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())