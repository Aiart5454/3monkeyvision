"""CLI entry: python -m threemonkey.pointer --model-dir <grounding-v4> [...]"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(
        prog="python -m threemonkey.pointer",
        description="Pointer lane server: Dexter-protocol WS that grounds an "
        "instruction on the latest frame and returns a move+click chunk.",
    )
    ap.add_argument("--model-dir", required=True, help="grounding-v4 checkpoint directory")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--device", default="cpu", help="cpu or cuda")
    ap.add_argument(
        "--key",
        default=os.environ.get("THREEMONKEY_POINTER_KEY"),
        help="shared key (Bearer); default from THREEMONKEY_POINTER_KEY",
    )
    ap.add_argument("--control-hz", type=int, default=30)
    ap.add_argument("--chunk-size", type=int, default=30)
    ap.add_argument("--click-hold-ms", type=int, default=60)
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    from threemonkey.pointer.backend import Florence2Backend
    from threemonkey.pointer.server import PointerServer, ServerTuning

    try:
        backend = Florence2Backend(args.model_dir, device=args.device)
        backend.warm()
    except ImportError as error:
        sys.exit(
            f"pointer model extras missing ({error}); "
            "install with: pip install 'threemonkey-vision[pointer-model]'"
        )

    tuning = ServerTuning(
        control_hz=args.control_hz,
        chunk_size=args.chunk_size,
        click_hold_ms=args.click_hold_ms,
    )
    server = PointerServer(backend, tuning=tuning, key=args.key)
    print(
        f"pointer lane: ws://{args.host}:{args.port}/ws "
        f"model={args.model_dir} device={args.device} "
        f"chunk={args.chunk_size}@{args.control_hz}Hz"
    )
    try:
        asyncio.run(server.serve(args.host, args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()