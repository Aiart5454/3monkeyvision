# PyInstaller spec for the 3monkey_vision host supervisor (onedir).
# Build ONLY on Windows (Python 3.12 x64): pyinstaller packaging\windows\host.spec
# headless CV deps only — never mix opencv-python and opencv-python-headless
# in one environment (spec §35); GUI stays Tk + Pillow (desktop/viewer.py).

# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_submodules

# SPECPATH = packaging\windows\; the repo root is two levels up.
# Relative script paths resolve against the spec dir, not cwd — anchor them.
ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))

block_cipher = None

a = Analysis(
    # _entry.py wrapper: PyInstaller runs the entry top-level, so the
    # relative imports inside threemonkey.app would fail without it.
    [os.path.join(ROOT, "threemonkey", "_entry.py")],
    pathex=[ROOT],
    binaries=[],
    datas=[],
    hiddenimports=[
        "threemonkey.app",
        "threemonkey.host.runtime",
        "threemonkey.host.commands",
        "threemonkey.host.config",
        "threemonkey.host.mocks",
        "threemonkey.io.factory",
        "threemonkey.io.mss_capture",
        "threemonkey.io.windows_pointer",
        "threemonkey.perception.pipeline",
        "threemonkey.transport.server",
        "threemonkey.transport.client",
        "threemonkey.transport.auth",
        "msgpack",
        "websockets",
    ] + collect_submodules("threemonkey"),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["torch", "transformers", "tkinter"],
    noarchive=False,
    cipher=block_cipher,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="3monkey_vision",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,  # supervisor runs in a terminal; GUI viewer is separate
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="3monkey_vision",
)