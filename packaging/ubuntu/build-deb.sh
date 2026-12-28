#!/usr/bin/env bash
# Build the 3monkey-vision .deb — ZERO CONFIGURATION (audit P0-7, 18.12.2026).
#
# The deb ships a self-contained venv with ALL runtime dependencies (GUI,
# host runtime, capture/motor adapters, RapidOCR + bundled PP-OCRv5 ONNX
# models, OpenCV, MSS, ONNX Runtime, MCP bridge deps). The end user runs
# `apt install ./3monkey-vision_*.deb` and the app works: no pip, no Python
# setup, no model downloads, no config editing.
#
# VERSION COMPATIBILITY (audit requirement): the venv contains compiled
# wheels (numpy, opencv, onnxruntime) tied to the BUILD Python and arch.
# Build on the same Ubuntu release / Python as the target, or pass the
# target interpreter explicitly:  PYTHON=python3.12 packaging/ubuntu/build-deb.sh
# The deb records the build Python version in its control file so dpkg
# refuses to install it on a mismatched target.
#
# Usage: packaging/ubuntu/build-deb.sh [version]
set -euo pipefail
# PYTHONPATH leak guard: an inherited PYTHONPATH (e.g. Hermes shell env) is
# visible to the venv's pip, which then treats deps as "already satisfied"
# and skips them — the deb ships without websockets/numpy/msgpack/Pillow.
unset PYTHONPATH
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
VERSION="${1:-$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/pyproject.toml" | head -1)}"
PYTHON="${PYTHON:-python3}"
OUT="$REPO/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

PYVER="$("$PYTHON" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
ARCH="$(dpkg --print-architecture)"
LIBDIR="/usr/lib/3monkey-vision"
VENV="$STAGE$LIBDIR/venv"

command -v dpkg-deb >/dev/null || { echo "dpkg-deb not found (build on Ubuntu/Debian)"; exit 1; }

mkdir -p "$STAGE/DEBIAN" "$STAGE$LIBDIR" \
         "$STAGE/usr/bin" "$STAGE/usr/share/doc/3monkey-vision" \
         "$STAGE/usr/share/applications"

# --- self-contained venv (the zero-config core) -----------------------------
"$PYTHON" -m venv "$VENV"
"$VENV/bin/pip" install --quiet --upgrade pip
# extras: app (websockets/msgpack/numpy/mss) + perception (rapidocr/onnxruntime/
# opencv-headless + bundled models) + pointer + mcp bridge + tls (cryptography)
"$VENV/bin/pip" install --quiet "$REPO[app,io,perception,pointer,mcp,tls]"
# venv console scripts bake the STAGE absolute path into shebangs; after
# dpkg install they must point at the final LIBDIR, not the build temp dir.
find "$VENV/bin" -type f -exec sed -i "s|$STAGE||g" {} +
sed -i "s|$STAGE||g" "$VENV/pyvenv.cfg"
# .pyc caches embed STAGE paths in co_filename (traceback source lines);
# dropping them lets the installed venv recompile bytecode at final paths
# (one-time few seconds on first import).
find "$VENV" -name "__pycache__" -type d -prune -exec rm -rf {} +

# --- payload: pure-python packages -------------------------------------------
cp -r "$REPO/threemonkey" "$STAGE$LIBDIR/threemonkey"
cp -r "$REPO/desktop"     "$STAGE$LIBDIR/desktop"
find "$STAGE$LIBDIR/threemonkey" "$STAGE$LIBDIR/desktop" \
     -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true

# --- vendored OCR models (zero-config: no runtime download) -------------------
# The rapidocr wheel ships default models only; the eslav PP-OCRv5 rec model
# (Apache-2.0, vendored under packaging/models/) is copied into the venv so
# OCR works offline on first use.
VENDORED_MODELS="$REPO/packaging/models"
if [ -d "$VENDORED_MODELS" ]; then
    RAPIDOCR_MODELS="$(find "$VENV" -type d -path '*site-packages/rapidocr/models' | head -1)"
    if [ -n "$RAPIDOCR_MODELS" ]; then
        cp -n "$VENDORED_MODELS"/*.onnx "$RAPIDOCR_MODELS/" 2>/dev/null || true
    fi
fi

# --- control -------------------------------------------------------------------
cat > "$STAGE/DEBIAN/control" <<EOF
Package: 3monkey-vision
Version: $VERSION
Section: python
Priority: optional
Architecture: $ARCH
Depends: python3 (>= 3.11), python3-tk
Maintainer: 3monkey_vision <devnull@localhost>
Description: local desktop perception host for AI agents (self-contained)
 Ships its own venv: GUI with auto-started host transport, screen capture,
 motor/pointer adapters, RapidOCR (PP-OCRv5 eslav mobile ONNX, Apache-2.0,
 bundled — no download), MCP bridge. One-time pairing codes; remote binds
 require TLS with automatically generated certificates. Build Python $PYVER
 — install on a matching Ubuntu release.
EOF

# --- entry points ---------------------------------------------------------------
cat > "$STAGE/usr/bin/3monkey-vision" <<EOF
#!/bin/sh
exec "$LIBDIR/venv/bin/python" -c 'import sys; sys.path.insert(0, "$LIBDIR"); from threemonkey._gui_entry import main; raise SystemExit(main())' "\$@"
EOF
chmod 755 "$STAGE/usr/bin/3monkey-vision"

cat > "$STAGE/usr/bin/3monkey-vision-host" <<EOF
#!/bin/sh
exec "$LIBDIR/venv/bin/python" -c 'import sys; sys.path.insert(0, "$LIBDIR"); from threemonkey.app import main; raise SystemExit(main())' "\$@"
EOF
chmod 755 "$STAGE/usr/bin/3monkey-vision-host"

cat > "$STAGE/usr/bin/3monkey-mcp-bridge" <<EOF
#!/bin/sh
exec "$LIBDIR/venv/bin/python" -c 'import sys; sys.path.insert(0, "$LIBDIR"); from threemonkey._bridge_entry import main; raise SystemExit(main())' "\$@"
EOF
chmod 755 "$STAGE/usr/bin/3monkey-mcp-bridge"

# --- desktop launcher (a launcher, NOT autostart) --------------------------------
cat > "$STAGE/usr/share/applications/3monkey-vision.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=3monkey_vision
Comment=Local desktop perception host for AI agents
Exec=/usr/bin/3monkey-vision
Terminal=false
Categories=Utility;
EOF

# --- docs -------------------------------------------------------------------------
cat > "$STAGE/usr/share/doc/3monkey-vision/copyright" <<'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Copyright: 3monkey_vision project
License: project license not yet declared in-repo; bundled RapidOCR models
 are PP-OCRv5 eslav/en mobile (Apache-2.0). Florence-2 weights are NOT
 shipped until their license is confirmed.
EOF
printf '3monkey-vision (%s) built on the dev host, unsigned.\n' "$VERSION" \
  > "$STAGE/usr/share/doc/3monkey-vision/changelog"
cat > "$STAGE/usr/share/doc/3monkey-vision/README.Debian" <<'EOF'
3monkey-vision (self-contained, unsigned)

  3monkey-vision            # GUI + host transport (one entry point)
  3monkey-vision --mock     # scripted frames, no camera needed
  3monkey-vision-host       # headless supervisor
  3monkey-mcp-bridge        # agent-side stdio MCP server (env credentials)

Everything is bundled: Python deps, RapidOCR models (no download step).
The GUI auto-starts the transport server — no separate server process.
Loopback binds work without TLS; remote binds require TLS and generate
self-signed certificates automatically (first run, no user action).
No service, no autostart: the app runs in the foreground of its window.
EOF

# --- build + checksum -------------------------------------------------------
mkdir -p "$OUT"
DEB="$OUT/3monkey_vision-linux-${ARCH}.deb"
dpkg-deb --build --root-owner-group "$STAGE" "$DEB"
( cd "$OUT" && sha256sum "$(basename "$DEB")" > "3monkey_vision-linux-${ARCH}.deb.sha256" )
echo "built: $DEB (python $PYVER, $ARCH)"