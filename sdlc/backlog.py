"""The backlog: work items as Markdown files with YAML front matter.

The backlog is the loop's queue and its lock. An item is claimed by an exclusive
lock file plus a status move to `in_progress`; nothing picks up an item that is
locked or not `todo`. Each item carries its acceptance criteria (the contract the
build is reviewed against) and an append-only log of what happened to it.
"""
from __future__ import annotations

import os
import re
import socket
import threading
import time
from pathlib import Path

from . import yamlish
from .project import Project, now, today

STATUSES = ("todo", "in_progress", "in_review", "done", "blocked", "cancelled")
LABELS = {"todo": "To Do", "in_progress": "In Progress", "in_review": "In Review",
          "done": "Done", "blocked": "Blocked", "cancelled": "Cancelled"}
FIELD_ORDER = ("id", "title", "kind", "type", "status", "owner", "contributors", "epic", "priority",
               "depends_on", "requirements", "user_facing", "branch", "mr", "checkpoint", "approved_gates",
               "attempts", "blocked_reason", "question", "created", "updated")
SECTIONS = ("Description", "Acceptance criteria", "Answers", "Log")
STATE_LOCK = threading.RLock()
LOCK_TTL = 6 * 3600
_ID_NUM = re.compile(r"-(\d+)$")
_STOP = {"add", "the", "and", "for", "with", "into", "from", "that", "this", "when", "make", "use", "new",
         "update", "fix", "ensure", "support", "implement", "create"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in _STOP}


def similarity(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def _num(item_id: str) -> int:
    m = _ID_NUM.search(item_id)
    return int(m.group(1)) if m else 0


class WorkItem:
    def __init__(self, path: Path, meta: dict, sections: dict[str, str]):
        self.path = path
        self.meta = meta
        self.sections = sections

    # --- parsing ---------------------------------------------------------------
    @classmethod
    def load(cls, path: Path) -> "WorkItem":
        text = path.read_text()
        meta: dict = {}
        body = text
        if text.startswith("---\n"):
            end = text.find("\n---", 4)
            if end != -1:
                meta = yamlish.load(text[4:end]) or {}
                body = text[end + 4:].lstrip("\n")
        sections: dict[str, str] = {}
        current = "Description"
        buf: list[str] = []
        for line in body.splitlines():
            if line.startswith("## "):
                if buf or current in sections:
                    sections[current] = "\n".join(buf).strip()
                current, buf = line[3:].strip(), []
            else:
                buf.append(line)
        sections[current] = "\n".join(buf).strip()
        return cls(path, meta, {k: v for k, v in sections.items() if v or k in SECTIONS})

    def render(self) -> str:
        ordered = {k: self.meta[k] for k in FIELD_ORDER if k in self.meta}
        ordered.update({k: v for k, v in self.meta.items() if k not in ordered})
        out = ["---", yamlish.dump(ordered).rstrip("\n"), "---", ""]
        names = [s for s in SECTIONS if s in self.sections] + [s for s in self.sections if s not in SECTIONS]
        for name in names:
            out += [f"## {name}", "", self.sections[name].strip(), ""]
        return "\n".join(out).rstrip("\n") + "\n"

    def save(self) -> None:
        with STATE_LOCK:
            self.meta["updated"] = today()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".md.tmp")
            tmp.write_text(self.render())
            os.replace(tmp, self.path)

    def reload(self) -> "WorkItem":
        fresh = WorkItem.load(self.path)
        self.meta, self.sections = fresh.meta, fresh.sections
        return self

    # --- fields ------------------------------------------------------------------
    def __getitem__(self, k):
        return self.meta.get(k)

    @property
    def id(self) -> str:
        return str(self.meta.get("id"))

    @property
    def title(self) -> str:
        return str(self.meta.get("title", ""))

    @property
    def status(self) -> str:
        return str(self.meta.get("status", "todo"))

    @property
    def owner(self) -> str:
        return str(self.meta.get("owner", "ope"))

    @property
    def kind(self) -> str:
        return str(self.meta.get("kind") or "work")

    @property
    def type(self) -> str:
        return str(self.meta.get("type") or "feat")

    @property
    def contributors(self) -> list[str]:
        return [c for c in (self.meta.get("contributors") or []) if c and c != self.owner]

    @property
    def depends_on(self) -> list[str]:
        return list(self.meta.get("depends_on") or [])

    @property
    def priority(self) -> int:
        try:
            return int(self.meta.get("priority") or 3)
        except (TypeError, ValueError):
            return 3

    @property
    def user_facing(self) -> bool:
        return bool(self.meta.get("user_facing"))

    @property
    def description(self) -> str:
        return self.sections.get("Description", "")

    @property
    def acceptance_criteria(self) -> list[str]:
        out = []
        for line in self.sections.get("Acceptance criteria", "").splitlines():
            s = line.strip()
            m = re.match(r"^(?:[-*]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.*)$", s)
            if m and m.group(1).strip():
                out.append(m.group(1).strip())
        return out

    @property
    def answers(self) -> str:
        return self.sections.get("Answers", "")

    # --- mutation ----------------------------------------------------------------
    def set_ac(self, criteria: list[str]) -> None:
        lines = []
        for i, c in enumerate(criteria, 1):
            c = c.strip()
            lines.append(f"- {c}" if re.match(r"^AC\d+\b", c) else f"- AC{i}: {c}")
        self.sections["Acceptance criteria"] = "\n".join(lines)

    def append(self, section: str, line: str) -> None:
        cur = self.sections.get(section, "").strip()
        self.sections[section] = (cur + "\n" if cur else "") + line

    def log(self, msg: str) -> None:
        self.append("Log", f"- {now()} {msg}")

    def set_status(self, status: str, reason: str = "", question: str = "") -> None:
        assert status in STATUSES, status
        old = self.status
        self.meta["status"] = status
        if status == "blocked":
            self.meta["blocked_reason"] = reason or self.meta.get("blocked_reason") or ""
            if question:
                self.meta["question"] = question
        elif status in ("todo", "in_progress", "done", "in_review"):
            if status != "in_review":
                self.meta.pop("question", None)
            if status in ("done", "todo", "in_progress"):
                self.meta.pop("blocked_reason", None)
        self.log(f"{LABELS.get(old, old)} -> {LABELS[status]}" + (f": {reason}" if reason else ""))
        self.save()


class Backlog:
    def __init__(self, project: Project):
        self.project = project
        self.dir = project.backlog_dir
        self.locks = project.path("locks")

    def items(self) -> list[WorkItem]:
        if not self.dir.is_dir():
            return []
        out = [WorkItem.load(p) for p in self.dir.glob("*.md")]
        return sorted(out, key=lambda it: (_num(it.id), it.id))

    def get(self, item_id: str) -> WorkItem | None:
        want = item_id.strip().upper()
        for it in self.items():
            if it.id.upper() == want:
                return it
        return None

    def next_id(self) -> str:
        nums = [_num(it.id) for it in self.items()]
        return f"{self.project.key}-{(max(nums) + 1) if nums else 1:03d}"

    def create(self, *, title: str, owner: str, type: str = "feat", kind: str = "work",
               description: str = "", acceptance_criteria: list[str] | None = None,
               depends_on: list[str] | None = None, requirements: list[str] | None = None,
               epic: str = "", priority: int = 3, user_facing: bool = False,
               contributors: list[str] | None = None, source: str = "") -> WorkItem:
        with STATE_LOCK:
            item_id = self.next_id()
            meta = {"id": item_id, "title": title.strip()[:120], "kind": kind, "type": type,
                    "status": "todo", "owner": owner, "contributors": contributors or [],
                    "epic": epic, "priority": priority, "depends_on": depends_on or [],
                    "requirements": requirements or [], "user_facing": user_facing,
                    "attempts": 0, "created": today(), "updated": today()}
            item = WorkItem(self.dir / f"{item_id}.md", meta, {"Description": description.strip()})
            item.set_ac(acceptance_criteria or [])
            item.log(f"created{(' by ' + source) if source else ''}")
            item.save()
            return item

    def similar_open(self, title: str, threshold: float = 0.6) -> "WorkItem | None":
        """An open item whose title says the same thing, so a repeat becomes a note, not a new item."""
        best, score = None, threshold
        for it in self.items():
            if it.status in ("todo", "blocked", "in_progress"):
                s = similarity(title, it.title)
                if s >= score:
                    best, score = it, s
        return best

    def is_done(self, item_id: str) -> bool:
        it = self.get(item_id)
        return it is not None and it.status in ("done", "cancelled")

    def unmet_deps(self, item: WorkItem) -> list[str]:
        return [d for d in item.depends_on if not self.is_done(d)]

    def ready(self) -> list[WorkItem]:
        done = {it.id.upper() for it in self.items() if it.status in ("done", "cancelled")}
        out = [it for it in self.items() if it.status == "todo"
               and all(d.upper() in done for d in it.depends_on) and not self.locked(it)]
        return sorted(out, key=lambda it: (it.priority, _num(it.id)))

    def counts(self) -> dict[str, int]:
        c = {s: 0 for s in STATUSES}
        for it in self.items():
            c[it.status] = c.get(it.status, 0) + 1
        return c

    # --- locking -----------------------------------------------------------------
    def _lock_path(self, item: WorkItem) -> Path:
        return self.locks / f"{item.id}.lock"

    def locked(self, item: WorkItem) -> bool:
        p = self._lock_path(item)
        if not p.exists():
            return False
        if self._stale(p):
            p.unlink(missing_ok=True)
            return False
        return True

    @staticmethod
    def _stale(p: Path) -> bool:
        try:
            info = yamlish.load(p.read_text()) or {}
        except (OSError, ValueError):
            return True
        if time.time() - float(info.get("epoch", 0)) > LOCK_TTL:
            return True
        if info.get("host") == socket.gethostname():
            try:
                os.kill(int(info.get("pid", 0)), 0)
            except (ProcessLookupError, ValueError):
                return True
            except PermissionError:
                return False
        return False

    def claim(self, item: WorkItem) -> bool:
        self.locks.mkdir(parents=True, exist_ok=True)
        p = self._lock_path(item)
        if p.exists() and self._stale(p):
            p.unlink(missing_ok=True)
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w") as f:
            f.write(yamlish.dump({"owner": "orchestrator", "item": item.id, "pid": os.getpid(),
                                  "host": socket.gethostname(), "epoch": time.time(), "at": now()}))
        return True

    def release(self, item: WorkItem) -> None:
        self._lock_path(item).unlink(missing_ok=True)
