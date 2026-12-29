#!/usr/bin/env python3
"""Emit the tail of a log file as chunked GitHub Actions annotations.

GitHub truncates a single annotation message at roughly 4 KB, so one big
``::error`` command loses the actual crash point (which lives at the very end
of the log). This splits the tail into several annotations, each small enough
to survive intact.

Usage:
    ci_emit_tail.py <logfile> [max_bytes=16000] [chunk=1200] [level=error] [title=CI-TAIL]

Every printed line is a workflow command; nothing goes to plain stdout except
the commands themselves, so the step log stays clean.
"""
import sys


def esc(s: str) -> str:
    # Order matters: escape '%' first so the later %XX stay literal.
    return (
        s.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
    )


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else "test.log"
    max_bytes = int(sys.argv[2]) if len(sys.argv) > 2 else 16000
    chunk = int(sys.argv[3]) if len(sys.argv) > 3 else 1200
    level = sys.argv[4] if len(sys.argv) > 4 else "error"
    title = sys.argv[5] if len(sys.argv) > 5 else "CI-TAIL"

    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:  # pragma: no cover - defensive
        print(f"::{level} title={title}-READ::{esc(f'cannot read {path}: {exc}')}")
        return

    total = len(data)
    tail = data[-max_bytes:].decode("utf-8", "replace")
    if total > max_bytes:
        tail = f"[... showing last {max_bytes} of {total} bytes ...]\n" + tail

    count = 0
    for i in range(0, len(tail), chunk):
        piece = tail[i : i + chunk]
        print(f"::{level} title={title}-{i // chunk:02d}::{esc(piece)}")
        count += 1
    print(
        f"::{level} title={title}-INFO::"
        f"{esc(f'emitted {count} chunk(s); log={total} bytes; window={max_bytes}')} "
        f"rc_marker_end"
    )


if __name__ == "__main__":
    main()