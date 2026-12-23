# -*- coding: utf-8 -*-
"""agent-desktop integration for 3monkeyvision (P2-1).

agent-desktop (Windows UIA adapter) runs on the target laptop inside the
console session — UIA cannot see windows from an SSH/service session. The
laptop-side relay (scripts/ad_mcp_relay.py, scheduled task `3mv_relay`)
bridges the agent-desktop stdio MCP server to 127.0.0.1:8877.

This client talks MCP JSON-RPC over a TCP connection (usually reached via
`ssh -L 18877:127.0.0.1:8877 <laptop>`), so the agent side can observe and
act on the laptop desktop *without screenshots*: snapshot -> find by name
-> click ref. All tool replies arrive as structuredContent JSON.

Usage:
    from threemonkey.integrations.agent_desktop import AgentDesktopBridge
    with AgentDesktopBridge.connect() as ad:
        ad.call("desktop_launch", {"target": "calc.exe", "activate": True})
        snap = ad.call("desktop_snapshot", {"app": "CalculatorApp"})
        hit = ad.find_by_name("Один", app="CalculatorApp")
        ad.click(hit["ref"])
"""
from __future__ import annotations

import json
import socket
import subprocess
import time
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18877          # local end of the SSH tunnel
RELAY_PORT = 8877             # laptop-side relay
LAPTOP_SSH = "артём@100.125.42.0"


class AgentDesktopError(RuntimeError):
    pass


class AgentDesktopBridge:
    """Minimal MCP stdio-over-TCP client for the agent-desktop relay."""

    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._file = sock.makefile("rwb", buffering=0)
        self._id = 0
        self._tunnel: subprocess.Popen | None = None
        self._initialize()

    # ---- lifecycle -----------------------------------------------------
    @classmethod
    def connect(cls, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                timeout: float = 20.0) -> "AgentDesktopBridge":
        sock = socket.create_connection((host, port), timeout=timeout)
        return cls(sock)

    @classmethod
    def with_tunnel(cls, laptop: str = LAPTOP_SSH,
                    local_port: int = DEFAULT_PORT) -> "AgentDesktopBridge":
        """Open an SSH tunnel to the laptop relay, then connect through it."""
        tunnel = subprocess.Popen(
            ["ssh", "-o", "ConnectTimeout=8", "-o", "ExitOnForwardFailure=yes",
             "-N", "-L", f"{local_port}:127.0.0.1:{RELAY_PORT}", laptop],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(20):
            try:
                sock = socket.create_connection(("127.0.0.1", local_port),
                                                timeout=2)
                break
            except OSError:
                time.sleep(0.5)
        else:
            tunnel.kill()
            raise AgentDesktopError("cannot reach relay through tunnel")
        bridge = cls(sock)
        bridge._tunnel = tunnel  # keep alive; closed with the bridge
        return bridge

    def close(self) -> None:
        try:
            self._file.close()
        finally:
            self._sock.close()
        tunnel = getattr(self, "_tunnel", None)
        if tunnel is not None:
            tunnel.kill()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---- MCP plumbing ----------------------------------------------------
    def _initialize(self) -> None:
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "3monkeyvision", "version": "0.1"},
        })
        self._notify("notifications/initialized")

    def _send(self, msg: dict) -> None:
        self._file.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())

    def _notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method,
                    **({"params": params} if params else {})})

    def _request(self, method: str, params: dict) -> dict:
        self._id += 1
        req_id = self._id
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method,
                    "params": params})
        deadline = time.monotonic() + 60
        buf = b""
        while time.monotonic() < deadline:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == req_id:
                    if "error" in msg:
                        raise AgentDesktopError(str(msg["error"]))
                    return msg.get("result", {})
            self._sock.settimeout(max(1.0, deadline - time.monotonic()))
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                raise AgentDesktopError("relay closed the connection")
            buf += chunk
        raise AgentDesktopError(f"timeout waiting for {method} reply")

    # ---- agent-desktop surface --------------------------------------------
    def call(self, tool: str, arguments: dict | None = None) -> Any:
        """Call an agent-desktop tool; return structuredContent (or text)."""
        result = self._request("tools/call", {
            "name": tool, "arguments": arguments or {}})
        if result.get("isError"):
            raise AgentDesktopError(json.dumps(result, ensure_ascii=False))
        sc = result.get("structuredContent")
        if sc is not None:
            if not sc.get("ok", True):
                raise AgentDesktopError(json.dumps(sc, ensure_ascii=False))
            return sc
        text = "".join(c.get("text", "") for c in result.get("content", []))
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text

    def tools(self) -> list[dict]:
        return self._request("tools/list", {}).get("tools", [])

    # convenience wrappers used by acceptance tests -------------------------
    def snapshot(self, app: str | None = None, **kw) -> dict:
        args = dict(kw)
        if app:
            args["app"] = app
        return self.call("desktop_snapshot", args)

    def find_by_name(self, name: str, app: str | None = None,
                     **kw) -> dict | None:
        args = dict(kw)
        args["name"] = name
        if app:
            args["app"] = app
        data = self.call("desktop_find", args)
        if isinstance(data, dict) and "data" in data:
            data = data["data"]          # unwrap structuredContent envelope
        if isinstance(data, dict) and "matches" in data:
            hits = data["matches"]
        else:
            hits = data if isinstance(data, list) else []
        return hits[0] if hits else None

    def click(self, ref: str) -> dict:
        return self.call("desktop_click", {"ref_id": ref})