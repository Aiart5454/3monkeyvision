# PyInstaller spec for the agent-side MCP bridge (audit P0-7: installers
# ship an autonomous agent-connect package next to the host app).
# The bridge is a stdio MCP server connecting OUT to the host transport;
# credentials come only from env (THREEMONKEY_URL + token or pairing code).
# Build on Windows AFTER host.spec:
#   pyinstaller packaging\windows\bridge.spec

# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))

block_cipher = None

a = Analysis(
    [os.path.join(ROOT, "threemonkey", "_bridge_entry.py")],
    pathex=[ROOT],
    binaries=[],
    datas=[],
    hiddenimports=[
        "threemonkey.integrations.mcp_bridge",
        "threemonkey.transport.client",
        "threemonkey.protocol.base",
        "threemonkey.protocol.commands",
        "msgpack",
        "websockets",
        "mcp",
    ] + collect_submodules("threemonkey.integrations"),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["torch", "transformers", "tkinter", "cv2", "numpy"],
    noarchive=False,
    cipher=block_cipher,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="3monkey_mcp_bridge",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,  # stdio MCP server: must keep stdout for the protocol
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="3monkey_mcp_bridge",
)