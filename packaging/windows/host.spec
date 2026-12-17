# PyInstaller spec for the 3monkey_vision desktop app (onedir, GUI + host).
# Audit P0-7 (18.12.2026): the installer ships the graphical interface AND
# the host runtime in ONE artifact — the transport server auto-starts inside
# the window (desktop/main_window.py), the user never runs them separately.
# Build ONLY on Windows (Python 3.12 x64):
#   pyinstaller packaging\windows\host.spec
# Headless CV deps only — never mix opencv-python and opencv-python-headless
# in one environment (spec §35). GUI is Tk + Pillow.

# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# SPECPATH = packaging\windows\; the repo root is two levels up.
# Relative script paths resolve against the spec dir, not cwd — anchor them.
ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))

block_cipher = None

# RapidOCR ships its default PP-OCR models inside the package; the eslav
# PP-OCRv5 rec model (Apache-2.0) is vendored under packaging/models/ and
# merged into the same bundle — no runtime download, no manual model step
# (audit: zero configuration, works offline).
datas = collect_data_files("rapidocr")
VENDORED = os.path.join(ROOT, "packaging", "models")
if os.path.isdir(VENDORED):
    for _f in sorted(os.listdir(VENDORED)):
        if _f.endswith(".onnx"):
            datas.append((os.path.join(VENDORED, _f), os.path.join("rapidocr", "models")))

a = Analysis(
    # _gui_entry.py: GUI + auto-started host transport (single entry point).
    [os.path.join(ROOT, "threemonkey", "_gui_entry.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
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
        "threemonkey.perception.ocr",
        "threemonkey.transport.server",
        "threemonkey.transport.client",
        "threemonkey.transport.auth",
        "threemonkey.transport.tls",
        "desktop.main_window",
        "desktop.viewer",
        "msgpack",
        "websockets",
        "mss",
        "cv2",
        "rapidocr",
        "onnxruntime",
        "PIL",
        "cryptography",
    ] + collect_submodules("threemonkey") + collect_submodules("desktop"),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["torch", "transformers"],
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
    console=False,  # desktop app: windowed, no terminal companion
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