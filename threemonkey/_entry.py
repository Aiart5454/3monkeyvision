"""PyInstaller entry point for the host supervisor.

PyInstaller runs the Analysis entry as a top-level ``__main__`` script, so
relative imports (``from .host...``) inside ``threemonkey.app`` would fail
with "attempted relative import with no known parent package". This thin
wrapper imports the package absolutely and delegates to ``main()``.
"""

from threemonkey.app import main

if __name__ == "__main__":
    raise SystemExit(main())