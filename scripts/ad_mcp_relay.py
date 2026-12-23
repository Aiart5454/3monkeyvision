"""3monkeyvision agent-desktop MCP relay (P2-1).

Runs in the laptop's CONSOLE session (scheduled task), bridges MCP stdio of
`agent-desktop mcp` to a localhost TCP port so the agent side (server) can
drive it over an SSH tunnel. UIA only sees windows from the console session,
hence the relay instead of spawning the server directly over SSH.

Protocol: raw JSON-RPC lines, one message per line, per TCP connection a
fresh `agent-desktop mcp` child is spawned (refs are session-scoped anyway).
Binds 127.0.0.1 only — remote access goes through `ssh -L`.
"""
from __future__ import annotations

import os
import socket
import socketserver
import subprocess
import sys
import threading

EXE = os.path.expandvars(r"%USERPROFILE%\3monkeyvision\agent-desktop\agent-desktop.exe")
PORT = int(os.environ.get("AD_MCP_PORT", "8877"))


def _pipe(src, dst, close_dst_on_eof=True):
    try:
        for line in src:
            dst.write(line)
            dst.flush()
    except Exception:
        pass
    finally:
        if close_dst_on_eof:
            try:
                dst.close()
            except Exception:
                pass


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        conn = self.request
        conn.settimeout(None)
        f = conn.makefile("rwb", buffering=0)
        try:
            proc = subprocess.Popen(
                [EXE, "mcp"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            f.write(f'{{"jsonrpc":"2.0","error":{{"message":"spawn failed: {e}"}}}}\n'.encode())
            return
        t1 = threading.Thread(target=_pipe, args=(proc.stdout, f), daemon=True)
        t2 = threading.Thread(target=_pipe, args=(f, proc.stdin), daemon=True)
        t1.start()
        t2.start()
        t2.join()  # client disconnected -> stdin closed -> child exits
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        try:
            f.close()
        except Exception:
            pass


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    if not os.path.exists(EXE):
        print(f"agent-desktop not found at {EXE}", file=sys.stderr)
        sys.exit(1)
    srv = _Server(("127.0.0.1", PORT), _Handler)
    print(f"agent-desktop MCP relay listening on 127.0.0.1:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()