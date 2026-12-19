"""Handoff packets and run logs.

Every agent spawn is a handoff: a packet written to `handoffs/active/` when the
agent starts and moved to `handoffs/completed/` with its outcome when it ends, so
the history of who handed what to whom survives the session. A follow-up raised by
an agent waits in `handoffs/pending/` until the backlog item made from it is done
or cancelled; `reconcile` moves it then, and clears `active/` packets that an
interrupted run left behind.
"""
from __future__ import annotations

import datetime as dt
import json
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import yamlish


def _now() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


@dataclass
class Handoff:
    id: str
    frm: str
    to: str
    task: str
    context: str = ""
    acceptance_criteria: list[str] = field(default_factory=list)
    return_to: str = ""
    status: str = "PENDING"     # PENDING/ACTIVE/COMPLETED/BLOCKED/REJECTED
    project: str = ""
    reason: str = ""
    context_paths: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    expected_output: list[str] = field(default_factory=list)
    outcome: str = ""
    item: str = ""              # the backlog item this handoff belongs to

    def as_prompt(self) -> str:
        lines = [f"# Handoff {self.id}: {self.frm} -> {self.to}", f"\n## Task\n{self.task}"]
        if self.reason:
            lines.append(f"\n## Why you\n{self.reason}")
        if self.context:
            lines.append(f"\n## Context from upstream\n{self.context}")
        if self.context_paths:
            lines.append("\n## Read these first\n" + "\n".join(f"- {p}" for p in self.context_paths))
        if self.acceptance_criteria:
            lines.append("\n## Acceptance criteria\n" + "\n".join(f"- {c}" for c in self.acceptance_criteria))
        if self.constraints:
            lines.append("\n## Constraints\n" + "\n".join(f"- {c}" for c in self.constraints))
        if self.risks:
            lines.append("\n## Known risks\n" + "\n".join(f"- {r}" for r in self.risks))
        if not (self.context_paths or self.constraints):
            lines.append("\nDo your discipline's work for this task, delegating to your "
                         "subagents as needed, then return a short handoff summary.")
        return "\n".join(lines)


class RunLog:
    """One directory per run under `<state>/runs/<ts>/`, plus the handoff lifecycle."""

    def __init__(self, state_dir: Path, label: str = ""):
        self.state_dir = state_dir
        self.dir = state_dir / "runs" / (_now() + (f"-{label}" if label else ""))
        self.handoffs = state_dir / "handoffs"
        for sub in ("pending", "active", "completed"):
            (self.handoffs / sub).mkdir(parents=True, exist_ok=True)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.steps: list[dict] = []
        self._lock = threading.Lock()
        self._seq = 0

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _hpath(self, h: Handoff, bucket: str) -> Path:
        return self.handoffs / bucket / f"{h.id}.yaml"

    def write_handoff(self, h: Handoff, bucket: str = "active") -> None:
        h.status = {"pending": "PENDING", "active": "ACTIVE"}.get(bucket, h.status)
        data = {"handoff": {k: v for k, v in asdict(h).items() if v not in ("", [], None)}}
        with self._lock:
            for other in ("pending", "active"):
                if other != bucket:
                    self._hpath(h, other).unlink(missing_ok=True)
            self._hpath(h, bucket).write_text(yamlish.dump(data))

    def complete_handoff(self, h: Handoff, status: str, outcome: str = "") -> None:
        h.status = status
        h.outcome = outcome[:2000]
        data = {"handoff": {k: v for k, v in asdict(h).items() if v not in ("", [], None)}}
        with self._lock:
            for bucket in ("pending", "active"):
                self._hpath(h, bucket).unlink(missing_ok=True)
            self._hpath(h, "completed").write_text(yamlish.dump(data))

    def reconcile(self, backlog) -> int:
        with self._lock:
            return reconcile(self.state_dir, backlog)

    def record(self, step: dict) -> None:
        with self._lock:
            self.steps.append(step)
            (self.dir / "run.json").write_text(json.dumps(self.steps, indent=2))

    def save_output(self, name: str, text: str) -> Path:
        p = self.dir / f"{name}.log"
        p.write_text(text)
        return p

    def append_log(self, text: str) -> None:
        with self._lock:
            with (self.dir / "run.log").open("a") as f:
                f.write(text + "\n")


def _owner_item(stem: str, items: dict):
    """The item a packet written before handoffs carried `item` belongs to: the longest
    item id that prefixes its name (`ET-102-from-ET-094`, `ET-094-003-ope`)."""
    best = None
    for key, it in items.items():
        if stem.upper().startswith(key + "-") and (best is None or len(key) > len(best.id)):
            best = it
    return best


def reconcile(state_dir: Path, backlog) -> int:
    """Move packets whose work is over to `completed/`; return how many moved.

    A pending follow-up closes when its item is done or cancelled. An active
    spawn packet closes when its item is over, or when no live run holds the
    item's lock, which means the run that wrote it was interrupted.
    """
    handoffs = state_dir / "handoffs"
    items = {it.id.upper(): it for it in backlog.items()}
    moved = 0
    for bucket in ("pending", "active"):
        for path in sorted((handoffs / bucket).glob("*.yaml")):
            try:
                data = (yamlish.load(path.read_text()) or {}).get("handoff") or {}
            except (OSError, ValueError, AttributeError):
                continue
            it = items.get(str(data.get("item") or "").upper()) or _owner_item(path.stem, items)
            if it is None:
                continue
            if it.status == "done":
                status, outcome = "COMPLETED", f"{it.id} done"
            elif it.status == "cancelled":
                status, outcome = "REJECTED", f"{it.id} cancelled"
            elif bucket == "active" and not backlog.locked(it):
                status, outcome = "BLOCKED", f"interrupted: the run working on {it.id} ended without a result"
            else:
                continue
            data.update(status=status, outcome=outcome[:2000], item=it.id)
            (handoffs / "completed").mkdir(parents=True, exist_ok=True)
            (handoffs / "completed" / path.name).write_text(yamlish.dump({"handoff": data}))
            path.unlink(missing_ok=True)
            moved += 1
    return moved

