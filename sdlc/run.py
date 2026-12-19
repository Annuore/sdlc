"""Convenience launcher so the harness runs without `-m`:

    python3 sdlc/run.py "add a password-reset flow" --dry-run

Equivalent to `python3 -m sdlc ...` run from the workspace root.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from sdlc.__main__ import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
