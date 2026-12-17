#!/usr/bin/env bash
# Build the 3monkey-vision .deb (pure-python, Architecture: all).
# Honest system Depends; perception extras stay a documented pip step
# (spec §252: no unverified weights in the public installer).
#
# Usage: packaging/ubuntu/build-deb.sh [version]
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
VERSION="${1:-$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/pyproject.toml" | head -1)}"
OUT="$REPO/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/DEBIAN" "$STAGE/usr/lib/3monkey-vision" \
         "$STAGE/usr/bin" "$STAGE/usr/share/doc/3monkey-vision"

# --- control -------------------------------------------------------------
cat > "$STAGE/DEBIAN/control" <<EOF
Package: 3monkey-vision
Version: $VERSION
Section: python
Priority: optional
Architecture: all
Depends: python3 (>= 3.11), python3-numpy, python3-opencv, python3-websockets, python3-msgpack
Maintainer: 3monkey_vision <devnull@localhost>
Description: local desktop perception host for AI agents
 Runs the 3monkey_vision host supervisor in the foreground: platform
 screen capture, typed state snapshots, loopback transport with one-time
 pairing codes, and the MCP bridge entry point. Observe-only until the
 P0-3 control-lane verification lands; no background service, no
 autostart, loopback bind without TLS.
EOF

# --- payload: pure-python package ----------------------------------------
cp -r "$REPO/threemonkey" "$STAGE/usr/lib/3monkey-vision/threemonkey"
find "$STAGE/usr/lib/3monkey-vision" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true

# --- entry point ------------------------------------------------------------
cat > "$STAGE/usr/bin/3monkey-vision" <<'EOF'
#!/usr/bin/python3
import sys
sys.path.insert(0, "/usr/lib/3monkey-vision")
from threemonkey.app import main
raise SystemExit(main())
EOF
chmod 755 "$STAGE/usr/bin/3monkey-vision"

# --- docs --------------------------------------------------------------------
cat > "$STAGE/usr/share/doc/3monkey-vision/copyright" <<'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Copyright: 3monkey_vision project
License: not yet declared in-repo; treat as internal preview build.
EOF
printf '3monkey-vision (%s) preview; built on the dev host, unsigned.\n' "$VERSION" \
  > "$STAGE/usr/share/doc/3monkey-vision/changelog"
cat > "$STAGE/usr/share/doc/3monkey-vision/README.Debian" <<'EOF'
3monkey-vision (preview, unsigned)

Run:  3monkey-vision --mock          # scripted frames, full chain, no GUI needed
      3monkey-vision                 # real capture (needs: pip install --user mss)

The supervisor is foreground-only; it starts no service and never autostarts.
Transport binds loopback without TLS; non-loopback requires an explicit
wss:// certificate (LAN/Tailscale). The control lane ships with the P0-3
verified pointer wiring and stays off until then.
Perception OCR extras (rapidocr/onnxruntime) are a documented
`pip install ".[perception]"` step inside a venv — never baked into the deb.
EOF

# --- build + checksum -------------------------------------------------------
mkdir -p "$OUT"
DEB="$OUT/3monkey-vision_${VERSION}_all.deb"
dpkg-deb --build --root-owner-group "$STAGE" "$DEB"
( cd "$OUT" && sha256sum "$(basename "$DEB")" > "3monkey-vision_${VERSION}_SHA256SUMS" )
echo "built: $DEB"