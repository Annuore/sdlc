"""Keeping long, unattended runs alive and tidy.

Lessons from real runs: most items that "did not return a result" had hit the
subscription's session limit, and the loop kept spawning agents that died on
their first turn, each one parking an item for a manual retry. Here a limit is
recognized, the item pauses with its work saved, and the run waits for the reset
instead of failing. Transient API drops get one automatic retry. Long runs keep
the machine awake, and dev servers an agent leaves listening in its worktree are
shut down so they cannot hold ports for the next item.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

LIMIT_RE = re.compile(r"hit your (?:session|usage|weekly|daily) limit|usage limit reached|"
                      r"limit (?:will )?reset|out of (?:extra )?usage", re.I)
TRANSIENT_RE = re.compile(r"API Error: (?:Connection|5\d\d|529|Overloaded|Request timed out)|"
                          r"Connection closed mid-response|overloaded_error|Internal server error", re.I)
_RESET_RE = re.compile(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]+)\))?", re.I)


def classify(text: str) -> str | None:
    """'usage_limit', 'transient', or None for a spawn that returned no result."""
    if LIMIT_RE.search(text or ""):
        return "usage_limit"
    if TRANSIENT_RE.search(text or ""):
        return "transient"
    return None


def parse_reset(text: str, now: dt.datetime | None = None) -> dt.datetime | None:
    """The next time a limit message says it resets, as an aware datetime."""
    m = _RESET_RE.search(text or "")
    if not m:
        return None
    hour, minute, ampm, zone = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower(), m.group(4)
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    tz = None
    if zone:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(zone.strip())
        except Exception:  # noqa: BLE001 - an unknown zone falls back to local time
            tz = None
    now = now or dt.datetime.now(tz or dt.datetime.now().astimezone().tzinfo)
    if tz is not None:
        now = now.astimezone(tz)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += dt.timedelta(days=1)
    return target


def wait_for_reset(message: str, probe, echo=print, max_hours: float = 12.0, step: int = 600) -> bool:
    """Sleep until the limit resets, then probe until agents answer again.
    Returns False if the limit has not lifted within max_hours."""
    start = time.time()
    target = parse_reset(message)
    if target is not None:
        wake = target.timestamp() + 90
        echo(f"[limit] usage limit reached; waiting until {target.strftime('%Y-%m-%d %H:%M %Z')} "
             f"(Ctrl+C to stop; `sdlc run` resumes later)")
    else:
        wake = time.time() + step
        echo("[limit] usage limit reached; no reset time given, checking again every 10 minutes")
    while True:
        while time.time() < wake:
            if time.time() - start > max_hours * 3600:
                echo(f"[limit] still limited after {max_hours:g} hours; stopping")
                return False
            time.sleep(min(60, max(1, wake - time.time())))
        if probe():
            echo("[limit] agents are available again; resuming")
            return True
        wake = time.time() + step
        echo("[limit] still limited; checking again in 10 minutes")


_AWAKE: subprocess.Popen | None = None


def keep_awake() -> None:
    """On macOS, hold off idle sleep for as long as this process runs (once per process)."""
    global _AWAKE
    if _AWAKE is not None or sys.platform != "darwin" or not shutil.which("caffeinate"):
        return
    try:
        _AWAKE = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        _AWAKE = None


def reap_servers(path: Path, echo=print) -> list[int]:
    """Stop processes listening on a TCP port whose working directory is inside `path`
    (dev and preview servers an agent started and left running)."""
    if not shutil.which("lsof"):
        return []
    root = str(path.resolve())
    try:
        out = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fp"], capture_output=True,
                             text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    pids = {int(line[1:]) for line in out.splitlines() if line.startswith("p") and line[1:].isdigit()}
    killed = []
    for pid in pids:
        if pid == os.getpid():
            continue
        try:
            cwd = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True,
                                 text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        paths = [line[1:] for line in cwd.splitlines() if line.startswith("n")]
        if any(p == root or p.startswith(root + os.sep) for p in paths):
            try:
                os.kill(pid, signal.SIGTERM)
                killed.append(pid)
            except (ProcessLookupError, PermissionError):
                pass
    if killed:
        echo(f"[hygiene] stopped {len(killed)} server process(es) left running in {path.name}: {killed}")
    return killed
