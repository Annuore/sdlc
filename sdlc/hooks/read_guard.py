#!/usr/bin/env python3
"""PreToolUse hook for Read: refuse whole-file reads of very large text files.

A file an agent reads stays in its context for every later turn, so one 500KB
read is paid for dozens of times. Large files must be searched (Grep) or read in
slices (offset and limit). Images and PDFs pass: they are billed by size, not text.
Threshold: SDLC_READ_GUARD_KB (default 100).
"""
import json
import os
import sys

MAX_SLICE_LINES = 2000
EXEMPT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".ipynb")


def main() -> int:
    try:
        ev = json.load(sys.stdin)
    except ValueError:
        return 0
    inp = ev.get("tool_input") or {}
    path = inp.get("file_path") or ""
    try:
        lines = int(inp.get("limit") or 0)
    except (TypeError, ValueError):
        lines = 0
    if not path or path.lower().endswith(EXEMPT) or 0 < lines <= MAX_SLICE_LINES:
        return 0
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0
    limit = int(os.environ.get("SDLC_READ_GUARD_KB", "100")) * 1024
    if size <= limit:
        return 0
    reason = (f"{os.path.basename(path)} is {size // 1024}KB; a whole-file read stays in your context for "
              f"every later turn. Grep for what you need, or Read it with offset and limit (a few hundred "
              f"lines at a time).")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
