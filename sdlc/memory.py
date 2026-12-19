"""Shared project memory.

Append-only Markdown registers the loop writes as it works, so a later session
can pick up without anyone re-explaining the project. `current-state.md` is
regenerated from the backlog; the other registers only ever grow.
"""
from __future__ import annotations

from pathlib import Path

from .backlog import LABELS, Backlog
from .project import Project, now

REGISTERS = {"decision": "decisions", "risk": "risks", "blocker": "blockers",
             "assumption": "assumptions", "glossary": "glossary"}


MAX_REGISTER_BYTES = 24_000      # rotate older entries to memory/archive/ beyond this
KEEP_LINES = 60


def _norm(text: str) -> str:
    return " ".join(text.lower().split())[:400]


def append(project: Project, kind: str, text: str, source: str = "orchestrator", ref: str = "") -> None:
    """Append one entry. Exact repeats are skipped, and a register that grows past
    MAX_REGISTER_BYTES has its older entries moved to memory/archive/: registers are
    searched by agents, and an unbounded one made every reader pay for all of it."""
    name = REGISTERS.get(kind, kind)
    path = project.memory_dir / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = " ".join(text.split())
    if not body:
        return
    existing = path.read_text() if path.exists() else ""
    if _norm(body) in _norm_lines(existing):
        return
    tag = f" [{ref}]" if ref else ""
    with path.open("a") as f:
        f.write(f"- {now()}{tag} ({source}) {body}\n")
    if path.stat().st_size > MAX_REGISTER_BYTES:
        _rotate(project, path)


def _norm_lines(text: str) -> set[str]:
    out = set()
    for line in text.splitlines():
        if line.startswith("- "):
            out.add(_norm(line.split(") ", 1)[-1]))
    return out


def _rotate(project: Project, path: Path) -> None:
    lines = path.read_text().splitlines()
    head = [ln for ln in lines if not ln.startswith("- ") and not ln.startswith("(Older entries")]
    while head and not head[-1].strip():
        head.pop()
    entries = [ln for ln in lines if ln.startswith("- ")]
    old, keep = entries[:-KEEP_LINES], entries[-KEEP_LINES:]
    archive = project.memory_dir / "archive" / f"{path.stem}.md"
    archive.parent.mkdir(parents=True, exist_ok=True)
    with archive.open("a") as f:
        f.write("\n".join(old) + "\n")
    path.write_text("\n".join(head + [f"(Older entries: archive/{path.stem}.md)", ""] + keep) + "\n")


def resolve_blocker(project: Project, ref: str, resolution: str) -> None:
    append(project, "blocker", f"RESOLVED: {resolution}", source="human", ref=ref)


def write_current_state(project: Project, backlog: Backlog, note: str = "") -> None:
    items = backlog.items()
    counts = backlog.counts()
    st = project.load_state()
    lines = [
        f"# Current state: {project.name}",
        "",
        f"Updated {now()} by the orchestrator. Regenerated after every loop step; do not edit by hand.",
        "",
        f"- Phase: {st.get('current_phase', project.config.get('workflow', {}).get('current_phase', '?'))}",
        f"- Architecture approval: {project.approvals.get('architecture', 'not_required')}",
        "- Backlog: " + ", ".join(f"{LABELS[s]} {n}" for s, n in counts.items() if n) if items else "- Backlog: empty",
    ]
    active = [it for it in items if it.status in ("in_progress", "in_review")]
    blocked = [it for it in items if it.status == "blocked"]
    recent = [it for it in items if it.status == "done"][-5:]
    if active:
        lines += ["", "## In flight"] + [f"- {it.id} {it.title} ({LABELS[it.status]}, {it.owner})" for it in active]
    if blocked:
        lines += ["", "## Blocked (needs a human)"]
        for it in blocked:
            q = it['question'] or it['blocked_reason'] or ""
            lines.append(f"- {it.id} {it.title}: {q}")
    if recent:
        lines += ["", "## Recently done"] + [f"- {it.id} {it.title}" for it in recent]
    if note:
        lines += ["", "## Last run", note]
    (project.memory_dir / "current-state.md").write_text("\n".join(lines) + "\n")
