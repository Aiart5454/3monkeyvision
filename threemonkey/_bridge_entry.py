"""PyInstaller entry point for the agent-side MCP bridge (audit P0-7: the
installers ship an autonomous agent-connect package next to the host app).

The bridge is a stdio MCP server that connects OUT to the host transport;
it never injects input itself. Credentials come only from the environment
(THREEMONKEY_URL + THREEMONKEY_TOKEN or THREEMONKEY_PAIRING_CODE).
"""

from threemonkey.integrations.mcp_bridge import main

if __name__ == "__main__":
    raise SystemExit(main())