"""GUI entry point for the packaged app (audit P0-7, single entry point).

One launch = GUI + host: the transport server auto-starts inside MainWindow,
so the user never runs the interface and the server separately.

``--headless`` (or ``--mock``) delegates to the headless supervisor
(``threemonkey.app.main``) — used by CI smoke tests and server deployments.
"""

import sys


def main() -> int:
    argv = sys.argv[1:]
    if "--headless" in argv or "--mock" in argv:
        from threemonkey.app import main as headless_main
        # app.main parses sys.argv itself; drop the --headless marker so its
        # argparse only sees flags it knows (--mock/--port/--stop-file).
        # Without this, `--headless --port N` dies with exit 2 (unrecognized).
        sys.argv = [sys.argv[0]] + [a for a in argv if a != "--headless"]
        return headless_main()
    from desktop.main_window import main as gui_main
    return gui_main()


if __name__ == "__main__":
    raise SystemExit(main())